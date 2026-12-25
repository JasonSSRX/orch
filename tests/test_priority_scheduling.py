import unittest
from pathlib import Path

from helpers import temp_dir
from orch import db
from orch.worker import _try_claim


def _setup_conn(home, tmp_path):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    db.init_db(home)
    conn = db.connect(home)
    conn.execute(
        "INSERT INTO projects (id, name, path, kind, created_at) VALUES (?, ?, ?, ?, ?)",
        ("proj_test", "proj_test", str(tmp_path), "folder", "2026-01-01T00:00:00Z"),
    )
    return conn


def _add_task(conn, task_id, status="queued", priority="normal", agent_id="mock",
              created_at="2026-01-01T00:00:00Z"):
    conn.execute(
        "INSERT INTO tasks (id, project_id, kind, title, task_type, agent_id, status,"
        " priority, created_at, updated_at) VALUES (?, ?, 'task', ?, 'edit', ?, ?, ?, ?, ?)",
        (task_id, "proj_test", task_id, agent_id, status, priority,
         created_at, created_at),
    )


def _add_turn(conn, task_id, turn_id, turn_no=1, status="queued"):
    conn.execute(
        "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (turn_id, task_id, turn_no, f"/tmp/{task_id}/turn_{turn_no}", status,
         "2026-01-01T00:00:00Z"),
    )


class PrioritySchedulingTest(unittest.TestCase):
    def test_priority_order_and_fifo(self):
        with temp_dir() as tmp:
            conn = _setup_conn(Path(tmp) / "home", Path(tmp))
            cfg = {"limits": {"global": 10, "default_agent_concurrency": 10, "mock": 10}}
            _add_task(conn, "task_low", priority="low", created_at="2026-01-01T00:00:00Z")
            _add_turn(conn, "task_low", "turn_low")
            _add_task(conn, "task_high_late", priority="high", created_at="2026-01-01T00:00:02Z")
            _add_turn(conn, "task_high_late", "turn_high_late")
            _add_task(conn, "task_high_early", priority="high", created_at="2026-01-01T00:00:01Z")
            _add_turn(conn, "task_high_early", "turn_high_early")
            _add_task(conn, "task_normal", priority="normal", created_at="2026-01-01T00:00:00Z")
            _add_turn(conn, "task_normal", "turn_normal")
            try:
                self.assertFalse(_try_claim(conn, cfg, "task_low", "turn_low"))
                self.assertFalse(_try_claim(conn, cfg, "task_high_late", "turn_high_late"))
                self.assertTrue(_try_claim(conn, cfg, "task_high_early", "turn_high_early"))
                row = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", ("task_high_early",))
                self.assertEqual(row["status"], "running")
                self.assertEqual(row["active_turn_id"], "turn_high_early")
                self.assertTrue(row["worker_token"])
                turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", ("turn_high_early",))
                self.assertEqual(turn["status"], "running")
                self.assertTrue(turn["started_at"])
                self.assertTrue(_try_claim(conn, cfg, "task_high_late", "turn_high_late"))
                self.assertFalse(_try_claim(conn, cfg, "task_low", "turn_low"))
                self.assertTrue(_try_claim(conn, cfg, "task_normal", "turn_normal"))
                self.assertTrue(_try_claim(conn, cfg, "task_low", "turn_low"))
            finally:
                conn.close()

    def test_same_priority_fifo_by_created_at_id_and_turn_no(self):
        with temp_dir() as tmp:
            conn = _setup_conn(Path(tmp) / "home", Path(tmp))
            cfg = {"limits": {"global": 10, "default_agent_concurrency": 10, "mock": 10}}
            _add_task(conn, "task_c", created_at="2026-01-01T00:00:01Z")
            _add_turn(conn, "task_c", "turn_c")
            _add_task(conn, "task_b", created_at="2026-01-01T00:00:02Z")
            _add_turn(conn, "task_b", "turn_b")
            _add_task(conn, "task_a", created_at="2026-01-01T00:00:02Z")
            _add_turn(conn, "task_a", "turn_a1", turn_no=1)
            _add_turn(conn, "task_a", "turn_a2", turn_no=2)
            try:
                self.assertFalse(_try_claim(conn, cfg, "task_b", "turn_b"))
                self.assertFalse(_try_claim(conn, cfg, "task_a", "turn_a2"))
                self.assertTrue(_try_claim(conn, cfg, "task_c", "turn_c"))
                self.assertFalse(_try_claim(conn, cfg, "task_b", "turn_b"))
                self.assertFalse(_try_claim(conn, cfg, "task_a", "turn_a2"))
                self.assertTrue(_try_claim(conn, cfg, "task_a", "turn_a1"))
                self.assertTrue(_try_claim(conn, cfg, "task_b", "turn_b"))
            finally:
                conn.close()

    def test_skips_infeasible_high_priority_agent(self):
        with temp_dir() as tmp:
            conn = _setup_conn(Path(tmp) / "home", Path(tmp))
            cfg = {"limits": {
                "global": 5, "default_agent_concurrency": 1,
                "agentA": 1, "agentB": 1,
            }}
            _add_task(conn, "task_running_a", status="running", agent_id="agentA")
            _add_turn(conn, "task_running_a", "turn_running_a", status="running")
            _add_task(
                conn, "task_high_a", priority="high", agent_id="agentA",
                created_at="2026-01-01T00:00:01Z",
            )
            _add_turn(conn, "task_high_a", "turn_high_a")
            _add_task(
                conn, "task_normal_b", priority="normal", agent_id="agentB",
                created_at="2026-01-01T00:00:02Z",
            )
            _add_turn(conn, "task_normal_b", "turn_normal_b")
            try:
                self.assertFalse(_try_claim(conn, cfg, "task_high_a", "turn_high_a"))
                high = db.fetchone(conn, "SELECT status FROM tasks WHERE id = ?", ("task_high_a",))
                self.assertEqual(high["status"], "queued")
                self.assertTrue(_try_claim(conn, cfg, "task_normal_b", "turn_normal_b"))
            finally:
                conn.close()

    def test_full_concurrency_returns_false(self):
        with temp_dir() as tmp:
            conn = _setup_conn(Path(tmp) / "home", Path(tmp))
            cfg = {"limits": {
                "global": 2, "default_agent_concurrency": 1,
                "agentA": 1, "agentB": 1,
            }}
            _add_task(conn, "task_running_a", status="running", agent_id="agentA")
            _add_turn(conn, "task_running_a", "turn_running_a", status="running")
            _add_task(conn, "task_blocked_a", priority="high", agent_id="agentA")
            _add_turn(conn, "task_blocked_a", "turn_blocked_a")
            try:
                self.assertFalse(_try_claim(conn, cfg, "task_blocked_a", "turn_blocked_a"))
                cfg_global_full = {"limits": {
                    "global": 1, "default_agent_concurrency": 3,
                    "agentA": 3, "agentB": 3,
                }}
                _add_task(conn, "task_other_b", agent_id="agentB")
                _add_turn(conn, "task_other_b", "turn_other_b")
                self.assertFalse(_try_claim(conn, cfg_global_full, "task_other_b", "turn_other_b"))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
