import os
import stat
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from helpers import temp_dir, write_file
from orch import folder_ops
from orch.errors import OrchError
from orch.folder_ops import (
    create_snapshot, remove_snapshot, tree_hash, tree_manifest,
)


def _readonly_cleanup(path):
    try:
        if path.exists() or path.is_symlink():
            os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass


def _unlink_if_present(path):
    try:
        if os.path.lexists(path):
            os.unlink(path)
    except OSError:
        pass


class FolderFastTest(unittest.TestCase):
    def test_copy_and_hash_matches_tree_hash(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            write_file(src / "alpha.txt", "alpha\n")
            write_file(src / "empty.txt", "")
            write_file(src / "sub dir" / "文件 1.txt", "unicode\n")
            for index in range(40):
                write_file(src / "many" / f"f{index:02d}.txt", f"payload-{index}\n")
            (src / "empty_dir").mkdir()
            ro = write_file(src / "readonly.txt", "locked\n")
            os.chmod(ro, stat.S_IREAD)
            home = root / "home"
            dst = home / "worktrees" / "proj1" / "task_baseline"
            linked = False
            try:
                link = src / "link.txt"
                raised = False
                try:
                    os.symlink("alpha.txt", link)
                except (OSError, NotImplementedError):
                    raised = True
                if not raised and link.is_symlink():
                    try:
                        linked = os.readlink(link) == "alpha.txt"
                    except OSError:
                        linked = False
                if not linked:
                    _unlink_if_present(link)
                created, baseline = create_snapshot(src, dst, with_hash=True)
                self.assertEqual(created, dst.resolve())
                self.assertEqual(baseline, tree_hash(dst))
                self.assertEqual(baseline, tree_hash(dst, exclude=[]))
                self.assertTrue((dst / "empty.txt").is_file())
                self.assertEqual((dst / "empty.txt").stat().st_size, 0)
                self.assertTrue((dst / "empty_dir").is_dir())
                self.assertEqual(
                    (dst / "sub dir" / "文件 1.txt").read_text(encoding="utf-8"),
                    "unicode\n",
                )
                self.assertEqual(
                    (dst / "many" / "f39.txt").read_text(encoding="utf-8"),
                    "payload-39\n",
                )
                if os.name == "nt":
                    self.assertFalse((dst / "readonly.txt").stat().st_mode & stat.S_IWRITE)
                if linked:
                    self.assertTrue((dst / "link.txt").is_symlink())
                    self.assertEqual(os.readlink(dst / "link.txt"), "alpha.txt")
                paths = [item["path"] for item in tree_manifest(dst)]
                self.assertEqual(paths, sorted(paths))
            finally:
                _readonly_cleanup(ro)
                _readonly_cleanup(dst / "readonly.txt")
                if dst.exists():
                    remove_snapshot(dst, home=home)

    def test_windows_junction_copied_as_directory(self):
        if os.name != "nt":
            self.skipTest("junction test is Windows-only")
        with temp_dir() as tmp:
            root = Path(tmp)
            real = root / "real_target"
            write_file(real / "inner.txt", "inside\n")
            src = root / "source"
            write_file(src / "top.txt", "top\n")
            junction = src / "junc"
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(real)],
                capture_output=True, text=True, timeout=30,
            )
            try:
                if proc.returncode != 0 or not junction.is_dir():
                    self.skipTest(f"mklink /J unavailable: {proc.stderr.strip()}")
                dst = root / "home" / "worktrees" / "p1" / "task_junc"
                created, baseline = create_snapshot(src, dst, with_hash=True)
                self.assertEqual(created, dst.resolve())
                self.assertFalse((dst / "junc").is_symlink())
                self.assertTrue((dst / "junc").is_dir())
                self.assertEqual(
                    (dst / "junc" / "inner.txt").read_text(encoding="utf-8"),
                    "inside\n",
                )
                manifest = tree_manifest(dst)
                self.assertFalse(any(item["type"] == "symlink" for item in manifest))
                self.assertIn("junc/inner.txt", {item["path"] for item in manifest})
                self.assertEqual(baseline, tree_hash(dst))
            finally:
                if os.path.lexists(junction):
                    try:
                        os.rmdir(junction)
                    except OSError:
                        pass

    def test_exclude_rules_file_subtree_basename_wildcard_trailing_slash(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            write_file(src / "keep.txt", "keep\n")
            write_file(src / "drop.pyc", "drop\n")
            write_file(src / "nested" / "deep.pyc", "deep\n")
            write_file(src / "nested" / "keep.txt", "nested\n")
            write_file(src / "cache" / "a.txt", "cache\n")
            write_file(src / "sub" / "cache" / "b.txt", "subcache\n")
            write_file(src / "other" / "cache", "plain file named cache\n")
            write_file(src / "node_modules" / "pkg" / "index.js", "js\n")
            write_file(src / "build" / "out.bin", "bin\n")
            write_file(src / "src" / "main.py", "py\n")
            write_file(src / "src" / "main.pyc", "pyc\n")

            def paths(exclude=None):
                return {item["path"] for item in tree_manifest(src, exclude=exclude)}

            default_paths = paths()
            self.assertEqual(default_paths, paths([]))
            self.assertEqual(tree_hash(src), tree_hash(src, exclude=[]))
            self.assertIn("nested/deep.pyc", default_paths)
            self.assertIn("cache/a.txt", default_paths)
            self.assertIn("build/out.bin", default_paths)

            self.assertEqual(paths(["drop.pyc"]) & {"drop.pyc"}, set())
            self.assertNotIn("nested/deep.pyc", paths(["deep.pyc"]))
            wildcard = paths(["*.pyc"])
            self.assertFalse(any(name.endswith(".pyc") for name in wildcard))
            self.assertIn("keep.txt", wildcard)
            self.assertIn("src/main.py", wildcard)

            subtree = paths(["cache/"])
            self.assertFalse(any(name == "cache" or name.startswith("cache/") for name in subtree))
            self.assertFalse(
                any(name == "sub/cache" or name.startswith("sub/cache/") for name in subtree),
            )
            self.assertIn("sub/cache/b.txt", default_paths)
            self.assertNotIn("sub/cache/b.txt", subtree)
            self.assertIn("other/cache", subtree)
            self.assertNotIn("other/cache", paths(["cache"]))

            single_dir = paths(["sub/cache"])
            self.assertNotIn("sub/cache/b.txt", single_dir)
            self.assertNotIn("sub/cache", single_dir)
            self.assertIn("cache/a.txt", single_dir)

            node_modules = paths(["node_modules/"])
            self.assertFalse(any(name.startswith("node_modules") for name in node_modules))
            build = paths(["build/"])
            self.assertFalse(any(name == "build" or name.startswith("build/") for name in build))
            self.assertIn("keep.txt", build)

            rel_match = paths(["src/*.pyc"])
            self.assertNotIn("src/main.pyc", rel_match)
            self.assertIn("drop.pyc", rel_match)
            self.assertIn("nested/deep.pyc", rel_match)
            self.assertIn("src/main.py", rel_match)
            self.assertNotEqual(tree_hash(src, exclude=["*.pyc"]), tree_hash(src))

    def test_create_snapshot_default_and_exclude(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            write_file(src / "keep.txt", "keep\n")
            write_file(src / "skip.pyc", "skip\n")
            write_file(src / "cache" / "a.txt", "cache\n")

            dst_default = root / "home" / "worktrees" / "p1" / "default"
            result = create_snapshot(src, dst_default)
            self.assertIsInstance(result, Path)
            self.assertTrue((dst_default / "skip.pyc").is_file())
            self.assertTrue((dst_default / "cache" / "a.txt").is_file())

            exclude = ["*.pyc", "cache/"]
            dst_plain = root / "home" / "worktrees" / "p1" / "plain"
            plain_result = create_snapshot(src, dst_plain, exclude=exclude)
            self.assertIsInstance(plain_result, Path)
            self.assertFalse((dst_plain / "skip.pyc").exists())
            self.assertFalse((dst_plain / "cache").exists())
            self.assertTrue((dst_plain / "keep.txt").is_file())

            dst_hash = root / "home" / "worktrees" / "p1" / "hashed"
            created, baseline = create_snapshot(src, dst_hash, exclude=exclude, with_hash=True)
            self.assertEqual(created, dst_hash.resolve())
            self.assertFalse((dst_hash / "skip.pyc").exists())
            self.assertEqual(baseline, tree_hash(dst_hash, exclude=exclude))
            self.assertEqual(baseline, tree_hash(dst_hash))

    def test_create_snapshot_failure_cleans_tmp_and_raises(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            readonly = []
            for index in range(3):
                path = write_file(src / f"f{index}.txt", f"v{index}\n")
                os.chmod(path, stat.S_IREAD)
                readonly.append(path)
            dst = root / "home" / "worktrees" / "p1" / "task"
            original = folder_ops._copy_file
            calls = []

            def flaky(src_path, dst_path, rel):
                calls.append(rel)
                if len(calls) == 2:
                    raise OSError("boom")
                return original(src_path, dst_path, rel)

            try:
                with mock.patch("orch.folder_ops._copy_file", side_effect=flaky):
                    with self.assertRaises(OrchError) as ctx:
                        create_snapshot(src, dst, with_hash=True)
                self.assertEqual(ctx.exception.code, "snapshot_failed")
                self.assertFalse(dst.exists())
                self.assertEqual(list(dst.parent.glob(".task.snapshot-*")), [])
                self.assertGreaterEqual(len(calls), 2)
            finally:
                for path in readonly:
                    _readonly_cleanup(path)


if __name__ == "__main__":
    unittest.main()
