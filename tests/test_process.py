import os
import subprocess
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from helpers import (
    PYTHON, execute_sql, init_home, orch_json, temp_dir, wait_until,
)
from orch import db, process
from orch.process import (
    job_exists, kill_tree, process_alive_token, process_alive_verified,
    process_start_token, terminate_process_token, worker_job_name,
)
from orch.task_ops import reconcile_dead_workers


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

    def test_process_alive_verified_requires_token(self):
        token = process_start_token(os.getpid())
        self.assertTrue(token)
        self.assertTrue(process_alive_verified(os.getpid(), token))
        for missing in (None, "", "wrong-token"):
            self.assertFalse(process_alive_verified(os.getpid(), missing))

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

    def test_missing_worker_token_is_not_alive_without_job(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            init_home(home)
            now = _now()
            execute_sql(
                home,
                "INSERT INTO projects (id, name, path, kind, created_at)"
                " VALUES ('proj_notoken', 'proj_notoken', ?, 'folder', ?)",
                (str(tmp_path), now),
            )
            unrelated = _spawn_sleeper()
            try:
                for task_id, turn_id, status in (
                    ("task_nt_run", "turn_nt_run", "running"),
                    ("task_nt_queue", "turn_nt_queue", "queued"),
                ):
                    self._insert_running_task(
                        home, "proj_notoken", task_id, turn_id,
                        unrelated.pid, None, None, status=status, worker_token=None,
                    )
                conn = db.connect(home)
                try:
                    cleaned = reconcile_dead_workers(conn)
                    self.assertEqual(set(cleaned), {"task_nt_run", "task_nt_queue"})
                    for task_id, turn_id in (
                        ("task_nt_run", "turn_nt_run"),
                        ("task_nt_queue", "turn_nt_queue"),
                    ):
                        task = db.fetchone(conn, "SELECT status, error_code FROM tasks WHERE id = ?", (task_id,))
                        turn = db.fetchone(conn, "SELECT status, error_code FROM task_turns WHERE id = ?", (turn_id,))
                        self.assertEqual((task["status"], task["error_code"]), ("failed", "worker_lost"))
                        self.assertEqual((turn["status"], turn["error_code"]), ("failed", "worker_lost"))
                finally:
                    conn.close()
                for task_id in ("task_nt_run", "task_nt_queue"):
                    data, _ = orch_json(home, ["task", "status", task_id])
                    self.assertFalse(data["worker_alive"])
                self.assertIsNone(unrelated.poll())
                self.assertTrue(process_alive_token(unrelated.pid, process_start_token(unrelated.pid)))
            finally:
                if unrelated.poll() is None:
                    unrelated.kill()
                    unrelated.wait(timeout=10)


class JobExistsTest(unittest.TestCase):
    def test_job_exists_empty_and_missing(self):
        self.assertFalse(job_exists(""))
        self.assertFalse(job_exists(None))
        self.assertFalse(job_exists(r"Local\orch_w_missing_" + uuid.uuid4().hex))

    def test_job_exists_windows_roundtrip(self):
        if os.name != "nt":
            self.assertFalse(job_exists(r"Local\orch_w_task_any_turn_any"))
            return
        name = f"Local\\orch_w_{os.getpid()}_{uuid.uuid4().hex}"
        k32 = process._kernel32()
        handle = k32.CreateJobObjectW(None, name)
        self.assertTrue(handle)
        try:
            self.assertTrue(job_exists(name))
            self.assertTrue(job_exists(name))
        finally:
            k32.CloseHandle(handle)
        self.assertFalse(job_exists(name))

    def test_job_exists_close_handle_failure_keeps_true(self):
        if os.name != "nt":
            self.assertFalse(job_exists(r"Local\orch_w_task_any_turn_any"))
            return
        name = r"Local\orch_w_fake_handle"
        fake_handle = object()
        fake_k32 = mock.Mock()
        fake_k32.CloseHandle.side_effect = OSError("close failed")
        with mock.patch.object(process, "open_job", return_value=fake_handle) as opened, \
             mock.patch.object(process, "_kernel32", return_value=fake_k32):
            self.assertTrue(job_exists(name))
        opened.assert_called_once_with(name)
        fake_k32.CloseHandle.assert_called_once_with(fake_handle)


if __name__ == "__main__":
    unittest.main()
