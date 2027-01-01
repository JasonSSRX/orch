import hashlib
import json
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from helpers import (
    PYTHON, create_project, execute_sql, orch_json, query_rows, submit, temp_dir,
    wait_task, write_config, write_file,
)
from orch import advisor, db, retry_ops, tasks
from orch.config import load_config
from orch.errors import OrchError
from orch.retry_ops import retry_task
from orch.util import run_git
STUB_SOURCE = (
    "import json, sys\nsys.stdin.read()\nprint(json.dumps({'schema_version': 1,"
    " 'agent_ranking': ['mock'], 'timeout_hint_sec': 900, 'risk_flags': [], 'labels': []}))\n"
)
NOW = "2027-01-01T00:00:00Z"

def _tx_open(trace):
    active = False
    for stmt in trace:
        text = stmt.strip().upper()
        if text.startswith("BEGIN"):
            active = True
        elif text in ("COMMIT", "ROLLBACK"):
            active = False
    return active

def _insert_turn(home, tid, turn_no, tag):
    execute_sql(
        home, "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, created_at)"
        " VALUES (?, ?, ?, ?, 'done', ?)",
        (f"turn_ext_{tag}", tid, turn_no, str(home / "runs" / tid / f"turn_ext_{tag}"), NOW),
    )
def _submit_args(project_id, prompt, title="tx task"):
    return SimpleNamespace(
        project=project_id, title=title, agent="mock", prompt_file=str(prompt),
        task_type=None, permission=None, parent_task=None, priority=None,
        base_ref=None, timeout=None, scope=None,)

class RegistrationTransactionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(temp_dir()))
    def _setup(self, name, kind="git"):
        sub = self.root / name
        sub.mkdir(parents=True, exist_ok=True)
        home = sub / "home"
        return sub, home, create_project(home, sub, name, kind)
    def _setup_provider(self, home, active=False):
        advisors = home / "advisors"
        advisors.mkdir(parents=True, exist_ok=True)
        stub = advisors / "stub.py"
        stub.write_text(STUB_SOURCE, encoding="utf-8")
        (advisors / "ml.toml").write_text(
            'id = "ml"\nkind = "subprocess"\n'
            f"command = [{json.dumps(str(PYTHON))}, {json.dumps(str(stub))}]\n"
            "timeout_ms = 3000\nmax_response_bytes = 4096\n", encoding="utf-8",
        )
        if active:
            write_config(home, '[advisor]\nprovider = "ml"\nmode = "active"\n'
                         'active_fields = ["timeout_hint_sec"]\n')
        else:
            write_config(home, '[advisor]\nprovider = "ml"\nmode = "shadow"\n')
    def _cli_task(self, sub, home, project, name, content, status):
        prompt = write_file(sub / f"{name}.md", content)
        resp, _ = submit(home, project["id"], name, prompt)
        tid = resp["task_id"]
        final = wait_task(home, tid)
        self.assertEqual(final["status"], status, final)
        return tid, prompt
    def _snapshot(self, home, task_id=None):
        if task_id:
            rows = [
                query_rows(home, "SELECT * FROM tasks WHERE id = ?", (task_id,)),
                *[query_rows(home, f"SELECT * FROM {table} WHERE task_id = ? ORDER BY id", (task_id,))
                  for table in ("task_turns", "advisor_decisions")],
            ]
        else:
            rows = [
                query_rows(home, f"SELECT * FROM {table} ORDER BY id")
                for table in ("tasks", "task_turns", "advisor_decisions")
            ]
        tree = {}
        for folder in ("runs", "worktrees"):
            base = home / folder
            if base.exists():
                for path in sorted(base.rglob("*")):
                    tree[str(path.relative_to(home))] = path.read_bytes() if path.is_file() else None
        return rows, tree

    @contextmanager
    def _fake_spawn(self, module):
        with mock.patch(f"orch.{module}.spawn_worker", return_value=4242),  mock.patch(f"orch.{module}.process_start_token", return_value="tok"):
            yield
    def _eval_wrapper(self, original, trace, after=None):
        calls = []
        def wrap(conn, cfg, home, task, turn, project, prompt_text, explicit_timeout):
            record = {"in_transaction": conn.in_transaction, "tx_open": _tx_open(trace),
                      "turn_no": turn["turn_no"],
                      "prompt_sha": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()}
            calls.append(record)
            decision = original(conn, cfg, home, task, turn, project, prompt_text, explicit_timeout)
            record["decision"] = decision
            if after is not None:
                after(len(calls), decision)
            return decision
        return wrap, calls
    def _assert_outside_txn(self, calls, provider):
        self.assertTrue(calls)
        for call in calls:
            self.assertFalse(call["in_transaction"])
            self.assertFalse(call["tx_open"])
            self.assertEqual(call["decision"]["effective_provider_id"], provider)
    def _assert_zero_submit_leftovers(self, home, project):
        counts = query_rows(
            home,
            "SELECT (SELECT COUNT(*) FROM tasks) AS tasks,"
            " (SELECT COUNT(*) FROM task_turns) AS turns,"
            " (SELECT COUNT(*) FROM advisor_decisions) AS decisions",
        )[0]
        self.assertEqual(counts, {"tasks": 0, "turns": 0, "decisions": 0})
        self.assertEqual(list((home / "runs").iterdir()), [])
        self.assertFalse((home / "worktrees" / project["id"]).exists())
        self.assertEqual(
            run_git(["branch", "--list", "task/*"], cwd=project["path"]).stdout.strip(), "",
        )
    def test_advisor_evaluate_runs_outside_write_transaction(self):
        for advisor_mode in ("rule", "provider"):
            for operation in ("submit", "continue", "retry"):
                with self.subTest(advisor=advisor_mode, operation=operation):
                    sub, home, project = self._setup(f"{advisor_mode}_{operation}")
                    if operation == "continue":
                        tid, _ = self._cli_task(sub, home, project, "base", "MOCK_FINAL B\n", "done")
                    elif operation == "retry":
                        tid, _ = self._cli_task(
                            sub, home, project, "base", "MOCK_EXIT 1\nMOCK_FINAL B\n", "failed",
                        )
                    if advisor_mode == "provider":
                        self._setup_provider(home, active=False)
                    provider = "ml" if advisor_mode == "provider" else "rule"
                    cfg = load_config(home)
                    p2 = write_file(sub / "p2.md", "MOCK_FINAL OP\n")
                    with closing(db.connect(home)) as conn:
                        trace = []
                        conn.set_trace_callback(trace.append)
                        if operation == "submit":
                            wrap, calls = self._eval_wrapper(tasks._advisor_evaluate, trace)
                            with mock.patch("orch.tasks._advisor_evaluate", side_effect=wrap),  self._fake_spawn("tasks"):
                                payload = tasks.submit_task(
                                    conn, cfg, home, _submit_args(project["id"], p2),
                                )
                            self.assertEqual(payload["status"], "queued")
                        elif operation == "continue":
                            wrap, calls = self._eval_wrapper(tasks._advisor_evaluate, trace)
                            args = SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None)
                            with mock.patch("orch.tasks._advisor_evaluate", side_effect=wrap),  self._fake_spawn("tasks"):
                                payload = tasks.continue_task(conn, cfg, home, args)
                            self.assertEqual(payload["turn_no"], 2)
                        else:
                            wrap, calls = self._eval_wrapper(retry_ops._advisor_evaluate, trace)
                            args = SimpleNamespace(task_id=tid, prompt_file=None, timeout=None)
                            with mock.patch("orch.retry_ops._advisor_evaluate", side_effect=wrap),  self._fake_spawn("retry_ops"):
                                payload = retry_task(conn, cfg, home, args)
                            self.assertEqual(payload["turn_no"], 2)
                        self._assert_outside_txn(calls, provider)
                        self.assertFalse(conn.in_transaction)
    def test_retry_advisor_and_spawn_failure_rolls_back_completely(self):
        sub, home, project = self._setup("retryrollback")
        tid, _ = self._cli_task(
            sub, home, project, "fail", "MOCK_EXIT 1\nMOCK_FINAL FAIL\n", "failed",
        )
        cfg = load_config(home)
        before = self._snapshot(home, tid)
        with closing(db.connect(home)) as conn:
            args = SimpleNamespace(task_id=tid, prompt_file=None, timeout=None)
            with mock.patch("orch.retry_ops._advisor_evaluate", side_effect=RuntimeError("advisor boom")):
                with self.assertRaises(OrchError) as raised:
                    retry_task(conn, cfg, home, args)
            self.assertEqual(raised.exception.code, "advisor_failed")
            self.assertFalse(conn.in_transaction)
        self.assertEqual(self._snapshot(home, tid), before)
        self._setup_provider(home, active=True)
        cfg = load_config(home)
        before = self._snapshot(home, tid)
        base_decisions = len(before[0][2])
        self.assertEqual(before[0][0][0]["timeout_sec"], 1800)
        seen = {}
        with closing(db.connect(home)) as conn:
            def fake_spawn(home_, task_id, turn_id, prompt_text):
                row = conn.execute(
                    "SELECT timeout_sec, retry_count FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                count = conn.execute(
                    "SELECT COUNT(*) AS c FROM advisor_decisions WHERE task_id = ?", (task_id,),
                ).fetchone()["c"]
                latest = conn.execute(
                    "SELECT MAX(turn_no) AS m FROM task_turns WHERE task_id = ?", (task_id,),
                ).fetchone()["m"]
                seen.update(timeout_sec=row["timeout_sec"], retry_count=row["retry_count"],
                            decisions=count, turn_no=latest)
                raise OSError("spawn boom")
            with mock.patch("orch.retry_ops.spawn_worker", side_effect=fake_spawn):
                with self.assertRaises(OrchError) as raised:
                    retry_task(
                        conn, cfg, home, SimpleNamespace(task_id=tid, prompt_file=None, timeout=None),
                    )
            self.assertEqual(raised.exception.code, "worker_spawn_failed")
            self.assertFalse(conn.in_transaction)
        self.assertEqual(seen, {"timeout_sec": 900, "retry_count": 1, "decisions": base_decisions + 1, "turn_no": 2})
        self.assertEqual(self._snapshot(home, tid), before)
    def test_single_reevaluation_on_turn_no_and_explicit_prompt_drift(self):
        sub, home, project = self._setup("driftcont")
        tid, _ = self._cli_task(sub, home, project, "done", "MOCK_FINAL ONE\n", "done")
        cfg = load_config(home)
        p2 = write_file(sub / "p2.md", "MOCK_FINAL TWO\n")
        with closing(db.connect(home)) as conn:
            trace = []
            conn.set_trace_callback(trace.append)
            def inject_turn(index, decision):
                if index == 1:
                    _insert_turn(home, tid, 2, "2")
            wrap, calls = self._eval_wrapper(tasks._advisor_evaluate, trace, inject_turn)
            args = SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None)
            with mock.patch("orch.tasks._advisor_evaluate", side_effect=wrap),  self._fake_spawn("tasks"):
                payload = tasks.continue_task(conn, cfg, home, args)
            self.assertEqual(payload["turn_no"], 3)
        self.assertEqual(len(calls), 2)
        self._assert_outside_txn(calls, "rule")
        turns = query_rows(
            home, "SELECT turn_no, id FROM task_turns WHERE task_id = ? ORDER BY turn_no", (tid,),
        )
        self.assertEqual([row["turn_no"] for row in turns], [1, 2, 3])
        self.assertEqual(turns[-1]["id"], payload["turn_id"])
        attempts = query_rows(
            home, "SELECT attempt FROM advisor_decisions WHERE task_id = ? ORDER BY attempt", (tid,),
        )
        self.assertEqual([row["attempt"] for row in attempts], [1, 3])
        sub2, home2, project2 = self._setup("driftprompt")
        tid2, _ = self._cli_task(
            sub2, home2, project2, "fail", "MOCK_EXIT 1\nMOCK_FINAL FAIL\n", "failed",
        )
        cfg2 = load_config(home2)
        explicit = write_file(sub2 / "explicit.md", "MOCK_FINAL ALPHA\n")
        replacement = "MOCK_FINAL BETA\n"
        with closing(db.connect(home2)) as conn:
            trace2 = []
            conn.set_trace_callback(trace2.append)
            def rewrite_once(index, decision):
                if index == 1:
                    write_file(explicit, replacement)
            wrap2, calls2 = self._eval_wrapper(retry_ops._advisor_evaluate, trace2, rewrite_once)
            args2 = SimpleNamespace(task_id=tid2, prompt_file=str(explicit), timeout=None)
            with mock.patch("orch.retry_ops._advisor_evaluate", side_effect=wrap2),  self._fake_spawn("retry_ops"):
                payload2 = retry_task(conn, cfg2, home2, args2)
            self.assertEqual(payload2["prompt_source"], "explicit")
            self.assertEqual(
                payload2["prompt_sha256"],
                hashlib.sha256(replacement.encode("utf-8")).hexdigest(),
            )
        self.assertEqual(len(calls2), 2)
        self._assert_outside_txn(calls2, "rule")
        meta = Path(query_rows(
            home2, "SELECT prompt_path FROM task_turns WHERE task_id = ? AND turn_no = 2", (tid2,),
        )[0]["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn(f"prompt_sha256: {payload2['prompt_sha256']}", meta.splitlines())
    def test_double_drift_returns_worker_spawn_failed_without_residue(self):
        sub, home, project = self._setup("doubleturn")
        tid, _ = self._cli_task(sub, home, project, "done", "MOCK_FINAL ONE\n", "done")
        cfg = load_config(home)
        p2 = write_file(sub / "p2.md", "MOCK_FINAL TWO\n")
        before = self._snapshot(home, tid)
        with closing(db.connect(home)) as conn:
            trace = []
            conn.set_trace_callback(trace.append)
            def inject_twice(index, decision):
                if index in (1, 2):
                    _insert_turn(home, tid, index + 1, str(index + 1))
            wrap, calls = self._eval_wrapper(tasks._advisor_evaluate, trace, inject_twice)
            args = SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None)
            with mock.patch("orch.tasks._advisor_evaluate", side_effect=wrap),  self._fake_spawn("tasks"):
                with self.assertRaises(OrchError) as raised:
                    tasks.continue_task(conn, cfg, home, args)
            self.assertEqual(raised.exception.code, "worker_spawn_failed")
            self.assertFalse(conn.in_transaction)
        self.assertEqual(len(calls), 2)
        self._assert_outside_txn(calls, "rule")
        after = self._snapshot(home, tid)
        self.assertEqual(after[0][0], before[0][0])
        self.assertEqual(after[0][2], before[0][2])
        self.assertEqual(after[1], before[1])
        turns = query_rows(
            home, "SELECT turn_no FROM task_turns WHERE task_id = ? ORDER BY turn_no", (tid,),
        )
        self.assertEqual([row["turn_no"] for row in turns], [1, 2, 3])
        self.assertFalse((home / "runs" / tid / "turn_4").exists())
        sub2, home2, project2 = self._setup("doubleprompt")
        tid2, _ = self._cli_task(
            sub2, home2, project2, "fail", "MOCK_EXIT 1\nMOCK_FINAL FAIL\n", "failed",
        )
        cfg2 = load_config(home2)
        explicit = write_file(sub2 / "explicit.md", "MOCK_FINAL ALPHA\n")
        before2 = self._snapshot(home2, tid2)
        with closing(db.connect(home2)) as conn:
            trace2 = []
            conn.set_trace_callback(trace2.append)
            def rewrite_twice(index, decision):
                if index == 1:
                    write_file(explicit, "MOCK_FINAL BETA\n")
                elif index == 2:
                    write_file(explicit, "MOCK_FINAL GAMMA\n")
            wrap2, calls2 = self._eval_wrapper(retry_ops._advisor_evaluate, trace2, rewrite_twice)
            args2 = SimpleNamespace(task_id=tid2, prompt_file=str(explicit), timeout=None)
            with mock.patch("orch.retry_ops._advisor_evaluate", side_effect=wrap2),  mock.patch("orch.retry_ops.prepare_turn_files") as prepare:
                with self.assertRaises(OrchError) as raised2:
                    retry_task(conn, cfg2, home2, args2)
            self.assertEqual(raised2.exception.code, "worker_spawn_failed")
            prepare.assert_not_called()
            self.assertFalse(conn.in_transaction)
        self.assertEqual(len(calls2), 2)
        self._assert_outside_txn(calls2, "rule")
        self.assertEqual(self._snapshot(home2, tid2), before2)
    def test_recent_task_count_drift_does_not_fail(self):
        sub, home, project = self._setup("recentcount")
        prompt = write_file(sub / "p.md", "MOCK_FINAL RC\n")
        cfg = load_config(home)
        with closing(db.connect(home)) as conn:
            trace = []
            conn.set_trace_callback(trace.append)
            def add_group(index, decision):
                if index == 1:
                    execute_sql(
                        home,
                        "INSERT INTO tasks (id, project_id, kind, title, task_type, change_scope,"
                        " status, base_ref, conflict_files, created_at, updated_at)"
                        " VALUES (?, ?, 'group', 'other', 'integration', '[]', 'open', NULL,"
                        " '[]', ?, ?)",
                        ("task_other_group", project["id"], NOW, NOW),
                    )
            wrap, calls = self._eval_wrapper(tasks._advisor_evaluate, trace, add_group)
            with mock.patch("orch.tasks._advisor_evaluate", side_effect=wrap),  self._fake_spawn("tasks"):
                payload = tasks.submit_task(
                    conn, cfg, home, _submit_args(project["id"], prompt, title="recent"),
                )
            self.assertEqual(payload["status"], "queued")
        self.assertEqual(len(calls), 1)
        self._assert_outside_txn(calls, "rule")
        ids = sorted(row["id"] for row in query_rows(home, "SELECT id FROM tasks"))
        self.assertEqual(ids, sorted(["task_other_group", payload["task_id"]]))
    def test_stored_prompt_change_mid_flow_reports_prompt_changed(self):
        sub, home, project = self._setup("storedprompt")
        tid, prompt = self._cli_task(
            sub, home, project, "fail", "MOCK_EXIT 1\nMOCK_FINAL FAIL\n", "failed",
        )
        cfg = load_config(home)
        before = self._snapshot(home, tid)
        with closing(db.connect(home)) as conn:
            trace = []
            conn.set_trace_callback(trace.append)
            def change_stored(index, decision):
                if index == 1:
                    write_file(prompt, "CHANGED_STORED_PROMPT\n")
            wrap, calls = self._eval_wrapper(retry_ops._advisor_evaluate, trace, change_stored)
            args = SimpleNamespace(task_id=tid, prompt_file=None, timeout=None)
            with mock.patch("orch.retry_ops._advisor_evaluate", side_effect=wrap),  mock.patch("orch.retry_ops.prepare_turn_files") as prepare:
                with self.assertRaises(OrchError) as raised:
                    retry_task(conn, cfg, home, args)
            self.assertEqual(raised.exception.code, "prompt_changed")
            prepare.assert_not_called()
            self.assertFalse(conn.in_transaction)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sum(1 for stmt in trace if stmt.strip().upper() == "BEGIN IMMEDIATE"), 2)
        self.assertEqual(trace[-1].strip().upper(), "ROLLBACK")
        self.assertEqual(self._snapshot(home, tid), before)
    def test_persist_failure_removes_advisor_artifacts(self):
        for variant in ("persist_after_write", "file_write_error"):
            with self.subTest(variant=variant):
                sub, home, project = self._setup(f"persist_{variant}")
                prompt = write_file(sub / "p.md", "MOCK_FINAL PERSIST_FAIL\n")
                cfg = load_config(home)
                with closing(db.connect(home)) as conn:
                    if variant == "persist_after_write":
                        original_persist = advisor.persist_decision
                        def persist_then_raise(*args, **kwargs):
                            original_persist(*args, **kwargs)
                            raise RuntimeError("persist boom")
                        target = mock.patch(
                            "orch.advisor.persist_decision", side_effect=persist_then_raise,
                        )
                    else:
                        target = mock.patch("orch.advisor.write_text", side_effect=OSError("disk full"))
                    with target, self._fake_spawn("tasks"):
                        with self.assertRaises(OrchError) as raised:
                            tasks.submit_task(
                                conn, cfg, home, _submit_args(project["id"], prompt, title="persist"),
                            )
                    self.assertEqual(raised.exception.code, "worker_spawn_failed")
                    self.assertFalse(conn.in_transaction)
                self._assert_zero_submit_leftovers(home, project)
    def test_mode_off_behavior_unchanged(self):
        sub, home, project = self._setup("modeoff")
        write_config(home, '[advisor]\nmode = "off"\n')
        cfg = load_config(home)
        prompt = write_file(sub / "p.md", "MOCK_FINAL OFF\n")
        with closing(db.connect(home)) as conn, self._fake_spawn("tasks"):
            payload = tasks.submit_task(
                conn, cfg, home, _submit_args(project["id"], prompt, title="off submit"),
            )
        self.assertIsNone(payload["advisor_decision_id"])
        self.assertEqual(payload["status"], "queued")
        self.assertEqual(query_rows(home, "SELECT COUNT(*) AS c FROM advisor_decisions")[0]["c"], 0)
        self.assertFalse((home / "runs" / payload["task_id"] / "turn_1" / "advisor").exists())
        tid, _ = self._cli_task(sub, home, project, "done", "MOCK_FINAL ONE\n", "done")
        p2 = write_file(sub / "p2.md", "MOCK_FINAL TWO\n")
        with closing(db.connect(home)) as conn, self._fake_spawn("tasks"):
            cont = tasks.continue_task(
                conn, cfg, home, SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None),
            )
        self.assertEqual(cont["turn_no"], 2)
        self.assertIsNone(cont["advisor_decision_id"])
        self.assertEqual(query_rows(home, "SELECT COUNT(*) AS c FROM advisor_decisions WHERE task_id = ?", (tid,))[0]["c"], 0)
        self.assertFalse((home / "runs" / tid / "turn_2" / "advisor").exists())
        tid2, _ = self._cli_task(
            sub, home, project, "fail", "MOCK_EXIT 1\nMOCK_FINAL FAIL\n", "failed",
        )
        with closing(db.connect(home)) as conn, self._fake_spawn("retry_ops"):
            retried = retry_task(
                conn, cfg, home, SimpleNamespace(task_id=tid2, prompt_file=None, timeout=None),
            )
        self.assertEqual(retried["turn_no"], 2)
        self.assertIsNone(retried["advisor_decision_id"])
        self.assertEqual(query_rows(home, "SELECT COUNT(*) AS c FROM advisor_decisions WHERE task_id = ?", (tid2,))[0]["c"], 0)
        self.assertFalse((home / "runs" / tid2 / "turn_2" / "advisor").exists())
    def test_submit_and_continue_final_reread_failures_leave_no_residue(self):
        sub, home, project = self._setup("submitchange")
        prompt = write_file(sub / "p.md", "MOCK_FINAL CHANGED\n")
        cfg = load_config(home)
        with closing(db.connect(home)) as conn:
            trace = []
            conn.set_trace_callback(trace.append)
            def change_project(index, decision):
                if index == 1:
                    execute_sql(home, "UPDATE projects SET kind = 'folder' WHERE id = ?",
                                (project["id"],))
            wrap, calls = self._eval_wrapper(tasks._advisor_evaluate, trace, change_project)
            with mock.patch("orch.tasks._advisor_evaluate", side_effect=wrap),  self._fake_spawn("tasks"):
                with self.assertRaises(OrchError) as raised:
                    tasks.submit_task(
                        conn, cfg, home, _submit_args(project["id"], prompt, title="changed"),
                    )
            self.assertEqual(raised.exception.code, "worker_spawn_failed")
            self.assertFalse(conn.in_transaction)
        self.assertEqual(len(calls), 1)
        self._assert_zero_submit_leftovers(home, project)
        sub2, home2, project2 = self._setup("continueclosed")
        group, _ = orch_json(home2, ["task", "group", "--project", project2["id"], "--title", "grp"])
        gid = group["group_id"]
        p1 = write_file(sub2 / "p1.md", "MOCK_FINAL CHILD\n")
        child, _ = submit(home2, project2["id"], "child", p1, extra=["--parent-task", gid])
        tid = child["task_id"]
        self.assertEqual(wait_task(home2, tid)["status"], "done")
        cfg2 = load_config(home2)
        p2 = write_file(sub2 / "p2.md", "MOCK_FINAL NEXT\n")
        before = self._snapshot(home2, tid)
        with closing(db.connect(home2)) as conn:
            trace2 = []
            conn.set_trace_callback(trace2.append)
            def close_group(index, decision):
                if index == 1:
                    execute_sql(home2, "UPDATE tasks SET status = 'verified' WHERE id = ?", (gid,))
            wrap2, calls2 = self._eval_wrapper(tasks._advisor_evaluate, trace2, close_group)
            args = SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None)
            with mock.patch("orch.tasks._advisor_evaluate", side_effect=wrap2),  self._fake_spawn("tasks"):
                with self.assertRaises(OrchError) as raised2:
                    tasks.continue_task(conn, cfg2, home2, args)
            self.assertEqual(raised2.exception.code, "group_closed")
            self.assertFalse(conn.in_transaction)
        self.assertEqual(len(calls2), 1)
        self.assertEqual(self._snapshot(home2, tid), before)
if __name__ == "__main__":
    unittest.main()
