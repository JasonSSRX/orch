import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orch import folder_ops
from orch.errors import OrchError
from orch.worker_helpers import BufferedLogWriter, StreamLogPump, sanitize_session_lines


class SymlinkExcludeRound2Test(unittest.TestCase):
    def test_direct_excluded_targets_and_dangling_dir_rule_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "secret").mkdir()
            (root / "secret.txt").write_text("x", encoding="utf-8")
            cases = [
                ("secret", ["secret/"], "directory"),
                ("secret", ["sec*"], "wildcard directory"),
                ("secret.txt", ["secret.txt"], "file"),
                ("missing", ["missing/"], "dangling directory"),
            ]
            for target, exclude, label in cases:
                with self.subTest(label=label):
                    with self.assertRaises(OrchError) as ctx:
                        folder_ops._assert_safe_symlink(
                            root, root / "link", target, "link", exclude,
                        )
                    self.assertEqual(ctx.exception.code, "snapshot_failed")
                    self.assertIn("excluded target", str(ctx.exception))

    def test_collect_manifest_and_copy_tree_call_symlink_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "src"
            dst = Path(tmp) / "dst"
            root.mkdir()
            (root / "link").write_text("placeholder", encoding="utf-8")
            with mock.patch.object(folder_ops, "_entry_kind", return_value="symlink"), \
                 mock.patch.object(folder_ops.os, "readlink", return_value="../outside"):
                with self.assertRaises(OrchError):
                    folder_ops.tree_manifest(root)
                with self.assertRaises(OrchError):
                    folder_ops.create_snapshot(root, dst)


class SessionSanitizeRound2Test(unittest.TestCase):
    def test_json_rewrite_removes_escaped_nested_invalid_values(self):
        invalid = ["a\"b", "a\\b", "中文"]
        line = (
            '{"session_id":"a\\\"b","nested":{"sessionId":"中文",'
            '"text":"a\\\"b"},"events":[{"thread_id":"a\\\\b"}]}'
        )
        cleaned, found = sanitize_session_lines([line + "\r\n"])
        self.assertEqual(set(invalid), set(found))
        self.assertNotIn('a"b', cleaned[0])
        self.assertNotIn("中文", cleaned[0])
        self.assertNotIn("a\\b", cleaned[0])
        self.assertTrue(cleaned[0].endswith("\n"))

    def test_non_json_lines_are_scrubbed_and_invalid_is_detected(self):
        cleaned, found = sanitize_session_lines([
            '{"session_id":"中文","nested":{"thread_id":"../bad"},"message":"ok"}\n',
            "plain 中文 ../bad\n",
            '{"session_id":"valid-id","message":"ok"}\n',
        ])
        self.assertIn("中文", found)
        self.assertNotIn("中文", cleaned[1])
        self.assertNotIn("../bad", cleaned[1])
        self.assertIn("valid-id", cleaned[2])

    def test_non_string_session_field_reports_change_without_text_replacement(self):
        cleaned, found, changed = sanitize_session_lines(
            ['{"session_id":123,"message":"123 stays in正文"}\n'],
            return_changed=True,
        )
        self.assertEqual(found, ())
        self.assertTrue(changed)
        self.assertNotIn("session_id", cleaned[0])
        self.assertIn("123 stays in正文", cleaned[0])


class StreamUtf8Round2Test(unittest.TestCase):
    def _pump(self, stream, path):
        pump = StreamLogPump(stream, path, max_line_chars=200000)
        self.assertTrue(pump.close(timeout=5))
        return path.read_bytes()

    def test_bytesio_cross_chunk_utf8_and_crlf(self):
        payload = b"a" * 65535 + "中\r\nnext\rline".encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            data = self._pump(io.BytesIO(payload), Path(tmp) / "log")
            text = data.decode("utf-8")
            self.assertNotIn("\ufffd", text)
            self.assertIn("中\nnext\nline", text)
            self.assertNotIn("\r", text)

    def test_real_text_popen_pipe_cross_chunk_utf8(self):
        script = (
            "import sys; sys.stdout.buffer.write("
            "b'a'*65535 + '中\\r\\nnext'.encode('utf-8')); sys.stdout.flush()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        with tempfile.TemporaryDirectory() as tmp:
            pump = StreamLogPump(proc.stdout, Path(tmp) / "log", max_line_chars=200000)
            proc.wait(timeout=10)
            self.assertTrue(pump.close(timeout=5))
            text = (Path(tmp) / "log").read_text(encoding="utf-8")
            self.assertNotIn("\ufffd", text)
            self.assertIn("中\nnext", text)
            self.assertNotIn("\r", text)
        proc.stdout.close()
        proc.stderr.close()

    def test_writer_is_terminal_after_first_oversized_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            writer = BufferedLogWriter(path, flush_interval=30, max_bytes=10)
            self.assertFalse(writer.write_line("x" * 20))
            self.assertFalse(writer.write_line("abc"))
            writer.close()
            self.assertEqual(path.read_bytes(), b"")
            self.assertTrue(writer.truncated)

    def test_log_limit_drains_real_pipe(self):
        script = (
            "import sys; "
            "print('head', flush=True); "
            "[print('tail', flush=True) for _ in range(10000)]"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        with tempfile.TemporaryDirectory() as tmp:
            collected = []
            log_path = Path(tmp) / "log"
            pump = StreamLogPump(
                proc.stdout, log_path, collected=collected, max_log_bytes=8,
            )
            self.assertEqual(proc.wait(timeout=10), 0)
            self.assertTrue(pump.close(timeout=5))
            text = log_path.read_text(encoding="utf-8")
            self.assertTrue(text)
            self.assertIn("head", text)
            self.assertLessEqual(log_path.stat().st_size, 8)
            self.assertIn("tail", "".join(collected))
            self.assertTrue(pump.truncated)
            proc.stdout.close()
        proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
