import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orch import prompt_ops, worker


_SECRET_ERROR = "first line\nsk-test-secret-123456\nlast line"


def _run_startup_failure(stage, home, task_id="task_boot", turn_id="turn_boot", env=None):
    failure = RuntimeError(_SECRET_ERROR)
    settings = {"ORCH_HOME": str(home)}
    if env:
        settings.update(env)
    stdout = io.StringIO()
    stderr = io.StringIO()
    ensure = mock.patch.object(worker, "ensure_home", return_value=home)
    config = mock.patch.object(worker, "load_config", return_value={})
    connect = mock.patch.object(worker.db, "connect", return_value=mock.Mock())
    if stage == "ensure_home":
        ensure = mock.patch.object(worker, "ensure_home", side_effect=failure)
    elif stage == "load_config":
        config = mock.patch.object(worker, "load_config", side_effect=failure)
    elif stage == "db_connect":
        connect = mock.patch.object(worker.db, "connect", side_effect=failure)
    else:
        raise ValueError(stage)
    with mock.patch.dict(os.environ, settings, clear=False), \
            mock.patch("sys.stdin", io.StringIO("")), \
            mock.patch.object(worker, "create_job_for_current_process", return_value=True), \
            ensure, config, connect, \
            redirect_stdout(stdout), redirect_stderr(stderr):
        result = worker.worker_main(task_id, turn_id)
    return result, stdout.getvalue(), stderr.getvalue()


class WorkerBootStartupLogTest(unittest.TestCase):
    def _make_run_dir(self, home, task_id):
        run_dir = Path(home) / "runs" / task_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return run_dir

    def test_each_startup_stage_writes_one_redacted_single_line(self):
        for stage in ("ensure_home", "load_config", "db_connect"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / "home"
                self._make_run_dir(home, "task_boot")
                result, stdout, stderr = _run_startup_failure(stage, home)
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                self.assertEqual(stderr, "")
                log = home / "runs" / "task_boot" / "worker_boot.log"
                self.assertTrue(log.is_file())
                lines = log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 1)
                line = lines[0]
                self.assertIn("worker_boot_startup_error", line)
                self.assertIn("task_id=task_boot", line)
                self.assertIn("turn_id=turn_boot", line)
                self.assertIn(f"pid={os.getpid()}", line)
                self.assertIn(f"stage={stage}", line)
                self.assertIn("error=", line)
                self.assertIn("[REDACTED]", line)
                self.assertNotIn("sk-test-secret-123456", line)
                self.assertNotIn("\r", line)
                self.assertNotIn("\n", line)
                self.assertLessEqual(line.split("error=", 1)[1].__len__(), 500)

    def test_ensure_home_failure_resolves_orch_home_and_localappdata(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch_root = Path(tmp) / "explicit"
            self._make_run_dir(orch_root, "task_explicit")
            result, stdout, stderr = _run_startup_failure(
                "ensure_home", orch_root, task_id="task_explicit", turn_id="turn_explicit",
            )
            self.assertEqual(result, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "")
            self.assertTrue((orch_root / "runs" / "task_explicit" / "worker_boot.log").is_file())

        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "localappdata"
            default_root = local / "orch-data"
            self._make_run_dir(default_root, "task_default")
            result, stdout, stderr = _run_startup_failure(
                "ensure_home", default_root, task_id="task_default", turn_id="turn_default",
                env={"ORCH_HOME": "", "LOCALAPPDATA": str(local)},
            )
            self.assertEqual(result, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "")
            log = default_root / "runs" / "task_default" / "worker_boot.log"
            self.assertTrue(log.is_file())

    def test_load_config_and_db_connect_use_known_home(self):
        for stage in ("load_config", "db_connect"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / "home"
                self._make_run_dir(home, "task_known")
                with mock.patch.object(worker, "orch_home", side_effect=AssertionError("must not resolve")):
                    result, stdout, stderr = _run_startup_failure(
                        stage, home, task_id="task_known", turn_id="turn_known",
                    )
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                self.assertEqual(stderr, "")
                self.assertTrue((home / "runs" / "task_known" / "worker_boot.log").is_file())

    def test_log_write_failures_are_swallowed_without_creating_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "runs").mkdir(parents=True)
            result, stdout, stderr = _run_startup_failure("ensure_home", home)
            self.assertEqual(result, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "")
            self.assertFalse((home / "runs" / "task_boot").exists())

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            run_parent = home / "runs"
            run_parent.mkdir(parents=True)
            (run_parent / "task_boot").write_text("ordinary file", encoding="utf-8")
            result, stdout, stderr = _run_startup_failure("ensure_home", home)
            self.assertEqual(result, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "")
            self.assertEqual((run_parent / "task_boot").read_text(encoding="utf-8"), "ordinary file")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            self._make_run_dir(home, "task_boot")
            with mock.patch.object(worker, "append_run_log", side_effect=OSError("cannot write")):
                result, stdout, stderr = _run_startup_failure("ensure_home", home)
            self.assertEqual(result, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "")
            self.assertFalse((home / "runs" / "task_boot" / "worker_boot.log").exists())

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            self._make_run_dir(home, "task_boot")
            with mock.patch.object(worker, "orch_home", side_effect=OSError("home unavailable")):
                result, stdout, stderr = _run_startup_failure("ensure_home", home)
            self.assertEqual(result, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "")
            self.assertFalse((home / "runs" / "task_boot" / "worker_boot.log").exists())


class SpawnWorkerBootLogTest(unittest.TestCase):
    def test_normal_spawn_keeps_worker_boot_log_untouched(self):
        class DummyStdin:
            def __init__(self):
                self.data = []
                self.flushed = False
                self.closed = False

            def write(self, value):
                self.data.append(value)

            def flush(self):
                self.flushed = True

            def close(self):
                self.closed = True

        for old_content in (None, "old boot marker\n"):
            with self.subTest(old_content=old_content), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / "home"
                run_dir = home / "runs" / "task_spawn"
                run_dir.mkdir(parents=True)
                log = run_dir / "worker_boot.log"
                if old_content is not None:
                    log.write_text(old_content, encoding="utf-8", newline="\n")
                stdin = DummyStdin()
                proc = SimpleNamespace(pid=4242, stdin=stdin, poll=lambda: None)
                with mock.patch.object(prompt_ops.subprocess, "Popen", return_value=proc) as popen, \
                        mock.patch.object(prompt_ops, "process_start_token", return_value="tok"):
                    result = prompt_ops.spawn_worker(home, "task_spawn", "turn_spawn", "hello")
                self.assertEqual(result, 4242)
                self.assertTrue(stdin.flushed)
                self.assertTrue(stdin.closed)
                kwargs = popen.call_args.kwargs
                self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
                self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
                if old_content is None:
                    self.assertFalse(log.exists())
                else:
                    self.assertEqual(log.read_text(encoding="utf-8"), old_content)


if __name__ == "__main__":
    unittest.main()
