import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from helpers import temp_dir, write_file
from orch import folder_ops
from orch.config import load_config
from orch.errors import OrchError
from orch.folder_ops import (
    create_snapshot, normalize_exclude_rule, tree_hash, tree_manifest,
)


class FolderFastEdgesTest(unittest.TestCase):
    def test_with_hash_false_skips_hashing_and_true_hashes_source(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            write_file(src / "a.txt", "alpha\n")
            write_file(src / "sub" / "b.txt", "beta\n")
            dst_plain = root / "home" / "worktrees" / "p1" / "plain"
            with mock.patch(
                "orch.folder_ops._digest_for_rel",
                side_effect=AssertionError("with_hash=False must not hash"),
            ):
                result = create_snapshot(src, dst_plain)
            self.assertIsInstance(result, Path)
            self.assertEqual(
                (dst_plain / "a.txt").read_text(encoding="utf-8"), "alpha\n",
            )
            dst_hash = root / "home" / "worktrees" / "p1" / "hashed"
            with mock.patch(
                "orch.folder_ops._digest_for_rel", wraps=folder_ops._digest_for_rel,
            ) as digest_mock:
                created, baseline = create_snapshot(src, dst_hash, with_hash=True)
            self.assertEqual(created, dst_hash.resolve())
            self.assertEqual(digest_mock.call_count, 2)
            self.assertEqual(baseline, tree_hash(dst_hash))

    def test_source_changed_during_snapshot_fails_and_cleans(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            write_file(src / "a.txt", "a\n")
            write_file(src / "b.txt", "b\n")
            dst = root / "home" / "worktrees" / "p1" / "task_changed"
            original = folder_ops._digest_for_rel

            def mutating(rel, path):
                digest = original(rel, path)
                if rel == "a.txt":
                    write_file(src / "a.txt", "changed with a longer payload\n")
                return digest

            with mock.patch("orch.folder_ops._digest_for_rel", side_effect=mutating):
                with self.assertRaises(OrchError) as ctx:
                    create_snapshot(src, dst, with_hash=True)
            self.assertEqual(ctx.exception.code, "snapshot_failed")
            self.assertIn("source changed", ctx.exception.message)
            self.assertFalse(dst.exists())
            leftovers = (
                list(dst.parent.glob(".task_changed.snapshot-*"))
                if dst.parent.exists() else []
            )
            self.assertEqual(leftovers, [])

    def test_copy2_error_wraps_snapshot_failed_with_rel_and_cleans(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            write_file(src / "a.txt", "hello\n")
            dst = root / "home" / "worktrees" / "p1" / "task_copy_err"
            calls = []

            def failing_copy2(src_path, dst_path, *args, **kwargs):
                calls.append(src_path)
                raise OSError("copy boom")

            with mock.patch(
                "orch.folder_ops.shutil.copy2", side_effect=failing_copy2,
            ):
                with self.assertRaises(OrchError) as ctx:
                    create_snapshot(src, dst, with_hash=True)
            self.assertEqual(ctx.exception.code, "snapshot_failed")
            self.assertIn("a.txt", ctx.exception.message)
            self.assertEqual(len(calls), 1)
            self.assertFalse(dst.exists())
            leftovers = (
                list(dst.parent.glob(".task_copy_err.snapshot-*"))
                if dst.parent.exists() else []
            )
            self.assertEqual(leftovers, [])

    def test_windows_junction_cycle_fails_hash_and_copy(self):
        if os.name != "nt":
            self.skipTest("junction test is Windows-only")
        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "src"
            write_file(src / "a.txt", "a\n")
            write_file(src / "sub" / "b.txt", "b\n")
            loop = src / "loop"
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(loop), str(src)],
                capture_output=True, text=True, timeout=30,
            )
            try:
                if proc.returncode != 0 or not loop.is_dir():
                    self.skipTest(f"mklink /J unavailable: {proc.stderr.strip()}")
                with self.assertRaises(OrchError) as ctx:
                    tree_hash(src)
                self.assertEqual(ctx.exception.code, "snapshot_failed")
                self.assertIn("cycle", ctx.exception.message)
                self.assertIn("loop", ctx.exception.message)
                dst = root / "home" / "worktrees" / "p1" / "task_cycle"
                for kwargs in ({}, {"with_hash": True}):
                    with self.subTest(kwargs=kwargs):
                        with self.assertRaises(OrchError) as copy_ctx:
                            create_snapshot(src, dst, **kwargs)
                        self.assertEqual(copy_ctx.exception.code, "snapshot_failed")
                        self.assertIn("cycle", copy_ctx.exception.message)
                        self.assertFalse(dst.exists())
                        leftovers = (
                            list(dst.parent.glob(".task_cycle.snapshot-*"))
                            if dst.parent.exists() else []
                        )
                        self.assertEqual(leftovers, [])
            finally:
                if os.path.lexists(loop):
                    try:
                        os.rmdir(loop)
                    except OSError:
                        pass

    def test_normalize_exclude_rule_and_runtime_normalization(self):
        cases = {
            "cache /": ("cache", True),
            "cache/ ": ("cache", True),
            " cache/": ("cache", True),
            "cache/": ("cache", True),
            "cache": ("cache", False),
            "my file.txt": ("my file.txt", False),
            "sub dir/": ("sub dir", True),
            " sub dir/ ": ("sub dir", True),
        }
        for raw, expected in cases.items():
            self.assertEqual(normalize_exclude_rule(raw), expected, raw)
        for raw in ("", " ", "/", "///", " / ", " / / ", "\t/\n", None, 3):
            self.assertIsNone(normalize_exclude_rule(raw), repr(raw))

        with temp_dir() as tmp:
            root = Path(tmp)
            src = root / "source"
            write_file(src / "cache" / "a.txt", "cache\n")
            write_file(src / "sub dir" / "b.txt", "space dir\n")
            write_file(src / "my file.txt", "space file\n")
            write_file(src / "other" / "cache", "plain cache file\n")
            base_paths = {e["path"] for e in tree_manifest(src, exclude=["cache/"])}
            for raw in ("cache /", "cache/ ", " cache/"):
                manifest = tree_manifest(src, exclude=[raw])
                paths = {e["path"] for e in manifest}
                self.assertEqual(paths, base_paths)
                self.assertNotIn("cache", paths)
                self.assertNotIn("cache/a.txt", paths)
                self.assertIn("other/cache", paths)
                self.assertEqual(
                    tree_hash(src, exclude=[raw]), tree_hash(src, exclude=["cache/"]),
                )
            spaced = {e["path"] for e in tree_manifest(src, exclude=["sub dir/"])}
            self.assertNotIn("sub dir", spaced)
            self.assertNotIn("sub dir/b.txt", spaced)
            self.assertIn("my file.txt", spaced)
            kept = {e["path"] for e in tree_manifest(src, exclude=["my file.txt"])}
            self.assertNotIn("my file.txt", kept)

            home = root / "home"
            write_file(
                home / "config.toml",
                '[folders]\nexclude = ["cache /", "cache/ ", " cache/", '
                '"my file.txt", "sub dir/"]\n',
            )
            self.assertEqual(
                load_config(home)["folders"]["exclude"],
                ["cache /", "cache/ ", " cache/", "my file.txt", "sub dir/"],
            )
            for bad in ("", "   ", "/", "///", " / ", " / / "):
                write_file(
                    home / "config.toml", f'[folders]\nexclude = ["{bad}"]\n',
                )
                with self.assertRaises(OrchError) as ctx:
                    load_config(home)
                self.assertEqual(ctx.exception.code, "config_invalid")
                self.assertIn("folders.exclude", ctx.exception.message)

    def test_entry_kind_symlink_lstat_error_falls_back_to_symlink(self):
        class FailingEntry:
            def is_symlink(self):
                return True

            def stat(self, follow_symlinks=False):
                raise OSError("denied")

        self.assertEqual(folder_ops._entry_kind(FailingEntry()), "symlink")


if __name__ == "__main__":
    unittest.main()
