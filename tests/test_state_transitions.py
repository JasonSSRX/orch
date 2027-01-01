import ast, re, unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from helpers import temp_dir, write_file
from orch import db, task_support
from orch.errors import OrchError
from orch.integration import _set_integrating, update_group_fenced
from orch.retry_ops import retry_task
from orch.state_machine import (
    CLOSED_GROUP_STATUSES, FENCED_GROUP_STATUS_TARGETS, FIELDS, GROUP_STATUSES,
    GROUP_TRANSITIONS, TASK_STATUSES, TASK_TRANSITIONS, TERMINAL_TASK_STATUSES,
    TRANSITIONS, TURN_STATUSES, TURN_TRANSITIONS, transition, transition_where,
)
from orch.task_ops import cancel_task, reconcile_dead_workers
from orch.tasks import continue_task
from orch.worker_helpers import fail_worker_error
from orch.worker_state import _finish_db, _try_claim, fail_queued_turn

ROOT = Path(__file__).resolve().parents[1]
NOW, CFG = "2027-01-01T00:00:00Z", {"timeouts": {"task_sec": 1800}}
AGENT = {"id": "mock", "enabled": True, "capabilities": ["exec_json", "resume", "workspace_write"]}

class _SpyConn:
    def __init__(self, conn):
        self.conn, self.calls = conn, []
    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        return self.conn.execute(sql, params)

@contextmanager
def _registration_patches(target):
    with ExitStack() as stack:
        stack.enter_context(mock.patch("orch.tasks._persist_decision", return_value=None))
        for name, value in (("_advisor_evaluate", {"snapshot": {"decision_type": "test"}, "decision_id": "d1", "applied_timeout": None}),
                            ("make_registration_snapshot", {}), ("snapshots_match", True),
                            ("spawn_worker", 4242), ("process_start_token", "start-tok")):
            stack.enter_context(mock.patch(f"orch.{target}.{name}", return_value=value))
        yield

class _DbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = temp_dir()
        self.tmp = Path(self._tmp.__enter__())
        self.home = self.tmp / "home"
        self.home.mkdir(parents=True)
        db.init_db(self.home)
        self.conn = db.connect(self.home)
        self.insert("projects", {"id": "p1", "name": "p1", "path": str(self.tmp / "proj"), "kind": "git", "created_at": NOW})
    def tearDown(self):
        self.conn.close()
        self._tmp.__exit__(None, None, None)
    def insert(self, table, row):
        self.conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))
    def add_task(self, tid="t1", status="queued", **extra):
        self.insert("tasks", {"id": tid, "project_id": "p1", "kind": "task", "title": "t",
                              "task_type": "edit", "status": status, "created_at": NOW, "updated_at": NOW, **extra})
    def add_turn(self, tid="turn1", task_id="t1", turn_no=1, status="queued", **extra):
        self.insert("task_turns", {"id": tid, "task_id": task_id, "turn_no": turn_no,
                                   "run_dir": str(self.tmp / "runs" / task_id / f"turn_{turn_no}"),
                                   "status": status, "created_at": NOW, **extra})
    def row(self, table, rid):
        return db.fetchone(self.conn, f"SELECT * FROM {table} WHERE id = ?", (rid,))

class StateMachineModelTest(unittest.TestCase):
    def test_constants_and_transition_topology(self):
        self.assertEqual(TASK_STATUSES, TURN_STATUSES, ("queued", "running", "done", "failed", "cancelled", "timeout"))
        self.assertEqual(set(GROUP_STATUSES), {"open", "integrating", "verified", "needs_integration", "failed"})
        self.assertEqual((task_support.TERMINAL_STATUSES, TERMINAL_TASK_STATUSES), (("done", "failed", "cancelled", "timeout"),) * 2)
        self.assertEqual((task_support.CLOSED_GROUP_STATUSES, CLOSED_GROUP_STATUSES), (("verified", "integrating", "needs_integration"),) * 2)
        self.assertEqual(FENCED_GROUP_STATUS_TARGETS, frozenset({"verified", "needs_integration", "failed"}))
        expected = {
            "task": {"queued": {"running", "failed", "cancelled"}, "running": {"done", "failed", "timeout", "cancelled"},
                     "done": {"queued"}, "failed": {"queued"}, "cancelled": {"queued"}, "timeout": {"queued"}},
            "turn": {"queued": {"running", "failed", "cancelled"}, "running": {"done", "failed", "timeout", "cancelled"},
                     "done": set(), "failed": set(), "cancelled": set(), "timeout": set()},
            "group": {"open": {"integrating"}, "failed": {"integrating"}, "needs_integration": {"integrating"},
                      "verified": {"integrating"}, "integrating": {"verified", "needs_integration", "failed", "integrating"}},
        }
        tables = {"task": TASK_TRANSITIONS, "turn": TURN_TRANSITIONS, "group": GROUP_TRANSITIONS}
        for kind, statuses in (("task", TASK_STATUSES), ("turn", TURN_STATUSES), ("group", GROUP_STATUSES)):
            self.assertEqual(set(TRANSITIONS[kind]), set(statuses))
            self.assertEqual({k: set(v) for k, v in tables[kind].items()}, expected[kind], kind)
            for targets in tables[kind].values():
                self.assertIsInstance(targets, frozenset)
                self.assertTrue(targets <= set(statuses))
        self.assertNotIn("done", TASK_TRANSITIONS["queued"])
        self.assertNotIn("verified", GROUP_TRANSITIONS["open"])
        self.assertIn("cancelled", TASK_TRANSITIONS["running"])
        whitelists = {
            "task": "error_code exit_code duration_ms worker_pid worker_token agent_pid agent_token "
                    "active_turn_id prompt_path turn_count timeout_sec verify_status conflict_files "
                    "agent_session_id updated_at retry_count",
            "turn": "exit_code error_code session_id duration_ms finished_at started_at",
            "group": "integration_run_id error_code verify_status conflict_files updated_at "
                     "worktree_path branch base_commit worktree_cleaned",
        }
        self.assertEqual(set(FIELDS), set(whitelists))
        for kind, names in whitelists.items():
            self.assertEqual(set(FIELDS[kind]), set(names.split()), kind)
            self.assertNotIn("status", FIELDS[kind])
            for name in FIELDS[kind]:
                self.assertRegex(name, r"^[A-Za-z_][A-Za-z0-9_]*$")

class TransitionSqlTest(_DbCase):
    def test_transition_valid_dedup_and_empty_fields(self):
        self.add_task("t1", "queued"); self.add_task("t2", "queued")
        spy = _SpyConn(self.conn)
        self.assertEqual(transition(spy, "task", "t1", "running", from_statuses=("queued",), fields={"worker_pid": 7, "updated_at": "u1"}), 1)
        self.assertEqual(spy.calls[-1], ("UPDATE tasks SET status = ?, worker_pid = ?, updated_at = ? WHERE id = ? AND status IN (?)", ("running", 7, "u1", "t1", "queued")))
        self.assertEqual((self.row("tasks", "t1")["status"], self.row("tasks", "t2")["status"]), ("running", "queued"))
        for index, empty in enumerate((None, {})):
            tid = f"te{index}"
            self.add_task(tid, "queued")
            spy2 = _SpyConn(self.conn)
            self.assertEqual(transition(spy2, "task", tid, "failed", from_statuses=("queued", "queued"), fields=empty), 1)
            sql, params = spy2.calls[-1]
            self.assertIn("SET status = ? WHERE", sql)
            self.assertNotIn(",", sql.split("WHERE")[0])
            self.assertEqual(params, ("failed", tid, "queued"))
        self.add_task("tm", "running")
        self.assertEqual(transition(self.conn, "task", "tm", "failed", from_statuses=("queued", "running")), 1)
        self.assertIsNone(self.row("tasks", "tm")["error_code"])
    def test_transition_where_multi_row(self):
        self.add_task("t1", "running"); self.add_task("t2", "running")
        self.add_turn("a", "t1", 1, "queued"); self.add_turn("b", "t1", 2, "running"); self.add_turn("c", "t2", 1, "queued")
        spy = _SpyConn(self.conn)
        self.assertEqual(transition_where(spy, "turn", "failed", from_statuses=("queued", "running"),
                                          fields={"error_code": "worker_lost", "finished_at": NOW},
                                          where_sql="task_id = ?", params=("t1",)), 2)
        self.assertIn("WHERE status IN (?, ?) AND (task_id = ?)", spy.calls[-1][0])
        self.assertEqual(spy.calls[-1][1], ("failed", "worker_lost", NOW, "queued", "running", "t1"))
        self.assertEqual([self.row("task_turns", x)["status"] for x in ("a", "b", "c")], ["failed", "failed", "queued"])
        self.assertEqual(transition_where(self.conn, "turn", "failed", from_statuses=("queued",), where_sql="task_id = ?", params=("nope",)), 0)
    def test_pre_validation_never_executes_sql(self):
        self.add_task("t1", "queued")
        cases = [("bogus", "running", ("queued",)), ("task", "bogus", ("queued",)), ("task", 1, ("queued",)),
                 ("task", "running", "queued"), ("task", "running", b"queued"), ("task", "running", ()),
                 ("task", "running", ("bogus",)), ("task", "running", ("queued", 5)), ("task", "done", ("queued",)),
                 ("turn", "queued", ("done",)), ("group", "verified", ("open",))]
        for kind, to_status, sources in cases:
            spy = _SpyConn(self.conn)
            with self.subTest(case=(kind, to_status, sources)), self.assertRaises(ValueError):
                transition(spy, kind, "t1", to_status, from_statuses=sources)
            self.assertEqual(spy.calls, [])
        for fields in ({"status": "x"}, {"nope": 1}, {"bad-col": 1}, "x"):
            spy = _SpyConn(self.conn)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                transition(spy, "task", "t1", "running", from_statuses=("queued",), fields=fields)
            self.assertEqual(spy.calls, [])
        spy = _SpyConn(self.conn)
        with self.assertRaises(ValueError):
            transition(spy, "task", "t1", "running", from_statuses=("queued",), extra_params=(1,))
        for where_sql in ("", "   ", None):
            spy = _SpyConn(self.conn)
            with self.subTest(where_sql=where_sql), self.assertRaises(ValueError):
                transition_where(spy, "task", "failed", from_statuses=("queued",), where_sql=where_sql)
            self.assertEqual(spy.calls, [])
    def test_extra_where_and_no_transaction_side_effects(self):
        self.add_task("t1", "queued", active_turn_id="turn1")
        spy = _SpyConn(self.conn)
        self.assertFalse(self.conn.in_transaction)
        for expected, params in ((0, ("other",)), (1, ("turn1",))):
            self.assertEqual(transition(spy, "task", "t1", "failed", from_statuses=("queued",),
                                        fields={"error_code": "x"}, extra_where="active_turn_id = ?",
                                        extra_params=params), expected)
        self.assertEqual(len(spy.calls), 2)
        self.assertTrue(all(sql.startswith("UPDATE ") for sql, _ in spy.calls))
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.row("tasks", "t1")["updated_at"], NOW)

class BehaviorRegressionTest(_DbCase):
    def test_try_claim_and_fail_queued_turn(self):
        self.add_task("t1", "queued"); self.add_turn("turn1", "t1", 1, "queued")
        with mock.patch("orch.worker_state.scheduling.pick_claim_candidate", return_value={"task_id": "t1", "turn_id": "turn1"}):
            self.assertTrue(_try_claim(self.conn, CFG, "t1", "turn1"))
        task = self.row("tasks", "t1")
        self.assertEqual((task["status"], task["active_turn_id"]), ("running", "turn1"))
        self.assertTrue(task["worker_token"])
        self.assertEqual(self.row("task_turns", "turn1")["status"], "running")
        self.add_task("t2", "queued"); self.add_turn("turn2", "t2", 1, "queued")
        with mock.patch("orch.worker_state.scheduling.pick_claim_candidate", return_value=None):
            self.assertFalse(_try_claim(self.conn, CFG, "t2", "turn2"))
        self.assertEqual(self.row("tasks", "t2")["status"], "queued")
        self.add_task("t3", "queued", active_turn_id="turn3")
        self.add_turn("turn3", "t3", 1, "queued", run_dir=str(self.tmp / "runs"))
        self.assertEqual(fail_queued_turn(self.conn, "t3", "turn3", "boot_failed"), ("applied", str(self.tmp / "runs")))
        self.assertEqual((self.row("tasks", "t3")["status"], self.row("task_turns", "turn3")["error_code"]), ("failed", "boot_failed"))
        self.assertEqual(fail_queued_turn(self.conn, "t3", "turn3", "again"), ("noop", None))
    @mock.patch("orch.worker_state.util.now_iso", return_value=NOW)
    def test_finish_db_statuses_and_session(self, _now):
        for index, status in enumerate(("done", "failed", "timeout", "cancelled")):
            tid, turn_id = f"t{index}", f"turn{index}"
            self.add_task(tid, "running", active_turn_id=turn_id); self.add_turn(turn_id, tid, 1, "running")
            self.assertTrue(_finish_db(self.conn, tid, turn_id, status, 2, "err", "sess-1", 50))
            turn, task = self.row("task_turns", turn_id), self.row("tasks", tid)
            self.assertEqual((task["status"], turn["status"], task["agent_session_id"], turn["session_id"],
                              turn["exit_code"], turn["duration_ms"], turn["finished_at"]),
                             (status, status, "sess-1", "sess-1", 2, 50, NOW))
        self.add_task("tn", "running", active_turn_id="turnn"); self.add_turn("turnn", "tn", 1, "running")
        self.assertTrue(_finish_db(self.conn, "tn", "turnn", "done", 0, None, None, 1))
        self.assertIsNone(self.row("tasks", "tn")["agent_session_id"])
        self.add_turn("tother", "tn", 2, "cancelled")
        self.assertFalse(_finish_db(self.conn, "tn", "tother", "done", 0, None, None, 1))
        self.assertEqual(self.row("tasks", "tn")["status"], "done")
    def test_fail_worker_error(self):
        self.add_task("t1", "running", active_turn_id="turn1"); self.add_turn("turn1", "t1", 1, "running")
        fail_worker_error(self.conn, self.tmp, "t1", "turn1", RuntimeError("boom"))
        self.assertEqual((self.row("tasks", "t1")["status"], self.row("task_turns", "turn1")["error_code"]), ("failed", "worker_error"))
        self.add_task("t2", "queued", active_turn_id="turn2"); self.add_turn("turn2", "t2", 1, "queued")
        fail_worker_error(self.conn, self.tmp, "t2", "turn2", OrchError("custom", "custom"), "custom_code")
        self.assertEqual((self.row("tasks", "t2")["status"], self.row("tasks", "t2")["error_code"]), ("failed", "custom_code"))
        self.add_task("t3", "running", active_turn_id="other"); self.add_turn("turn3", "t3", 1, "running")
        fail_worker_error(self.conn, self.tmp, "t3", "turn3", RuntimeError("stale"))
        self.assertEqual(self.row("tasks", "t3")["status"], "running")
    @mock.patch("orch.task_ops.now_iso", return_value=NOW)
    def test_reconcile_dead_workers_turn_branches(self, _now):
        self.add_task("dead1", "running", worker_pid=987654, worker_token=None)
        self.add_turn("d1a", "dead1", 1, "queued"); self.add_turn("d1b", "dead1", 2, "running")
        self.add_task("dead2", "queued", worker_pid=987655, active_turn_id="d2a")
        self.add_turn("d2a", "dead2", 1, "queued"); self.add_turn("d2b", "dead2", 2, "running")
        self.add_task("alive", "running", worker_pid=987656, worker_token="tok")
        with mock.patch("orch.task_ops._worker_alive", side_effect=lambda task, turn_id=None: task["id"] == "alive"), mock.patch("orch.task_ops.terminate_job", return_value=True):
            cleaned = reconcile_dead_workers(self.conn)
        self.assertEqual(set(cleaned), {"dead1", "dead2"})
        self.assertEqual(self.row("tasks", "dead1")["error_code"], "worker_lost")
        for tid in ("d1a", "d1b", "d2a"):
            turn = self.row("task_turns", tid)
            self.assertEqual((turn["status"], turn["error_code"], turn["finished_at"]), ("failed", "worker_lost", NOW))
        self.assertEqual((self.row("task_turns", "d2b")["status"], self.row("tasks", "alive")["status"]), ("running", "running"))
    def test_cancel_task(self):
        self.add_task("t1", "running", active_turn_id="turn1"); self.add_turn("turn1", "t1", 1, "running")
        with mock.patch("orch.task_ops.terminate_job", return_value=True):
            result = cancel_task(self.conn, CFG, self.tmp, "t1")
        self.assertEqual((result["cancelled"], result["status"], self.row("tasks", "t1")["error_code"],
                          self.row("task_turns", "turn1")["status"]), (True, "cancelled", "cancelled", "cancelled"))
        self.assertTrue(cancel_task(self.conn, CFG, self.tmp, "t1")["already_terminal"])

class RegistrationBehaviorTest(_DbCase):
    def test_continue_preserves_session_and_conflict_files(self):
        prompt = write_file(self.tmp / "p.txt", "NEXT\n")
        self.add_task("t1", "done", agent_id="mock", agent_session_id="sess-keep", conflict_files='["a.py"]',
                      prompt_path=str(prompt), timeout_sec=120, error_code="old", exit_code=9, duration_ms=11,
                      worker_pid=1, worker_token="w", agent_pid=2, agent_token="a", verify_status="bad", retry_count=3)
        self.add_turn("turn1", "t1", 1, "done")
        run_dir = self.tmp / "home" / "runs" / "t1" / "turn_2"
        with mock.patch("orch.tasks.load_agent", return_value=AGENT), mock.patch("orch.tasks.create_adapter"), \
                mock.patch("orch.tasks._prepare_turn_files", return_value=(run_dir, run_dir / "prompt.md")), _registration_patches("tasks"):
            resp = continue_task(self.conn, CFG, self.home, SimpleNamespace(task_id="t1", prompt_file=str(prompt), timeout=None))
        task = self.row("tasks", "t1")
        self.assertEqual((task["status"], resp["status"]), ("queued", "queued"))
        self.assertEqual((task["agent_session_id"], task["conflict_files"], task["retry_count"]), ("sess-keep", '["a.py"]', 3))
        self.assertEqual((task["turn_count"], task["prompt_path"], task["timeout_sec"]), (2, str(prompt.resolve()), 120))
        self.assertEqual((task["worker_pid"], task["worker_token"]), (4242, "start-tok"))
        for key in ("error_code", "exit_code", "duration_ms", "agent_pid", "agent_token", "verify_status"):
            self.assertIsNone(task[key])
        self.assertEqual(self.row("task_turns", resp["turn_id"])["status"], "queued")
    def test_retry_clears_session_and_increments_retry_count(self):
        prompt = write_file(self.tmp / "p2.txt", "RETRY\n")
        self.add_task("t1", "failed", agent_id="mock", agent_session_id="sess-old", conflict_files='["a.py"]',
                      prompt_path=str(prompt), timeout_sec=90, error_code="old", retry_count=2)
        self.add_turn("turn1", "t1", 1, "failed")
        run_dir = self.tmp / "home" / "runs" / "t1" / "turn_2"
        with mock.patch("orch.retry_ops.load_agent", return_value=AGENT), \
                mock.patch("orch.retry_ops.prepare_turn_files", return_value=(run_dir, run_dir / "prompt.md")), \
                mock.patch("orch.retry_ops.terminate_worker"), mock.patch("orch.retry_ops.cleanup_run_dir"), _registration_patches("retry_ops"):
            resp = retry_task(self.conn, CFG, self.home, SimpleNamespace(task_id="t1", prompt_file=str(prompt), timeout=None))
        task = self.row("tasks", "t1")
        self.assertEqual((task["status"], resp["status"]), ("queued", "queued"))
        self.assertEqual((task["retry_count"], task["conflict_files"], task["agent_session_id"]), (3, "[]", None))
        self.assertEqual((task["worker_pid"], task["worker_token"]), (4242, "start-tok"))
        self.assertEqual(self.row("task_turns", resp["turn_id"])["status"], "queued")
    def test_unknown_status_boundary(self):
        self.add_task("g1", "legacy_x", kind="group")
        with self.assertRaises(OrchError) as ctx:
            _set_integrating(self.conn, "g1", "run1")
        self.assertEqual((ctx.exception.code, self.row("tasks", "g1")["status"]), ("integration_fenced", "legacy_x"))
        prompt = write_file(self.tmp / "p3.txt", "CONT\n")
        self.add_task("t1", "legacy_x", agent_id="mock", agent_session_id="sess", prompt_path=str(prompt))
        with mock.patch("orch.tasks.load_agent", return_value=AGENT), mock.patch("orch.tasks.create_adapter"), _registration_patches("tasks"):
            with self.assertRaises(OrchError) as ctx2:
                continue_task(self.conn, CFG, self.home, SimpleNamespace(task_id="t1", prompt_file=str(prompt), timeout=None))
        self.assertEqual((ctx2.exception.code, self.row("tasks", "t1")["status"]), ("worker_spawn_failed", "legacy_x"))

class FencedGroupTest(_DbCase):
    def test_set_integrating_states_and_missing(self):
        for index, status in enumerate(GROUP_STATUSES):
            gid = f"g{index}"
            self.add_task(gid, status, kind="group")
            _set_integrating(self.conn, gid, f"run{index}")
            row = self.row("tasks", gid)
            self.assertEqual((row["status"], row["integration_run_id"], row["error_code"], row["verify_status"], row["conflict_files"]),
                             ("integrating", f"run{index}", None, None, "[]"))
        with self.assertRaises(OrchError) as ctx:
            _set_integrating(self.conn, "missing", "runx")
        self.assertEqual((ctx.exception.code, "group disappeared" in ctx.exception.message), ("integration_fenced", True))
    def test_update_group_fenced_u1_and_runtime_sql(self):
        self.add_task("g1", "integrating", kind="group", integration_run_id="run1")
        for target in ("verified", "needs_integration", "failed"):
            spy = _SpyConn(self.conn)
            self.assertEqual(update_group_fenced(spy, "g1", "run1", {"status": target, "error_code": "e"}), 1)
            self.assertIn("SET status = ?", spy.calls[-1][0])
            self.assertEqual((spy.calls[-1][1][0], self.row("tasks", "g1")["status"]), (target, target))
            self.conn.execute("UPDATE tasks SET status = 'integrating' WHERE id = 'g1'")
        for target in ("integrating", "open", "bogus", None, ["verified"], {"a": 1}):
            spy = _SpyConn(self.conn)
            with self.assertRaises(OrchError) as ctx:
                update_group_fenced(spy, "g1", "run1", {"status": target})
            self.assertEqual((ctx.exception.code, spy.calls, self.row("tasks", "g1")["status"]), ("integration_fenced", [], "integrating"))
        for status, run_id in (("verified", "run1"), ("integrating", "wrong-run")):
            self.conn.execute("UPDATE tasks SET status = ? WHERE id = 'g1'", (status,))
            with self.assertRaises(OrchError):
                update_group_fenced(_SpyConn(self.conn), "g1", run_id, {"status": "failed"})
        self.conn.execute("UPDATE tasks SET status = 'integrating' WHERE id = 'g1'")
        spy = _SpyConn(self.conn)
        self.assertEqual(update_group_fenced(spy, "g1", "run1", {"branch": "b1"}), 1)
        self.assertNotIn("status =", spy.calls[-1][0].split("WHERE")[0])
        self.assertEqual(self.row("tasks", "g1")["branch"], "b1")
        with self.assertRaises(ValueError):
            update_group_fenced(spy, "g1", "run1", {"unknown": 1})

def _raw_status_update_hits(source_text):
    literals = []
    for node in ast.walk(ast.parse(source_text)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literals.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            parts = ["?" if isinstance(p, ast.FormattedValue) else
                     (p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "") for p in node.values]
            literals.append((node.lineno, "".join(parts)))
    hits = []
    for lineno, text in literals:
        for statement in text.split(";"):
            prefix = re.split(r"\bWHERE\b", statement, maxsplit=1, flags=re.I)[0]
            update = re.search(r"\bUPDATE\s+(?:tasks|task_turns)\b", prefix, re.I)
            if update:
                set_match = re.search(r"\bSET\b", prefix[update.end():], re.I)
                if set_match and re.search(r"\bstatus\s*=(?!=)", prefix[update.end() + set_match.end():], re.I):
                    hits.append((lineno, statement.strip()[:120]))
    return hits

class StaticGuardTest(unittest.TestCase):
    def test_guard_positives_and_negatives(self):
        positives = ['"UPDATE tasks SET error_code=?, status=?"',
                     '"UPDATE task_turns SET status = \'failed\', error_code = ? WHERE id = ?"',
                     '"UPDATE task_turns SET error_code = ?,\\n status = ? WHERE task_id = ?"',
                     'f"UPDATE tasks SET {assignments}, status=? WHERE id=?"']
        negatives = ['"UPDATE tasks SET agent_pid=?, updated_at=? WHERE id=? AND status = \'running\'"',
                     'if status == "done": pass',
                     'f"UPDATE tasks SET {assignments} WHERE id = ? AND integration_run_id = ?"',
                     '"SELECT status FROM tasks WHERE id = ?"', '"UPDATE other_table SET status = 1"']
        for snippet in positives:
            with self.subTest(positive=snippet):
                self.assertEqual(len(_raw_status_update_hits(snippet)), 1)
        for snippet in negatives:
            with self.subTest(negative=snippet):
                self.assertEqual(_raw_status_update_hits(snippet), [])
    def test_real_files_zero_hits(self):
        files = sorted(p for p in (ROOT / "orch").rglob("*.py") if p.name != "state_machine.py")
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=path.name):
                self.assertEqual(_raw_status_update_hits(path.read_text(encoding="utf-8")), [])

if __name__ == "__main__":
    unittest.main()
