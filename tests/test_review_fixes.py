import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orch import process
from orch.adapters.base import AgentAdapter, safe_session_id
from orch.config import load_config
from orch.errors import OrchError
from orch.folder_ops import _assert_safe_symlink, create_snapshot, tree_hash, tree_manifest
from orch.readonly_ops import _status_paths
from orch.util import run_process
from orch.worker_helpers import BufferedLogWriter, StreamLogPump
from orch.worker import resolve_kill_protection


class ReviewSecurityFixesTest(unittest.TestCase):
    def test_absolute_symlink_target_is_rejected_without_platform_support(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(OrchError) as ctx:
                _assert_safe_symlink(root, root / "link", r"C:\outside.txt", "link")
            self.assertEqual(ctx.exception.code, "snapshot_failed")
            self.assertNotIn("outside.txt", str(ctx.exception))

    def test_symlink_escape_rejected_by_copy_and_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            outside = Path(tmp) / "outside.txt"
            outside.write_text("outside", encoding="utf-8")
            try:
                os.symlink("../outside.txt", root / "link.txt")
            except (OSError, NotImplementedError):
                self.skipTest("symlink unavailable")
            for operation in (
                lambda: tree_hash(root),
                lambda: tree_manifest(root),
                lambda: create_snapshot(root, Path(tmp) / "copy"),
            ):
                with self.assertRaises(OrchError) as ctx:
                    operation()
                self.assertEqual(ctx.exception.code, "snapshot_failed")
                self.assertNotIn(str(outside), str(ctx.exception))

    def test_safe_session_id_and_dfs_skip_invalid(self):
        self.assertEqual(safe_session_id("  abc-123  "), "abc-123")
        for value in ("", "../bad", "中文", "a\n b", "x" * 201):
            self.assertIsNone(safe_session_id(value))
        adapter = AgentAdapter({"id": "test", "capabilities": []})
        parsed = adapter.parse_stream([
            '{"session_id":"../bad"}',
            '{"session_id":"valid.id", "message":"done"}',
        ])
        self.assertEqual(parsed["session_id"], "valid.id")
        self.assertNotIn("../bad", str(parsed))

    def test_ignored_status_and_rename_paths_are_parsed(self):
        raw = "!! ignored.log\0R  new name.txt\0old name.txt\0"
        self.assertEqual(
            _status_paths(raw), ["ignored.log", "new name.txt", "old name.txt"],
        )


class OutputLimitFixesTest(unittest.TestCase):
    def test_run_process_caps_each_stream_and_drains(self):
        code, stdout, stderr, timed_out = run_process(
            [sys.executable, "-c", "import sys; print('x' * 2000); print('e' * 2000, file=sys.stderr)"],
            max_output_bytes=100,
        )
        self.assertEqual(code, 0)
        self.assertFalse(timed_out)
        self.assertIn("...[output_truncated]", stdout)
        self.assertIn("...[output_truncated]", stderr)

    def test_writer_keeps_complete_lines_and_marks_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            writer = BufferedLogWriter(path, flush_interval=30, max_bytes=6)
            writer.write_line("one")
            writer.write_line("two")
            writer.close()
            self.assertEqual(path.read_text(encoding="utf-8"), "one\n")
            self.assertTrue(writer.truncated)

    def test_stream_pump_drains_and_caps_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            collected = []
            pump = StreamLogPump(
                io.BytesIO(b"a" * (2 * 1024 * 1024)), Path(tmp) / "log",
                collected=collected, max_line_chars=64,
                max_capture_bytes=100, max_log_bytes=256,
            )
            self.assertTrue(pump.close(timeout=5))
            self.assertLessEqual(sum(len(item.encode()) for item in collected), 100)
            self.assertTrue(pump.truncated)

    def test_config_output_defaults_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = load_config(home)
            self.assertEqual(cfg["output"]["capture_bytes"], 8 * 1024 * 1024)
            (home / "config.toml").write_text("[output]\ncapture_bytes = false\n", encoding="utf-8")
            with self.assertRaises(OrchError) as ctx:
                load_config(home)
            self.assertIn("output.capture_bytes", str(ctx.exception))


class ProcessRecoveryFixesTest(unittest.TestCase):
    def test_kill_protection_values(self):
        self.assertEqual(resolve_kill_protection("posix", False, True, False), "token")
        self.assertEqual(resolve_kill_protection("nt", True, True, True), "job")
        self.assertEqual(resolve_kill_protection("nt", False, True, True), "degraded")
    def test_tree_token_rejects_wrong_token_without_taskkill(self):
        with mock.patch.object(process, "process_alive_token", return_value=False), \
             mock.patch.object(process.subprocess, "run") as run:
            self.assertFalse(process.terminate_process_tree_token(123, "wrong"))
            run.assert_not_called()

    def test_windows_tree_termination_uses_absolute_taskkill(self):
        completed = mock.Mock(returncode=0)
        with mock.patch.object(process.os, "name", "nt"), \
             mock.patch.object(process, "process_alive_token", return_value=True), \
             mock.patch.object(process.os.path, "isfile", return_value=True), \
             mock.patch.object(process.subprocess, "run", return_value=completed) as run:
            self.assertTrue(process.terminate_process_tree_token(123, "token"))
            argv = run.call_args.args[0]
            self.assertTrue(os.path.isabs(argv[0]))
            self.assertEqual(argv[-3:], ["123", "/T", "/F"])


if __name__ == "__main__":
    unittest.main()
