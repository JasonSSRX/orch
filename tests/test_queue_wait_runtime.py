import subprocess
import sys
import time
import unittest
from pathlib import Path

from helpers import (
    create_project, kill_pid, orch_json, pid_alive, query_rows, submit, temp_dir,
    wait_dead, wait_task, wait_until, write_config, write_file,
)
from orch import db
from orch.task_ops import reconcile_dead_workers
from orch.worker_queue import wait_for_rows


def _running_with_agent(home, task_id):
    rows = query_rows(
        home,
        "SELECT status, worker_pid, agent_pid FROM tasks WHERE id = ?",
        (task_id,),
    )
    if rows and rows[0]["status"] == "running" and rows[0]["agent_pid"]:
        return rows[0]
    return None


def _cleanup_tasks(home, task_ids, pids):
    for task_id in task_ids:
        if not task_id:
            continue
        try:
            orch_json(home, ["task", "cancel", task_id], expect_ok=False)
        except Exception:
            pass
        try:
            rows = query_rows(
                home,
                "SELECT worker_pid, agent_pid FROM tasks WHERE id = ?",
                (task_id,),
            )
            for row in rows:
                for key in ("worker_pid", "agent_pid"):
                    if row.get(key):
                        pids.add(row[key])
        except Exception:
            pass
    for pid in list(pids):
        if not pid:
            continue
        try:
            wait_dead(pid)
        except AssertionError:
            kill_pid(pid)
            try:
                wait_dead(pid)
            except AssertionError:
                pass


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _fake_sleep(clock, delays):
    def sleep_fn(delay):
        delays.append(delay)
        clock.now += delay
    return sleep_fn


class QueueWaitRuntimeTest(unittest.TestCase):
    def test_queue_timeout_then_retry_succeeds(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(
                home,
                "[limits]\nglobal = 1\nmock = 1\n"
                "[timeouts]\nqueue_wait_sec = 0.5\nqueue_poll_sec = 0.05\n",
            )
            project = create_project(home, tmp_path, "pqtimeout", "git")
            pa = write_file(tmp_path / "pa.txt", "MOCK_SLEEP 30\nMOCK_FINAL A\n")
            pb = write_file(tmp_path / "pb.txt", "MOCK_SLEEP 0.1\nMOCK_FINAL B_RETRY\n")
            pids = set()
            tid_a = tid_b = None
            try:
                resp_a, _ = submit(home, project["id"], "task a", pa)
                tid_a = resp_a["task_id"]
                row_a = wait_until(
                    lambda: _running_with_agent(home, tid_a),
                    timeout=15, interval=0.1, message="task A running with agent_pid",
                )
                pids.update([row_a["worker_pid"], row_a["agent_pid"]])
                resp_b, _ = submit(home, project["id"], "task b", pb)
                tid_b = resp_b["task_id"]
                row_b = query_rows(
                    home,
                    "SELECT status, worker_pid, error_code FROM tasks WHERE id = ?",
                    (tid_b,),
                )[0]
                self.assertEqual(row_b["status"], "queued")
                self.assertIsNone(row_b["error_code"])
                if row_b.get("worker_pid"):
                    pids.add(row_b["worker_pid"])
                status_b = wait_task(home, tid_b, timeout=20)
                self.assertEqual(status_b["status"], "failed", status_b)
                self.assertEqual(status_b["error_code"], "queue_timeout")
                self.assertEqual(status_b["latest_turn"]["status"], "failed")
                self.assertEqual(status_b["latest_turn"]["error_code"], "queue_timeout")
                turns_b = query_rows(
                    home,
                    "SELECT turn_no, status, error_code FROM task_turns WHERE task_id = ?"
                    " ORDER BY turn_no",
                    (tid_b,),
                )
                self.assertEqual(
                    [(t["turn_no"], t["status"], t["error_code"]) for t in turns_b],
                    [(1, "failed", "queue_timeout")],
                )
                log_path = home / "runs" / tid_b / "turn_1" / "worker.log"
                self.assertTrue(log_path.is_file(), log_path)
                self.assertIn("queue_timeout", log_path.read_text(encoding="utf-8"))
                self.assertFalse((home / "runs" / tid_b / "worker.log").exists())
                row_a_now = query_rows(
                    home, "SELECT status FROM tasks WHERE id = ?", (tid_a,),
                )[0]
                self.assertEqual(row_a_now["status"], "running")
                if row_b.get("worker_pid"):
                    wait_dead(row_b["worker_pid"], timeout=10)
                    pids.discard(row_b["worker_pid"])
                cancelled, _ = orch_json(home, ["task", "cancel", tid_a])
                self.assertTrue(cancelled["cancelled"])
                wait_dead(row_a["worker_pid"], timeout=10)
                wait_dead(row_a["agent_pid"], timeout=10)
                pids.discard(row_a["worker_pid"])
                pids.discard(row_a["agent_pid"])
                retry, _ = orch_json(
                    home, ["task", "retry", tid_b, "--prompt-file", str(pb)],
                )
                self.assertEqual(retry["task_id"], tid_b)
                status_b2 = wait_task(home, tid_b, timeout=40)
                self.assertEqual(status_b2["status"], "done", status_b2)
                result_b, _ = orch_json(home, ["task", "result", tid_b])
                self.assertEqual(result_b["final_message"].strip(), "B_RETRY")
                turns_b2 = query_rows(
                    home,
                    "SELECT turn_no, status, error_code FROM task_turns WHERE task_id = ?"
                    " ORDER BY turn_no",
                    (tid_b,),
                )
                self.assertEqual(len(turns_b2), 2)
                self.assertEqual(
                    (turns_b2[0]["turn_no"], turns_b2[0]["status"], turns_b2[0]["error_code"]),
                    (1, "failed", "queue_timeout"),
                )
                self.assertEqual((turns_b2[1]["turn_no"], turns_b2[1]["status"]), (2, "done"))
            finally:
                _cleanup_tasks(home, (tid_a, tid_b), pids)

    def test_zero_queue_wait_stays_queued_then_claims_after_release(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(
                home,
                "[limits]\nglobal = 1\nmock = 1\n"
                "[timeouts]\nqueue_wait_sec = 0\nqueue_poll_sec = 0.05\n",
            )
            project = create_project(home, tmp_path, "pqzero", "git")
            pa = write_file(tmp_path / "pa.txt", "MOCK_SLEEP 30\nMOCK_FINAL A\n")
            pb = write_file(tmp_path / "pb.txt", "MOCK_SLEEP 0.1\nMOCK_FINAL B_ZERO\n")
            pids = set()
            tid_a = tid_b = None
            try:
                resp_a, _ = submit(home, project["id"], "task a", pa)
                tid_a = resp_a["task_id"]
                row_a = wait_until(
                    lambda: _running_with_agent(home, tid_a),
                    timeout=15, interval=0.1, message="task A running with agent_pid",
                )
                pids.update([row_a["worker_pid"], row_a["agent_pid"]])
                resp_b, _ = submit(home, project["id"], "task b", pb)
                tid_b = resp_b["task_id"]
                row_b = query_rows(
                    home,
                    "SELECT status, worker_pid FROM tasks WHERE id = ?",
                    (tid_b,),
                )[0]
                self.assertEqual(row_b["status"], "queued")
                self.assertTrue(row_b["worker_pid"])
                pids.add(row_b["worker_pid"])
                time.sleep(1.0)
                task_b = query_rows(
                    home,
                    "SELECT status, error_code, worker_pid FROM tasks WHERE id = ?",
                    (tid_b,),
                )[0]
                turn_b = query_rows(
                    home,
                    "SELECT status, error_code FROM task_turns WHERE task_id = ?"
                    " ORDER BY turn_no DESC LIMIT 1",
                    (tid_b,),
                )[0]
                self.assertEqual(task_b["status"], "queued")
                self.assertIsNone(task_b["error_code"])
                self.assertEqual(turn_b["status"], "queued")
                self.assertIsNone(turn_b["error_code"])
                self.assertTrue(pid_alive(task_b["worker_pid"]))
                cancelled, _ = orch_json(home, ["task", "cancel", tid_a])
                self.assertTrue(cancelled["cancelled"])
                wait_dead(row_a["worker_pid"], timeout=10)
                wait_dead(row_a["agent_pid"], timeout=10)
                pids.discard(row_a["worker_pid"])
                pids.discard(row_a["agent_pid"])
                status_b = wait_task(home, tid_b, timeout=30)
                self.assertEqual(status_b["status"], "done", status_b)
                result_b, _ = orch_json(home, ["task", "result", tid_b])
                self.assertEqual(result_b["final_message"].strip(), "B_ZERO")
                turns_b = query_rows(
                    home,
                    "SELECT status, error_code FROM task_turns WHERE task_id = ?",
                    (tid_b,),
                )
                self.assertEqual(len(turns_b), 1)
                self.assertEqual(turns_b[0]["status"], "done")
                self.assertIsNone(turns_b[0]["error_code"])
            finally:
                _cleanup_tasks(home, (tid_a, tid_b), pids)

    def test_p7_missing_row_reconcile_marks_worker_lost(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            db.init_db(home)
            conn = db.connect(home)
            try:
                clock = _Clock()
                delays = []
                result = wait_for_rows(
                    conn, "task_p7", "turn_p7", timeout_sec=10.0,
                    clock=clock, sleep_fn=_fake_sleep(clock, delays),
                )
                self.assertIsNone(result)
                self.assertGreaterEqual(clock.now, 10.0)
                self.assertTrue(delays)
                self.assertTrue(all(0 < d <= 0.05 for d in delays))
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0,
                )
                proc = subprocess.Popen([sys.executable, "-c", "pass"])
                proc.wait(timeout=10)
                dead_pid = proc.pid
                run_dir = home / "runs" / "task_p7" / "turn_1"
                run_dir.mkdir(parents=True)
                conn.execute(
                    "INSERT INTO projects (id, name, path, kind, created_at)"
                    " VALUES ('proj_p7', 'proj_p7', ?, 'folder', '2026-01-01T00:00:00Z')",
                    (str(Path(tmp)),),
                )
                conn.execute(
                    "INSERT INTO tasks (id, project_id, kind, title, task_type, agent_id,"
                    " status, active_turn_id, worker_pid, created_at, updated_at)"
                    " VALUES ('task_p7', 'proj_p7', 'task', 'p7', 'edit', 'mock',"
                    " 'queued', 'turn_p7', ?, '2026-01-01T00:00:00Z',"
                    " '2026-01-01T00:00:00Z')",
                    (dead_pid,),
                )
                conn.execute(
                    "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, created_at)"
                    " VALUES ('turn_p7', 'task_p7', 1, ?, 'queued', '2026-01-01T00:00:00Z')",
                    (str(run_dir),),
                )
                cleaned = reconcile_dead_workers(conn)
                self.assertIn("task_p7", cleaned)
                task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", ("task_p7",))
                turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", ("turn_p7",))
                self.assertEqual((task["status"], task["error_code"]), ("failed", "worker_lost"))
                self.assertEqual((turn["status"], turn["error_code"]), ("failed", "worker_lost"))
                self.assertTrue(turn["finished_at"])
                self.assertTrue(task["updated_at"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
