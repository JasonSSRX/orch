import hashlib
import json
import os
import stat
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor as RealThreadPoolExecutor
from pathlib import Path
from unittest import mock

from helpers import orch_json, temp_dir, write_file
from orch import folder_ops
from orch.config import load_config
from orch.errors import OrchError
from orch.folder_ops import (
    create_snapshot, remove_snapshot, tree_hash, tree_manifest,
)
from orch.readonly_ops import (
    finalize_readonly, prepare_folder_isolation, read_isolation, write_isolation,
)


def _folder_project(source, project_id="proj1"):
    return {"id": project_id, "path": str(source), "kind": "folder"}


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

    def test_parallel_and_serial_tree_hash_match(self):
        with temp_dir() as tmp:
            src = Path(tmp) / "source"
            for index in range(40):
                write_file(src / f"dir_{index % 4}" / f"file_{index:02d}.txt", f"v{index}\n")
            with mock.patch("orch.folder_ops.os.cpu_count", return_value=1):
                serial_manifest = tree_manifest(src)
                serial_hash = tree_hash(src)
            with mock.patch("orch.folder_ops.os.cpu_count", return_value=4):
                parallel_manifest = tree_manifest(src)
                parallel_hash = tree_hash(src)
            payload = json.dumps(
                serial_manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
            self.assertEqual(serial_hash, hashlib.sha256(payload).hexdigest())
            self.assertEqual(parallel_hash, serial_hash)
            self.assertEqual(parallel_manifest, serial_manifest)

            small = Path(tmp) / "small"
            write_file(small / "a.txt", "a\n")
            write_file(small / "b.txt", "b\n")
            with mock.patch(
                "orch.folder_ops.ThreadPoolExecutor",
                side_effect=AssertionError("small tree must stay serial"),
            ):
                small_hash = tree_hash(small)
            self.assertEqual(small_hash, tree_hash(small))

    def test_parallel_threshold_boundary_31_and_32(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src31 = root / "src31"
            src32 = root / "src32"
            for index in range(31):
                write_file(src31 / f"f{index:02d}.txt", f"v{index}\n")
            for index in range(32):
                write_file(src32 / f"f{index:02d}.txt", f"v{index}\n")
            calls = []

            def recording_executor(*args, **kwargs):
                calls.append((args, kwargs))
                return RealThreadPoolExecutor(*args, **kwargs)

            with mock.patch("orch.folder_ops.os.cpu_count", return_value=4):
                with mock.patch(
                    "orch.folder_ops.ThreadPoolExecutor", side_effect=recording_executor,
                ) as serial_mock:
                    tree_hash(src31)
                self.assertEqual(serial_mock.call_count, 0)
                with mock.patch(
                    "orch.folder_ops.ThreadPoolExecutor", side_effect=recording_executor,
                ) as parallel_mock:
                    hash32 = tree_hash(src32)
                self.assertEqual(parallel_mock.call_count, 1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["max_workers"], 4)
            self.assertEqual(len(hash32), 64)

    def test_parallel_hash_error_reports_relative_path(self):
        with temp_dir() as tmp:
            src = Path(tmp) / "source"
            for index in range(35):
                write_file(src / f"file_{index:02d}.txt", f"v{index}\n")

            def failing(path):
                if Path(path).name == "file_07.txt":
                    raise OSError("denied")
                return hashlib.sha256(Path(path).read_bytes()).hexdigest()

            with mock.patch("orch.folder_ops.os.cpu_count", return_value=4), \
                    mock.patch("orch.folder_ops._file_digest", side_effect=failing):
                with self.assertRaises(OrchError) as ctx:
                    tree_hash(src)
            self.assertEqual(ctx.exception.code, "snapshot_failed")
            self.assertIn("file_07.txt", ctx.exception.message)

    def test_copy_mode_exclude_isolation_and_violation(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            src = root / "source"
            write_file(src / "keep.txt", "keep\n")
            write_file(src / "skip.pyc", "junk\n")
            write_file(src / "cache" / "a.txt", "cache\n")
            project = _folder_project(src)
            cfg = {"folders": {"readonly_mode": "copy", "exclude": ["*.pyc", "cache/"]}}
            result = prepare_folder_isolation(project, cfg, home, "task_copy", "read-only")
            snapshot = Path(result["worktree_path"])
            self.assertTrue(result["snapshot_created"])
            self.assertEqual(result["isolation_mode"], "copy")
            self.assertFalse((snapshot / "skip.pyc").exists())
            self.assertFalse((snapshot / "cache").exists())
            self.assertEqual((snapshot / "keep.txt").read_text(encoding="utf-8"), "keep\n")

            iso = read_isolation(home, "task_copy")
            self.assertEqual(iso["exclude"], ["*.pyc", "cache/"])
            self.assertEqual(iso["baseline_hash"], tree_hash(snapshot, exclude=iso["exclude"]))
            self.assertEqual(iso["baseline_hash"], tree_hash(snapshot))

            write_file(snapshot / "skip.pyc", "changed\n")
            (snapshot / "cache").mkdir()
            write_file(snapshot / "cache" / "new.txt", "new\n")
            run_dir = home / "runs" / "task_copy" / "turn_1"
            task = {"id": "task_copy", "worktree_path": str(snapshot)}
            clean = finalize_readonly(project, task, home, run_dir)
            self.assertFalse(clean["violation"], clean["error"])

            write_file(snapshot / "keep.txt", "changed\n")
            dirty = finalize_readonly(project, task, home, run_dir)
            self.assertTrue(dirty["violation"])

    def test_copy_mode_cleanup_when_isolation_write_fails(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            src = root / "source"
            write_file(src / "a.txt", "a\n")
            project = _folder_project(src)
            cfg = {"folders": {"readonly_mode": "copy"}}
            with mock.patch(
                "orch.readonly_ops.write_isolation",
                side_effect=RuntimeError("write boom"),
            ):
                with self.assertRaises(OrchError) as ctx:
                    prepare_folder_isolation(
                        project, cfg, home, "task_fail", "read-only",
                    )
            self.assertEqual(ctx.exception.code, "snapshot_failed")
            snapshot = home / "worktrees" / project["id"] / "task_fail"
            self.assertFalse(snapshot.exists())
            worktrees = home / "worktrees"
            leftovers = list(worktrees.rglob(".task_fail.snapshot-*")) if worktrees.exists() else []
            self.assertEqual(leftovers, [])
            self.assertFalse((home / "runs" / "task_fail").exists())

    def test_hash_mode_exclude_and_legacy_metadata(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            src = root / "source"
            write_file(src / "keep.txt", "keep\n")
            write_file(src / "skip.pyc", "junk\n")
            project = _folder_project(src)
            cfg = {"folders": {"readonly_mode": "hash", "exclude": ["*.pyc"]}}
            result = prepare_folder_isolation(project, cfg, home, "task_hash", "read-only")
            self.assertEqual(result["isolation_mode"], "hash")
            iso = read_isolation(home, "task_hash")
            self.assertEqual(iso["exclude"], ["*.pyc"])
            self.assertEqual(iso["baseline_hash"], tree_hash(src, exclude=["*.pyc"]))

            run_dir = home / "runs" / "task_hash" / "turn_1"
            task = {"id": "task_hash", "worktree_path": None}
            write_file(src / "skip.pyc", "changed\n")
            clean = finalize_readonly(project, task, home, run_dir)
            self.assertFalse(clean["violation"], clean["error"])

            write_file(src / "keep.txt", "changed\n")
            dirty = finalize_readonly(project, task, home, run_dir)
            self.assertTrue(dirty["violation"])

            src2 = root / "source2"
            write_file(src2 / "a.txt", "a\n")
            project2 = _folder_project(src2, "proj2")
            cfg_default = {"folders": {"readonly_mode": "copy"}}
            res2 = prepare_folder_isolation(
                project2, cfg_default, home, "task_default", "read-only",
            )
            iso2 = read_isolation(home, "task_default")
            self.assertNotIn("exclude", iso2)
            snapshot2 = Path(res2["worktree_path"])
            self.assertEqual(iso2["baseline_hash"], tree_hash(snapshot2))

            legacy = dict(iso2)
            legacy.pop("exclude", None)
            write_isolation(home, "task_legacy", legacy)
            legacy_task = {"id": "task_legacy", "worktree_path": str(snapshot2)}
            legacy_dir = home / "runs" / "task_legacy" / "turn_1"
            ok = finalize_readonly(project2, legacy_task, home, legacy_dir)
            self.assertFalse(ok["violation"], ok["error"])
            write_file(snapshot2 / "a.txt", "b\n")
            bad = finalize_readonly(project2, legacy_task, home, legacy_dir)
            self.assertTrue(bad["violation"])

            tampered = ("*.txt", "", "/", {"p": 1}, 3, [""], ["/"], ["   "], [1], [None])
            write_file(snapshot2 / "a.txt", "a\n")
            for changed in (False, True):
                for value in tampered:
                    write_isolation(home, "task_tamper", {
                        "mode": "copy", "guarantee": "snapshot_copy",
                        "baseline_hash": iso2["baseline_hash"], "source": str(src2), "exclude": value,
                    })
                    res = finalize_readonly(
                        project2, {"id": "task_tamper", "worktree_path": str(snapshot2)},
                        home, home / "runs" / "task_tamper" / "turn_1")
                    self.assertEqual(res["violation"], changed)
                    self.assertIsNone(res["error"])
                write_file(snapshot2 / "a.txt", "b\n")

            src3 = root / "source3"
            write_file(src3 / "x.txt", "x\n")
            write_isolation(home, "task_old_hash", {
                "mode": "hash", "guarantee": "detected_only",
                "baseline_hash": tree_hash(src3),
            })
            old_project = _folder_project(src3, "proj3")
            old_task = {"id": "task_old_hash", "worktree_path": None}
            old_dir = home / "runs" / "task_old_hash" / "turn_1"
            self.assertFalse(
                finalize_readonly(old_project, old_task, home, old_dir)["violation"],
            )
            write_file(src3 / "x.txt", "changed\n")
            self.assertTrue(
                finalize_readonly(old_project, old_task, home, old_dir)["violation"],
            )

    def test_folders_exclude_config_defaults_and_legacy(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            orch_json(home, ["agent", "list"])
            text = (home / "config.toml").read_text(encoding="utf-8")
            self.assertIn("exclude = []", text)
            self.assertEqual(load_config(home)["folders"]["exclude"], [])

            write_file(
                home / "config.toml",
                '[folders]\nreadonly_mode = "copy"\nexclude = [".git/", "*.pyc"]\n',
            )
            self.assertEqual(
                load_config(home)["folders"]["exclude"], [".git/", "*.pyc"],
            )
            write_file(
                home / "config.toml",
                '[folders]\nexclude = ["my file.txt", "sub dir/"]\n',
            )
            self.assertEqual(
                load_config(home)["folders"]["exclude"], ["my file.txt", "sub dir/"],
            )
            write_file(home / "config.toml", '[folders]\nreadonly_mode = "hash"\n')
            self.assertEqual(load_config(home)["folders"]["exclude"], [])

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
