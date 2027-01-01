import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import PYTHON, temp_dir
from orch import cli, db, orphan_ops, task_ops
from orch.process import worker_job_name


def _invoke_cli(home, argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, {"ORCH_HOME": str(home)}), \
         redirect_stdout(stdout), redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _seed_task(home, task_id="task_f1", turn_id="turn_f1", status="running",
               turn_status="running", active_turn_id="turn_f1", worker_pid=None,
               worker_token=None, agent_pid=None, agent_token=None):
    run_dir = Path(home) / "runs" / task_id / "turn_1"
    run_dir.mkdir(parents=True, exist_ok=True)
    now = "2026-01-01T00:00:00Z"
    conn = db.connect(home)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO projects (id, name, path, kind, created_at)"
            " VALUES ('proj_f', 'proj_f', ?, 'folder', ?)", (str(home), now),
        )
        conn.execute(
            "INSERT INTO tasks (id, project_id, kind, title, task_type, permission, status,"
            " active_turn_id, worker_pid, worker_token, agent_pid, agent_token,"
            " created_at, updated_at)"
            " VALUES (?, 'proj_f', 'task', 't', 'edit', 'workspace-write', ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, status, active_turn_id, worker_pid, worker_token,
             agent_pid, agent_token, now, now),
        )
        conn.execute(
            "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, created_at)"
            " VALUES (?, ?, 1, ?, ?, ?)",
            (turn_id, task_id, str(run_dir), turn_status, now),
        )
    finally:
        conn.close()
    return run_dir


class WorkerAliveTest(unittest.TestCase):
    def test_worker_alive_uses_verified_token_and_job_fallback(self):
        task = {
            "id": "task_a", "worker_pid": 12345, "worker_token": None,
            "active_turn_id": "turn_active",
        }
        with mock.patch.object(task_ops, "job_exists", return_value=True) as exists:
            self.assertTrue(task_ops._worker_alive(task, "turn_other"))
            exists.assert_called_once_with(worker_job_name("task_a", "turn_active"))
        with mock.patch.object(task_ops, "job_exists", return_value=False):
            self.assertFalse(task_ops._worker_alive(task, "turn_active"))
        self.assertFalse(task_ops._worker_alive({"id": "task_a"}))
        with mock.patch.object(task_ops, "process_alive_verified", return_value=True) as verified:
            token_task = dict(task, worker_token="wtok")
            self.assertTrue(task_ops._worker_alive(token_task, "turn_active"))
            verified.assert_called_once_with(12345, "wtok")

    def test_task_status_worker_alive_missing_token(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            _seed_task(home, worker_pid=12345, worker_token=None)
            conn = db.connect(home)
            try:
                with mock.patch.object(task_ops, "job_exists", return_value=True), \
                     mock.patch.object(task_ops, "terminate_job", return_value=False):
                    payload = task_ops.task_status(conn, {}, home, "task_f1")
                    self.assertTrue(payload["worker_alive"])
                with mock.patch.object(task_ops, "job_exists", return_value=False), \
                     mock.patch.object(task_ops, "terminate_job", return_value=False) as terminate:
                    payload = task_ops.task_status(conn, {}, home, "task_f1")
                    self.assertFalse(payload["worker_alive"])
                    terminate.assert_called_once_with(worker_job_name("task_f1", "turn_f1"))
            finally:
                conn.close()

    def test_reconcile_skips_self_pid_and_marks_unrelated_pid_lost(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            _seed_task(
                home, task_id="task_self_q", turn_id="turn_self_q", status="queued",
                turn_status="queued", active_turn_id="turn_self_q",
                worker_pid=os.getpid(), worker_token=None,
            )
            _seed_task(
                home, task_id="task_self_r", turn_id="turn_self_r", status="running",
                turn_status="running", active_turn_id="turn_self_r",
                worker_pid=os.getpid(), worker_token=None,
            )
            sleeper = subprocess.Popen(
                [str(PYTHON), "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                _seed_task(
                    home, task_id="task_other", turn_id="turn_other", status="running",
                    turn_status="running", active_turn_id="turn_other",
                    worker_pid=sleeper.pid, worker_token=None,
                )
                conn = db.connect(home)
                try:
                    with mock.patch.object(task_ops, "job_exists", return_value=False) as exists:
                        cleaned = task_ops.reconcile_dead_workers(conn)
                        self.assertEqual(cleaned, ["task_other"])
                        exists.assert_called_once_with(worker_job_name("task_other", "turn_other"))
                    self.assertEqual(
                        db.fetchone(conn, "SELECT status FROM tasks WHERE id = 'task_self_q'")["status"],
                        "queued",
                    )
                    self.assertEqual(
                        db.fetchone(conn, "SELECT status FROM tasks WHERE id = 'task_self_r'")["status"],
                        "running",
                    )
                    row = db.fetchone(conn, "SELECT status, error_code FROM tasks WHERE id = 'task_other'")
                    self.assertEqual((row["status"], row["error_code"]), ("failed", "worker_lost"))
                finally:
                    conn.close()
                self.assertIsNone(sleeper.poll())
            finally:
                if sleeper.poll() is None:
                    sleeper.kill()
                    sleeper.wait(timeout=10)


class CancelDegradedTest(unittest.TestCase):
    def test_cancel_job_success_has_no_warnings(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            _seed_task(home, status="queued", turn_status="queued",
                       worker_pid=12345, agent_pid=23456)
            conn = db.connect(home)
            try:
                with mock.patch.object(task_ops, "terminate_job", return_value=True), \
                     mock.patch.object(task_ops, "terminate_process_tree_token") as tree:
                    result = task_ops.cancel_task(conn, {}, home, "task_f1")
                self.assertTrue(result["cancelled"])
                self.assertFalse(result["already_terminal"])
                self.assertNotIn("warnings", result)
                tree.assert_not_called()
            finally:
                conn.close()

    def test_cancel_degraded_missing_tokens_warns_and_logs(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home, worker_pid=12345, agent_pid=23456)
            conn = db.connect(home)
            try:
                with mock.patch.object(task_ops, "terminate_job", return_value=False), \
                     mock.patch.object(task_ops, "terminate_process_tree_token") as tree:
                    result = task_ops.cancel_task(conn, {}, home, "task_f1")
                self.assertTrue(result["cancelled"])
                self.assertEqual(
                    result["warnings"], ["worker_kill_unverified", "agent_kill_unverified"],
                )
                tree.assert_not_called()
                log = (run_dir / "worker.log").read_text(encoding="utf-8")
                self.assertIn("worker_terminate_unverified pid=12345 reason=missing_token", log)
                self.assertIn("agent_terminate_unverified pid=23456 reason=missing_token", log)
            finally:
                conn.close()

    def test_cancel_with_tokens_and_already_terminal_have_no_warnings(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            _seed_task(home, worker_pid=12345, worker_token="wtok",
                       agent_pid=23456, agent_token="atok")
            conn = db.connect(home)
            try:
                with mock.patch.object(task_ops, "terminate_job", return_value=False), \
                     mock.patch.object(task_ops, "terminate_process_tree_token",
                                       return_value=True) as tree:
                    result = task_ops.cancel_task(conn, {}, home, "task_f1")
                self.assertTrue(result["cancelled"])
                self.assertNotIn("warnings", result)
                self.assertEqual(tree.call_count, 2)
                _seed_task(home, task_id="task_done", turn_id="turn_done",
                           status="done", turn_status="done")
                with mock.patch.object(task_ops, "terminate_job") as job:
                    result = task_ops.cancel_task(conn, {}, home, "task_done")
                self.assertTrue(result["already_terminal"])
                self.assertNotIn("warnings", result)
                job.assert_not_called()
            finally:
                conn.close()

    def test_cli_cancel_conditional_warnings_json_and_text(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            _seed_task(home, worker_pid=12345, agent_pid=23456)
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   return_value={"runs": [], "worktrees": [], "errors": []}), \
                 mock.patch.object(task_ops, "terminate_job", return_value=False):
                code, out, err = _invoke_cli(home, ["task", "cancel", "task_f1", "--json"])
                self.assertEqual(code, 0)
                self.assertEqual(err, "")
                payload = json.loads(out.strip())
                self.assertEqual(
                    payload["warnings"], ["worker_kill_unverified", "agent_kill_unverified"],
                )
            _seed_task(home, task_id="task_f2", turn_id="turn_f2",
                       worker_pid=34567, agent_pid=45678)
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   return_value={"runs": [], "worktrees": [], "errors": []}), \
                 mock.patch.object(task_ops, "terminate_job", return_value=False):
                code, out, err = _invoke_cli(home, ["task", "cancel", "task_f2"])
                self.assertEqual(code, 0)
                self.assertIn("warnings: ['worker_kill_unverified', 'agent_kill_unverified']", out)


if __name__ == "__main__":
    unittest.main()
