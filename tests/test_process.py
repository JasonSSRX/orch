import os
import subprocess
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from helpers import (
    PYTHON, execute_sql, init_home, orch_json, temp_dir, wait_until,
)
from orch.process import (
    kill_tree, process_alive_token, process_start_token, terminate_process_token,
    worker_job_name,
)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _spawn_sleeper(seconds=30):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(
        [str(PYTHON), "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )


class ProcessTokenTest(unittest.TestCase):
    def test_start_token_and_alive_checks(self):
        token = process_start_token(os.getpid())
        self.assertTrue(token)
        self.assertTrue(process_alive_token(os.getpid(), token))
        self.assertTrue(process_alive_token(os.getpid(), None))
        self.assertFalse(process_alive_token(os.getpid(), "wrong-token"))

    def test_terminate_requires_matching_token(self):
        proc = _spawn_sleeper()
        try:
            token = process_start_token(proc.pid)
            self.assertTrue(token)
            self.assertFalse(terminate_process_token(proc.pid, "wrong-token"))
            self.assertTrue(process_alive_token(proc.pid, token))
            self.assertFalse(kill_tree(proc.pid))
            self.assertTrue(process_alive_token(proc.pid, token))
            self.assertTrue(terminate_process_token(proc.pid, token))
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)

    def test_worker_job_name_is_validated(self):
        self.assertEqual(
            worker_job_name("task_abc", "turn_123"),
            r"Local\orch_w_task_abc_turn_123",
        )
        self.assertIsNone(worker_job_name("task bad", "turn_1"))
        self.assertIsNone(worker_job_name("task_abc", "turn&1"))


class ReconcilePidReuseTest(unittest.TestCase):
    def _insert_running_task(self, home, project_id, task_id, turn_id, worker_pid,
                             agent_pid, agent_token, status="running", worker_token="dead-token"):
        now = _now()
        run_dir = str(Path(home) / "runs" / task_id / "turn_1")
        execute_sql(
            home,
            "INSERT INTO tasks (id, project_id, kind, title, task_type, permission, status,"
            " worker_pid, worker_token, agent_pid, agent_token, active_turn_id, created_at, updated_at)"
            " VALUES (?, ?, 'task', ?, 'edit', 'workspace-write', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id, project_id, task_id, status, worker_pid, worker_token,
                agent_pid, agent_token, turn_id, now, now,
            ),
        )
        execute_sql(
            home,
            "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, created_at)"
            " VALUES (?, ?, 1, ?, ?, ?)",
            (turn_id, task_id, run_dir, status, now),
        )

    def test_reconcile_does_not_kill_unrelated_pid_or_missing_token(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            init_home(home)
            now = _now()
            execute_sql(
                home,
                "INSERT INTO projects (id, name, path, kind, created_at)"
                " VALUES ('proj_reuse', 'proj_reuse', ?, 'folder', ?)",
                (str(tmp_path), now),
            )
            dead = subprocess.Popen(
                [str(PYTHON), "-c", "pass"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            dead.wait(timeout=10)
            unrelated = _spawn_sleeper()
            try:
                wait_until(
                    lambda: process_alive_token(unrelated.pid, process_start_token(unrelated.pid)),
                    timeout=10, message="unrelated sleeper alive",
                )
                self._insert_running_task(
                    home, "proj_reuse", "task_reuse_1", "turn_reuse_1",
                    dead.pid, unrelated.pid, "mismatched-token",
                )
                self._insert_running_task(
                    home, "proj_reuse", "task_reuse_2", "turn_reuse_2",
                    dead.pid, unrelated.pid, None,
                )
                first, _ = orch_json(home, ["task", "status", "task_reuse_1"])
                self.assertEqual(first["status"], "failed")
                self.assertEqual(first["error_code"], "worker_lost")
                self.assertIsNone(unrelated.poll())

                second, _ = orch_json(home, ["task", "status", "task_reuse_2"])
                self.assertEqual(second["status"], "failed")
                self.assertEqual(second["error_code"], "worker_lost")
                self.assertIsNone(unrelated.poll())
                log_text = (
                    home / "runs" / "task_reuse_2" / "turn_1" / "worker.log"
                ).read_text(encoding="utf-8")
                self.assertIn(
                    f"agent_orphan_unverified pid={unrelated.pid} reason=missing_token",
                    log_text,
                )
                self.assertTrue(process_alive_token(unrelated.pid, process_start_token(unrelated.pid)))
            finally:
                if unrelated.poll() is None:
                    unrelated.kill()
                    unrelated.wait(timeout=10)

    def test_queued_pid_reuse_is_reconciled_with_token_check(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            init_home(home)
            now = _now()
            execute_sql(
                home,
                "INSERT INTO projects (id, name, path, kind, created_at)"
                " VALUES ('proj_queued_reuse', 'proj_queued_reuse', ?, 'folder', ?)",
                (str(tmp_path), now),
            )
            unrelated = _spawn_sleeper()
            try:
                self._insert_running_task(
                    home, "proj_queued_reuse", "task_qreuse", "turn_qreuse",
                    unrelated.pid, None, None, status="queued", worker_token="bogus",
                )
                data, _ = orch_json(home, ["task", "status", "task_qreuse"])
                self.assertEqual(data["status"], "failed")
                self.assertEqual(data["error_code"], "worker_lost")
                self.assertEqual(data["latest_turn"]["error_code"], "worker_lost")
                self.assertIsNone(unrelated.poll())
            finally:
                if unrelated.poll() is None:
                    unrelated.kill()
                    unrelated.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
