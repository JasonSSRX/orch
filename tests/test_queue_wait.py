import io
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from helpers import temp_dir
from orch import db
from orch import worker as worker_mod
from orch.worker_queue import append_run_log, wait_for_claim
from orch.worker_state import fail_queued_turn

def _setup_db(home):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    db.init_db(home)
    conn = db.connect(home)
    conn.execute(
        "INSERT INTO projects (id, name, path, kind, created_at)"
        " VALUES ('proj_test', 'proj_test', ?, 'folder', '2026-01-01T00:00:00Z')",
        (str(home),),
    )
    return conn

def _add_task(conn, task_id, status="queued", active_turn_id=None):
    conn.execute(
        "INSERT INTO tasks (id, project_id, kind, title, task_type, agent_id, status,"
        " active_turn_id, created_at, updated_at)"
        " VALUES (?, 'proj_test', 'task', ?, 'edit', 'mock', ?, ?,"
        " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (task_id, task_id, status, active_turn_id),
    )

def _add_turn(conn, task_id, turn_id, status="queued", run_dir=None):
    run_dir = run_dir or f"/tmp/{task_id}/turn_1"
    conn.execute(
        "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, created_at)"
        " VALUES (?, ?, 1, ?, ?, '2026-01-01T00:00:00Z')",
        (turn_id, task_id, str(run_dir), status),
    )

def _add_pair(conn, home, task_id="task_q", turn_id="turn_q", status="queued"):
    run_dir = Path(home) / "runs" / task_id / "turn_1"
    _add_task(conn, task_id, status=status, active_turn_id=turn_id)
    _add_turn(conn, task_id, turn_id, status=status, run_dir=run_dir)
    return run_dir

class _Clock:
    def __init__(self, now=0.0):
        self.now = now
    def __call__(self):
        return self.now

def _sleep_fn(clock, delays, jump=0.0, on_sleep=None):
    def sleep_fn(delay):
        delays.append(delay)
        if on_sleep:
            on_sleep(len(delays))
        clock.now += delay + jump
    return sleep_fn

class WaitForClaimTest(unittest.TestCase):
    def test_budget_exhausted_and_clock_jump_timeout(self):
        for jump in (0.0, 100.0):
            with self.subTest(jump=jump), temp_dir() as tmp:
                home = Path(tmp) / "home"
                conn = _setup_db(home)
                try:
                    run_dir = _add_pair(conn, home)
                    run_dir.mkdir(parents=True)
                    cfg = {"timeouts": {"queue_wait_sec": 0.375, "queue_poll_sec": 0.25}}
                    clock, delays = _Clock(), []
                    with mock.patch("orch.worker_queue._try_claim", return_value=False):
                        outcome = wait_for_claim(
                            conn, cfg, home, "task_q", "turn_q",
                            clock=clock, sleep_fn=_sleep_fn(clock, delays, jump=jump),
                        )
                    self.assertEqual(outcome, "queue_timeout")
                    self.assertEqual(delays, [0.25, 0.125] if jump == 0.0 else [0.25])
                    self.assertTrue(all(d > 0 and d <= 0.25 for d in delays))
                    task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", ("task_q",))
                    turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", ("turn_q",))
                    self.assertEqual((task["status"], task["error_code"]), ("failed", "queue_timeout"))
                    self.assertEqual((turn["status"], turn["error_code"]), ("failed", "queue_timeout"))
                    self.assertTrue(turn["finished_at"])
                    log = (run_dir / "worker.log").read_text(encoding="utf-8")
                    self.assertIn("queue_timeout", log)
                    self.assertIn("wait_sec=0.375", log)
                    self.assertFalse((home / "runs" / "task_q" / "worker.log").exists())
                finally:
                    conn.close()
    def test_claim_on_deadline_round_succeeds(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            conn = _setup_db(home)
            try:
                _add_task(conn, "task_hold", status="running")
                run_dir = _add_pair(conn, home)
                run_dir.mkdir(parents=True)
                cfg = {
                    "limits": {"global": 1, "default_agent_concurrency": 1, "mock": 1},
                    "timeouts": {"queue_wait_sec": 0.25, "queue_poll_sec": 0.25},
                }
                clock, delays = _Clock(), []
                def on_sleep(_count):
                    conn.execute("UPDATE tasks SET status = 'done' WHERE id = 'task_hold'")
                with mock.patch("orch.worker_queue.fail_queued_turn") as fail_mock:
                    outcome = wait_for_claim(
                        conn, cfg, home, "task_q", "turn_q",
                        clock=clock, sleep_fn=_sleep_fn(clock, delays, on_sleep=on_sleep),
                    )
                self.assertEqual(outcome, "claimed")
                self.assertEqual(delays, [0.25])
                self.assertEqual(clock.now, 0.25)
                self.assertFalse(fail_mock.called)
                task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", ("task_q",))
                turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", ("turn_q",))
                self.assertEqual((task["status"], task["error_code"]), ("running", None))
                self.assertEqual(turn["status"], "running")
                self.assertFalse((run_dir / "worker.log").exists())
                self.assertFalse((home / "runs" / "task_q" / "worker.log").exists())
            finally:
                conn.close()
    def test_zero_queue_wait_waits_without_timeout_and_claims(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            conn = _setup_db(home)
            try:
                _add_task(conn, "task_hold", status="running")
                run_dir = _add_pair(conn, home)
                run_dir.mkdir(parents=True)
                cfg = {
                    "limits": {"global": 1, "default_agent_concurrency": 1, "mock": 1},
                    "timeouts": {"queue_wait_sec": 0, "queue_poll_sec": 0.2},
                }
                clock, delays = _Clock(), []
                def on_sleep(count):
                    if count == 3:
                        conn.execute("UPDATE tasks SET status = 'done' WHERE id = 'task_hold'")
                with mock.patch("orch.worker_queue.fail_queued_turn") as fail_mock:
                    outcome = wait_for_claim(
                        conn, cfg, home, "task_q", "turn_q", clock=clock,
                        sleep_fn=_sleep_fn(clock, delays, jump=100.0, on_sleep=on_sleep),
                    )
                self.assertEqual(outcome, "claimed")
                self.assertEqual(delays, [0.2, 0.2, 0.2])
                self.assertGreater(clock.now, 300.0)
                self.assertFalse(fail_mock.called)
                task = db.fetchone(conn, "SELECT status FROM tasks WHERE id = ?", ("task_q",))
                self.assertEqual(task["status"], "running")
                self.assertFalse((run_dir / "worker.log").exists())
                self.assertFalse((home / "runs" / "task_q" / "worker.log").exists())
            finally:
                conn.close()
    def test_cancelled_and_terminal_do_not_overwrite_or_log(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            conn = _setup_db(home)
            try:
                sentinel = b"sentinel-worker-log\n"
                run_dir = Path(home) / "runs" / "task_cancel" / "turn_1"
                run_dir.mkdir(parents=True)
                log_path = run_dir / "worker.log"
                log_path.write_bytes(sentinel)
                _add_task(conn, "task_cancel", status="cancelled", active_turn_id="turn_cancel")
                _add_turn(conn, "task_cancel", "turn_cancel", status="cancelled", run_dir=run_dir)
                self.assertEqual(
                    fail_queued_turn(conn, "task_cancel", "turn_cancel", "queue_timeout"),
                    ("noop", None),
                )
                self.assertEqual(log_path.read_bytes(), sentinel)
                cfg = {"timeouts": {"queue_wait_sec": 0.25, "queue_poll_sec": 0.25}}
                with mock.patch("orch.worker_queue._try_claim") as claim_mock:
                    outcome = wait_for_claim(conn, cfg, home, "task_cancel", "turn_cancel", clock=_Clock())
                self.assertEqual(outcome, "stopped")
                self.assertFalse(claim_mock.called)
                self.assertEqual(log_path.read_bytes(), sentinel)
                _add_task(conn, "task_term", status="failed", active_turn_id="turn_term")
                _add_turn(conn, "task_term", "turn_term", status="queued", run_dir=run_dir)
                self.assertEqual(
                    fail_queued_turn(conn, "task_term", "turn_term", "queue_timeout"), ("noop", None),
                )
                _add_task(conn, "task_term2", status="queued", active_turn_id="turn_term2")
                _add_turn(conn, "task_term2", "turn_term2", status="done", run_dir=run_dir)
                self.assertEqual(
                    fail_queued_turn(conn, "task_term2", "turn_term2", "queue_timeout"), ("noop", None),
                )
                self.assertEqual(log_path.read_bytes(), sentinel)
                self.assertFalse((Path(home) / "runs" / "task_cancel" / "worker.log").exists())
            finally:
                conn.close()
    def test_queue_db_errors_return_wait_db_error(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            conn = _setup_db(home)
            try:
                run_dir = _add_pair(conn, home)
                run_dir.mkdir(parents=True)
                locked = sqlite3.OperationalError("locked")
                for qws in (0.25, 0):
                    cfg = {"timeouts": {"queue_wait_sec": qws, "queue_poll_sec": 0.25}}
                    clock, delays = _Clock(), []
                    with mock.patch("orch.worker_queue._try_claim", side_effect=locked):
                        outcome = wait_for_claim(
                            conn, cfg, home, "task_q", "turn_q",
                            clock=clock, sleep_fn=_sleep_fn(clock, delays),
                        )
                    self.assertEqual(outcome, "wait_db_error", qws)
                    self.assertEqual(delays, [])
                for qws in (0.25, 0):
                    with mock.patch("orch.worker_queue.db.fetchone", side_effect=locked):
                        outcome = wait_for_claim(
                            conn, {"timeouts": {"queue_wait_sec": qws}},
                            home, "task_q", "turn_q", clock=_Clock(),
                        )
                    self.assertEqual(outcome, "wait_db_error", qws)
                clock, delays = _Clock(), []
                cfg = {"timeouts": {"queue_wait_sec": 0.25, "queue_poll_sec": 0.25}}
                with mock.patch("orch.worker_queue._try_claim", return_value=False), \
                        mock.patch("orch.worker_queue.fail_queued_turn", side_effect=locked):
                    outcome = wait_for_claim(
                        conn, cfg, home, "task_q", "turn_q", clock=clock,
                        sleep_fn=_sleep_fn(clock, delays),
                    )
                self.assertEqual(outcome, "wait_db_error")
                self.assertEqual(delays, [0.25])
                self.assertFalse((run_dir / "worker.log").exists())
                self.assertFalse((home / "runs" / "task_q" / "worker.log").exists())
            finally:
                conn.close()

class AppendRunLogTest(unittest.TestCase):
    def test_append_run_log_safety_paths_and_lf(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            base = home / "runs" / "task_ok"
            turn_dir = base / "turn_1"
            turn_dir.mkdir(parents=True)
            other_turn = home / "runs" / "task_other" / "turn_1"
            other_turn.mkdir(parents=True)
            self.assertIsNone(append_run_log(home, "task_ok", "other.log", "x", run_dir=turn_dir))
            self.assertIsNone(append_run_log(home, "task_ok", "../evil.log", "x", run_dir=turn_dir))
            self.assertIsNone(append_run_log(home, "task_ok", "worker.log", "x"))
            self.assertIsNone(append_run_log(home, "task_ok", "worker.log", "x", run_dir=base))
            self.assertIsNone(
                append_run_log(home, "task_ok", "worker.log", "x", run_dir=other_turn)
            )
            traversal = home / "runs" / "task_ok" / ".." / "task_other" / "turn_1"
            self.assertIsNone(
                append_run_log(home, "task_ok", "worker.log", "x", run_dir=traversal)
            )
            self.assertFalse((base / "worker.log").exists())
            self.assertFalse((other_turn / "worker.log").exists())
            for bad_id in ("../x", "a/b", "a\\b", "", "x" * 81):
                self.assertIsNone(append_run_log(home, bad_id, "worker.log", "x", run_dir=turn_dir))
            self.assertFalse((home / "worker.log").exists())
            path = append_run_log(home, "task_ok", "worker.log", "line1", run_dir=turn_dir)
            self.assertEqual(path, turn_dir / "worker.log")
            append_run_log(home, "task_ok", "worker.log", "line2\n", run_dir=turn_dir)
            self.assertEqual((turn_dir / "worker.log").read_bytes(), b"line1\nline2\n")
            self.assertFalse((base / "worker.log").exists())
            self.assertIsNone(append_run_log(home, "task_ok", "worker_boot.log", "x", run_dir=turn_dir))
            self.assertFalse((turn_dir / "worker_boot.log").exists())
            boot = append_run_log(home, "task_ok", "worker_boot.log", "boot")
            self.assertEqual(boot, base / "worker_boot.log")
            self.assertEqual((base / "worker_boot.log").read_bytes(), b"boot\n")
            missing_dir = base / "turn_missing"
            self.assertIsNone(
                append_run_log(home, "task_ok", "worker.log", "x", run_dir=missing_dir)
            )
            self.assertFalse(missing_dir.exists())
            missing = home / "runs" / "task_missing"
            self.assertIsNone(append_run_log(home, "task_missing", "worker_boot.log", "x"))
            self.assertIsNone(
                append_run_log(home, "task_missing", "worker.log", "x",
                               run_dir=missing / "turn_1")
            )
            self.assertFalse(missing.exists())

class _ConnSpy:
    def __init__(self, conn):
        self._conn = conn
        self.closed = False
    def close(self):
        self.closed = True
        return self._conn.close()
    def __getattr__(self, name):
        return getattr(self._conn, name)

class _DbProxy:
    def __init__(self, real_db, spies, fetchone_exc=None):
        self._real = real_db
        self._spies = spies
        self._fetchone_exc = fetchone_exc
    def connect(self, home):
        spy = _ConnSpy(self._real.connect(home))
        self._spies.append(spy)
        return spy
    def fetchone(self, conn, sql, params=()):
        if self._fetchone_exc is not None:
            raise self._fetchone_exc
        return self._real.fetchone(conn, sql, params)
    def __getattr__(self, name):
        return getattr(self._real, name)

def _run_mock_worker(tmp, task_id, turn_id, rows=({}, {}), rows_exc=None,
                     claim="wait_db_error", claim_exc=None, make_run_dir=True,
                     fetchone_exc=None):
    home = Path(tmp) / "home"
    home.mkdir()
    if make_run_dir:
        (home / "runs" / task_id).mkdir(parents=True)
    spies = []
    rows_mock = mock.Mock(side_effect=rows_exc) if rows_exc is not None else mock.Mock(return_value=rows)
    claim_mock = mock.Mock(side_effect=claim_exc) if claim_exc is not None else mock.Mock(return_value=claim)
    execute_mock, fail_mock = mock.Mock(), mock.Mock()
    with mock.patch.dict(os.environ, {"ORCH_HOME": str(home)}), \
            mock.patch("sys.stdin", io.StringIO("")), \
            mock.patch.object(worker_mod, "db", _DbProxy(db, spies, fetchone_exc)), \
            mock.patch.object(worker_mod, "create_job_for_current_process", return_value=True), \
            mock.patch.object(worker_mod, "wait_for_rows", rows_mock), \
            mock.patch.object(worker_mod, "wait_for_claim", claim_mock), \
            mock.patch.object(worker_mod, "_execute", execute_mock), \
            mock.patch.object(worker_mod, "fail_worker_error", fail_mock):
        rc = worker_mod.worker_main(task_id, turn_id)
    return rc, home, spies, execute_mock, fail_mock

class WorkerMainQueueStageTest(unittest.TestCase):
    def _assert_nonzero(self, tmp, task_id, turn_id, **kwargs):
        rc, home, spies, execute, fail_mock = _run_mock_worker(tmp, task_id, turn_id, **kwargs)
        self.assertEqual(rc, 1)
        self.assertFalse(execute.called)
        self.assertFalse(fail_mock.called)
        self.assertTrue(spies[0].closed)
        return home
    def _boot_text(self, home, task_id):
        return (home / "runs" / task_id / "worker_boot.log").read_text(encoding="utf-8")
    def test_worker_main_wait_db_error_and_exception(self):
        with temp_dir() as tmp:
            home = self._assert_nonzero(tmp, "task_q", "turn_q", claim="wait_db_error")
            boot = self._boot_text(home, "task_q")
            self.assertIn("worker_queue_db_error", boot)
            self.assertIn("wait_db_error", boot)
        with temp_dir() as tmp:
            home = self._assert_nonzero(
                tmp, "task_q", "turn_q",
                claim_exc=sqlite3.OperationalError("locked sk-secret123456"),
            )
            boot = self._boot_text(home, "task_q")
            self.assertIn("worker_queue_db_error", boot)
            self.assertIn("OperationalError", boot)
            self.assertIn("[REDACTED]", boot)
            self.assertNotIn("sk-secret123456", boot)
    def test_worker_main_wait_for_rows_missing_or_error_returns_nonzero(self):
        with temp_dir() as tmp:
            home = self._assert_nonzero(tmp, "task_miss", "turn_miss", rows=None)
            boot = self._boot_text(home, "task_miss")
            self.assertIn("worker_boot_missing_task task_id=task_miss turn_id=turn_miss", boot)
        with temp_dir() as tmp:
            home = self._assert_nonzero(
                tmp, "task_nodir", "turn_nodir", rows=None, make_run_dir=False,
            )
            self.assertFalse((home / "runs" / "task_nodir").exists())
        with temp_dir() as tmp:
            home = self._assert_nonzero(
                tmp, "task_err", "turn_err",
                rows_exc=sqlite3.OperationalError("db down sk-secret123456"),
            )
            boot = self._boot_text(home, "task_err")
            self.assertIn("worker_queue_db_error", boot)
            self.assertIn("[REDACTED]", boot)
            self.assertNotIn("sk-secret123456", boot)
        with temp_dir() as tmp:
            home = self._assert_nonzero(
                tmp, "task_err2", "turn_err2",
                rows_exc=sqlite3.OperationalError("db down"), make_run_dir=False,
            )
            self.assertFalse((home / "runs" / "task_err2").exists())
    def test_worker_main_stopped_and_queue_timeout_return_zero(self):
        for outcome in ("stopped", "queue_timeout"):
            with self.subTest(outcome=outcome), temp_dir() as tmp:
                rc, home, spies, execute, fail_mock = _run_mock_worker(
                    tmp, "task_q", "turn_q", claim=outcome,
                )
                self.assertEqual(rc, 0)
                self.assertFalse(execute.called)
                self.assertFalse(fail_mock.called)
                self.assertTrue(spies[0].closed)
    def test_worker_main_claimed_refetch_error_uses_fail_worker_error(self):
        with temp_dir() as tmp:
            rc, home, spies, execute, fail_mock = _run_mock_worker(
                tmp, "task_q", "turn_q", claim="claimed",
                fetchone_exc=sqlite3.OperationalError("locked"),
            )
            self.assertEqual(rc, 0)
            self.assertFalse(execute.called)
            self.assertTrue(fail_mock.called)
            self.assertEqual(fail_mock.call_args.kwargs.get("error_code"), "worker_error")
            self.assertTrue(spies[0].closed)

if __name__ == "__main__":
    unittest.main()
