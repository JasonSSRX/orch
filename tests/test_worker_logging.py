import queue
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import create_project, query_rows, submit, temp_dir, wait_task, write_file
from orch import worker_helpers


class _QueueStream:
    def __init__(self):
        self._queue = queue.Queue()

    def push(self, line):
        self._queue.put(line)

    def close(self):
        self._queue.put(None)

    def __iter__(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            yield item


class _ErrorStream:
    def __iter__(self):
        yield "first line\n"
        yield "second line"
        raise OSError("pipe closed")


class BufferedLogWriterTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(worker_helpers.LOG_FLUSH_INTERVAL, 0.2)
        self.assertEqual(worker_helpers.LOG_FLUSH_THRESHOLD, 64 * 1024)

    def test_threshold_flush_and_idempotent_close(self):
        with temp_dir() as tmp:
            path = Path(tmp) / "threshold.log"
            writer = worker_helpers.BufferedLogWriter(path, flush_interval=30.0)
            try:
                writer.write_line("x" * 100)
                self.assertEqual(path.read_text(encoding="utf-8"), "")
                big = "y" * worker_helpers.LOG_FLUSH_THRESHOLD
                writer.write_line(big)
                self.assertEqual(
                    path.read_text(encoding="utf-8"),
                    "x" * 100 + "\n" + big + "\n",
                )
                writer.write_line("small")
                writer.close()
                writer.close()
                self.assertEqual(
                    path.read_text(encoding="utf-8"),
                    "x" * 100 + "\n" + big + "\nsmall\n",
                )
            finally:
                writer.close()

    def test_close_still_releases_handle_when_flush_fails(self):
        with temp_dir() as tmp:
            path = Path(tmp) / "flush_fail.log"
            writer = worker_helpers.BufferedLogWriter(path, flush_interval=30.0)
            writer.write_line("pending")
            with mock.patch.object(
                writer, "_flush_locked", side_effect=OSError("flush boom"),
            ):
                with self.assertRaises(OSError) as ctx:
                    writer.close()
                self.assertIn("flush boom", str(ctx.exception))
                writer.close()
            self.assertIsNone(writer._handle)
            renamed = path.with_name("renamed.log")
            path.rename(renamed)
            renamed.unlink()


class StreamLogPumpTest(unittest.TestCase):
    def test_pump_redacts_collects_and_flushes_periodically(self):
        with temp_dir() as tmp:
            path = Path(tmp) / "events.jsonl"
            stream = _QueueStream()
            collected = []
            pump = worker_helpers.StreamLogPump(stream, path, collected=collected)
            try:
                started = time.monotonic()
                stream.push("hello sk-workerlog1234567890\n")
                deadline = started + 1.0
                content = ""
                while time.monotonic() < deadline:
                    if path.is_file():
                        content = path.read_text(encoding="utf-8")
                        if content:
                            break
                    time.sleep(0.01)
                self.assertEqual(content, "hello [REDACTED]\n")
                self.assertLess(time.monotonic() - started, 1.0)
                self.assertEqual(collected, ["hello [REDACTED]\n"])

                started = time.monotonic()
                stream.push("no newline")
                deadline = started + 1.0
                expected = "hello [REDACTED]\nno newline\n"
                while time.monotonic() < deadline:
                    content = path.read_text(encoding="utf-8")
                    if content == expected:
                        break
                    time.sleep(0.01)
                self.assertEqual(content, expected)
                self.assertLess(time.monotonic() - started, 1.0)
                self.assertEqual(collected, ["hello [REDACTED]\n", "no newline"])
            finally:
                stream.close()
                self.assertTrue(pump.close(timeout=5))

    def test_close_timeout_stops_collecting_and_cleans_up(self):
        with temp_dir() as tmp:
            path = Path(tmp) / "timeout.log"
            stream = _QueueStream()
            collected = []
            pump = worker_helpers.StreamLogPump(stream, path, collected=collected)
            try:
                stream.push("first\n")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not collected:
                    time.sleep(0.01)
                self.assertEqual(collected, ["first\n"])
                started = time.monotonic()
                self.assertFalse(pump.close(timeout=0.05))
                self.assertLess(time.monotonic() - started, 1.0)
                self.assertEqual(path.read_text(encoding="utf-8"), "first\n")
                stream.push("late line\n")
                time.sleep(0.2)
                self.assertEqual(collected, ["first\n"])
                self.assertEqual(path.read_text(encoding="utf-8"), "first\n")
            finally:
                stream.close()
                self.assertTrue(pump.close(timeout=5.0))
            self.assertEqual(collected, ["first\n"])
            self.assertEqual(path.read_text(encoding="utf-8"), "first\n")
            alive = [
                thread.name for thread in threading.enumerate()
                if thread.is_alive() and path.name in thread.name
            ]
            self.assertFalse(alive, alive)

    def test_reader_close_error_is_recorded_without_thread_failure(self):
        with temp_dir() as tmp:
            path = Path(tmp) / "close_error.log"
            stream = _QueueStream()
            collected = []
            pump = worker_helpers.StreamLogPump(stream, path, collected=collected)
            real_close = pump._writer.close

            def failing_close():
                real_close()
                raise OSError("close boom")

            errors = []
            old_hook = threading.excepthook
            threading.excepthook = lambda args: errors.append(args)
            try:
                stream.push("line\n")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not collected:
                    time.sleep(0.01)
                self.assertEqual(collected, ["line\n"])
                with mock.patch.object(
                    pump._writer, "close", side_effect=failing_close,
                ):
                    stream.close()
                    self.assertTrue(pump.join(timeout=5.0))
            finally:
                threading.excepthook = old_hook
                stream.close()
                pump.close(timeout=5.0)
            self.assertEqual(errors, [])
            self.assertIsNotNone(pump.error)
            self.assertIn("close boom", str(pump.error))
            self.assertEqual(path.read_text(encoding="utf-8"), "line\n")

    def test_pump_flushes_on_stream_error_and_stops_threads(self):
        with temp_dir() as tmp:
            path = Path(tmp) / "stderr.log"
            pump = worker_helpers.StreamLogPump(
                _ErrorStream(), path, flush_interval=30.0,
            )
            self.assertTrue(pump.close(timeout=5))
            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "first line\nsecond line\n",
            )
            path.unlink()
            alive = [thread.name for thread in threading.enumerate() if thread.is_alive()]
            self.assertFalse(any(path.name in name for name in alive), alive)


class WorkerLogVisibilityTest(unittest.TestCase):
    def test_running_events_flushed_before_task_finishes(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "plivelog", "git")
            prompt = write_file(
                tmp_path / "live.md",
                "MOCK_SLEEP 3\nMOCK_WRITE sleep_done.txt done\nMOCK_FINAL LIVE\n",
            )
            resp, _ = submit(home, project["id"], "live logs", prompt)
            tid = resp["task_id"]
            events_path = home / "runs" / tid / "turn_1" / "events.jsonl"
            deadline = time.monotonic() + 10.0
            seen = False
            while time.monotonic() < deadline:
                if events_path.is_file():
                    try:
                        content = events_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        content = ""
                    if "session" in content:
                        rows = query_rows(
                            home,
                            "SELECT status, worktree_path FROM tasks WHERE id = ?",
                            (tid,),
                        )
                        if rows and rows[0]["status"] == "running":
                            worktree = rows[0]["worktree_path"]
                            marker = Path(worktree) / "sleep_done.txt" if worktree else None
                            if marker is not None and not marker.exists():
                                seen = True
                                break
                time.sleep(0.02)
            self.assertTrue(
                seen, "events.jsonl was not flushed while mock subprocess was sleeping",
            )
            self.assertEqual(wait_task(home, tid, timeout=30)["status"], "done")


if __name__ == "__main__":
    unittest.main()
