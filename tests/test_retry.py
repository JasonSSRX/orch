import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import (
    create_project, execute_sql, orch_json, query_rows, submit, temp_dir, wait_task,
    write_file,
)
from orch import advisor, db
from orch.config import load_config
from orch.errors import OrchError
from orch.retry_ops import retry_task


def _wait_running(home, task_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, _ = orch_json(home, ["task", "status", task_id])
        if status["status"] == "running":
            return status
        time.sleep(0.1)
    raise AssertionError(f"task {task_id} did not reach running")


class RetryTest(unittest.TestCase):
    def _write_mockx_agent(self, home):
        write_file(
            Path(home) / "agents" / "mockx.toml",
            'id = "mockx"\nkind = "mock"\nenabled = true\nbuiltin = true\n'
            'capabilities = ["exec_json", "resume", "read_only", "workspace_write"]\n'
            "env_allowlist = []\n",
        )

    def _failed_mockx_task(self, tmp_path, name="pretryprecheck"):
        home = tmp_path / "home"
        project = create_project(home, tmp_path, name, "git")
        self._write_mockx_agent(home)
        p1 = write_file(
            tmp_path / "p1.md",
            "MOCK_WRITE x.txt x\nMOCK_EXIT 1\nMOCK_FINAL PRECHECK_FAIL\n",
        )
        resp, _ = submit(home, project["id"], "precheck task", p1, agent="mockx")
        tid = resp["task_id"]
        failed = wait_task(home, tid)
        self.assertEqual(failed["status"], "failed")
        return home, project, tid

    def _snapshot_task_state(self, home, tid):
        row = query_rows(home, "SELECT * FROM tasks WHERE id = ?", (tid,))[0]
        turns = query_rows(
            home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?", (tid,),
        )[0]["c"]
        runs_dir = Path(home) / "runs" / tid
        run_dirs = sorted(p.name for p in runs_dir.iterdir()) if runs_dir.is_dir() else []
        worktrees_dir = Path(home) / "worktrees"
        worktrees = sorted(p.name for p in worktrees_dir.iterdir()) if worktrees_dir.is_dir() else []
        return row, turns, run_dirs, worktrees

    def _assert_retry_precheck_failure(self, home, tid, before, prompt_file, code):
        data, proc = orch_json(
            home, ["task", "retry", tid, "--prompt-file", str(prompt_file)],
            expect_ok=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"]["code"], code)
        before_row, before_turns, before_runs, before_worktrees = before
        after_row, after_turns, after_runs, after_worktrees = self._snapshot_task_state(
            home, tid,
        )
        self.assertEqual(after_row["status"], "failed")
        self.assertEqual(after_row["status"], before_row["status"])
        self.assertEqual(after_row["error_code"], before_row["error_code"])
        self.assertEqual(after_row["turn_count"], before_row["turn_count"])
        self.assertEqual(after_row["retry_count"], before_row["retry_count"])
        self.assertEqual(after_row["active_turn_id"], before_row["active_turn_id"])
        self.assertEqual(after_row["updated_at"], before_row["updated_at"])
        self.assertEqual(after_row["worktree_path"], before_row["worktree_path"])
        self.assertEqual(after_turns, before_turns)
        self.assertEqual(after_runs, before_runs)
        self.assertEqual(after_worktrees, before_worktrees)

    def test_retry_precheck_missing_agent_config(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home, _project, tid = self._failed_mockx_task(tmp_path)
            before = self._snapshot_task_state(home, tid)
            self.assertEqual(before[1], 1)
            self.assertEqual(before[2], ["turn_1"])
            (home / "agents" / "mockx.toml").unlink()
            p2 = write_file(tmp_path / "p2.md", "MOCK_FINAL RETRY\n")
            self._assert_retry_precheck_failure(home, tid, before, p2, "not_found")

    def test_retry_precheck_corrupt_agent_config(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home, _project, tid = self._failed_mockx_task(tmp_path, "pretrycorrupt")
            before = self._snapshot_task_state(home, tid)
            self.assertEqual(before[1], 1)
            self.assertEqual(before[2], ["turn_1"])
            write_file(home / "agents" / "mockx.toml", 'id = "mockx"\nkind = [\n')
            p2 = write_file(tmp_path / "c2.md", "MOCK_FINAL RETRY\n")
            self._assert_retry_precheck_failure(home, tid, before, p2, "config_invalid")

    def test_retry_precheck_failure_does_not_acquire_group_lock(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pretrylock", "git")
            self._write_mockx_agent(home)
            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "g"],
            )
            gid = group["group_id"]
            p1 = write_file(tmp_path / "g1.md", "MOCK_EXIT 1\nMOCK_FINAL GF\n")
            resp, _ = submit(
                home, project["id"], "group child", p1, agent="mockx",
                extra=["--parent-task", gid],
            )
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "failed")
            (home / "agents" / "mockx.toml").unlink()
            p2 = write_file(tmp_path / "g2.md", "MOCK_FINAL GR\n")
            conn = db.connect(home)
            try:
                cfg = load_config(home)
                args = SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None)
                with mock.patch("orch.retry_ops.acquire_group_lock") as acquire:
                    with self.assertRaises(OrchError) as raised:
                        retry_task(conn, cfg, home, args)
                self.assertEqual(raised.exception.code, "not_found")
                acquire.assert_not_called()
            finally:
                conn.close()
            self.assertFalse((home / "locks" / f"group_{gid}.lock").exists())

    def test_retry_creates_new_turn_and_clears_session_and_error_state(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pretry", "git")
            p1 = write_file(
                tmp_path / "r1.md",
                "MOCK_WRITE a.txt first\nMOCK_EXIT 1\nMOCK_FINAL FIRST_FAIL\n",
            )
            resp, _ = submit(home, project["id"], "retry task", p1)
            tid = resp["task_id"]
            failed = wait_task(home, tid)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error_code"], "agent_exit_1")
            old_session = failed["agent_session_id"]
            self.assertTrue(old_session)
            old_turn = failed["latest_turn"]["id"]
            old_run_dir = Path(failed["latest_turn"]["run_dir"])
            self.assertTrue((old_run_dir / "result.md").is_file())
            p2 = write_file(
                tmp_path / "r2.md",
                "MOCK_WRITE b.txt second\nMOCK_FINAL RETRY_SECOND\n",
            )
            conn = db.connect(home)
            try:
                cfg = load_config(home)
                args = SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout="2m")
                with mock.patch("orch.retry_ops.spawn_worker", return_value=424242), \
                        mock.patch("orch.retry_ops.process_start_token", return_value="faketoken"):
                    payload = retry_task(conn, cfg, home, args)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["task_id"], tid)
                self.assertEqual(payload["status"], "queued")
                self.assertEqual(payload["turn_no"], 2)
                self.assertEqual(payload["timeout_sec"], 120)
                self.assertEqual(payload["worker_pid"], 424242)
                self.assertNotEqual(payload["turn_id"], old_turn)
                self.assertTrue(payload["advisor_decision_id"])

                row = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", (tid,))
                self.assertEqual(row["status"], "queued")
                self.assertIsNone(row["error_code"])
                self.assertIsNone(row["exit_code"])
                self.assertIsNone(row["duration_ms"])
                self.assertEqual(row["worker_pid"], 424242)
                self.assertEqual(row["worker_token"], "faketoken")
                self.assertIsNone(row["agent_pid"])
                self.assertIsNone(row["agent_token"])
                self.assertIsNone(row["verify_status"])
                self.assertEqual(row["conflict_files"], "[]")
                self.assertIsNone(row["agent_session_id"])
                self.assertEqual(row["active_turn_id"], payload["turn_id"])
                self.assertEqual(row["prompt_path"], str(p2.resolve()))
                self.assertEqual(row["turn_count"], 2)
                self.assertEqual(row["retry_count"], 1)
                self.assertEqual(row["timeout_sec"], 120)
                self.assertEqual(row["branch"], failed["branch"])
                self.assertEqual(row["worktree_path"], failed["worktree_path"])
                self.assertEqual(row["worktree_cleaned"], 0)
                turns = db.fetchall(
                    conn, "SELECT * FROM task_turns WHERE task_id = ? ORDER BY turn_no", (tid,),
                )
                self.assertEqual([t["turn_no"] for t in turns], [1, 2])
                self.assertEqual(turns[0]["status"], "failed")
                self.assertEqual(turns[0]["session_id"], old_session)
                self.assertEqual(turns[1]["id"], payload["turn_id"])
                self.assertEqual(turns[1]["status"], "queued")
                self.assertTrue((old_run_dir / "result.md").is_file())
                decisions = db.fetchall(
                    conn,
                    "SELECT attempt FROM advisor_decisions WHERE task_id = ? ORDER BY attempt",
                    (tid,),
                )
                self.assertEqual([d["attempt"] for d in decisions], [1, 2])
            finally:
                conn.close()

    def test_retry_cli_failure_then_success(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pretrycli", "git")
            p1 = write_file(
                tmp_path / "c1.md",
                "MOCK_WRITE c1.txt first\nMOCK_EXIT 1\nMOCK_FINAL CLI_FAIL\n",
            )
            resp, _ = submit(home, project["id"], "retry cli", p1)
            tid = resp["task_id"]
            failed = wait_task(home, tid)
            self.assertEqual(failed["status"], "failed")
            old_session = failed["agent_session_id"]
            p2 = write_file(
                tmp_path / "c2.md",
                "MOCK_WRITE c2.txt second\nMOCK_FINAL RETRY_CLI_OK\n",
            )
            retried, proc = orch_json(
                home, ["task", "retry", tid, "--prompt-file", str(p2), "--timeout", "2m"],
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(retried["turn_no"], 2)
            self.assertEqual(retried["status"], "queued")
            self.assertTrue(retried["ok"])
            done = wait_task(home, tid)
            self.assertEqual(done["status"], "done", done)
            self.assertEqual(done["turn_count"], 2)
            self.assertEqual(done["retry_count"], 1)
            self.assertTrue(done["agent_session_id"])
            self.assertNotEqual(done["agent_session_id"], old_session)
            turns = query_rows(
                home, "SELECT turn_no, status, session_id FROM task_turns"
                " WHERE task_id = ? ORDER BY turn_no", (tid,),
            )
            self.assertEqual([(t["turn_no"], t["status"]) for t in turns],
                             [(1, "failed"), (2, "done")])
            self.assertEqual(turns[0]["session_id"], old_session)
            self.assertNotEqual(turns[1]["session_id"], old_session)
            result, _ = orch_json(home, ["task", "result", tid])
            self.assertEqual(result["final_message"].strip(), "RETRY_CLI_OK")
            self.assertEqual(result["turn_no"], 2)

    def test_retry_rejects_done_cancelled_and_group(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pretrybad", "git")
            p1 = write_file(tmp_path / "d1.md", "MOCK_WRITE d.txt x\nMOCK_FINAL DONE\n")
            resp, _ = submit(home, project["id"], "done task", p1)
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            p2 = write_file(tmp_path / "d2.md", "MOCK_FINAL AGAIN\n")
            data, proc = orch_json(
                home, ["task", "retry", tid, "--prompt-file", str(p2)], expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"]["code"], "task_not_retryable")
            turns = query_rows(
                home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?", (tid,),
            )
            self.assertEqual(turns[0]["c"], 1)
            execute_sql(home, "UPDATE tasks SET status = 'cancelled' WHERE id = ?", (tid,))
            data, _ = orch_json(
                home, ["task", "retry", tid, "--prompt-file", str(p2)], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "task_not_retryable")

            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "g"],
            )
            data, _ = orch_json(
                home, ["task", "retry", group["group_id"], "--prompt-file", str(p2)],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")

    def test_retry_rejects_running_cleaned_readonly_and_closed_group(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pretrymore", "git")
            p2 = write_file(tmp_path / "mp.md", "MOCK_FINAL MORE\n")

            running_prompt = write_file(tmp_path / "run.md", "MOCK_SLEEP 4\nMOCK_FINAL R\n")
            resp, _ = submit(home, project["id"], "running task", running_prompt)
            running_id = resp["task_id"]
            _wait_running(home, running_id)
            data, proc = orch_json(
                home, ["task", "retry", running_id, "--prompt-file", str(p2)],
                expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "already_running")
            orch_json(home, ["task", "cancel", running_id])

            fail_prompt = write_file(tmp_path / "fail.md", "MOCK_EXIT 1\nMOCK_FINAL F\n")
            cleaned_resp, _ = submit(home, project["id"], "cleanup task", fail_prompt)
            cleaned_id = cleaned_resp["task_id"]
            self.assertEqual(wait_task(home, cleaned_id)["status"], "failed")
            orch_json(home, ["task", "cleanup", cleaned_id])
            data, _ = orch_json(
                home, ["task", "retry", cleaned_id, "--prompt-file", str(p2)],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "worktree_cleaned")

            folder = create_project(home, tmp_path, "pretryro", "folder")
            ro_prompt = write_file(
                tmp_path / "ro.md", "MOCK_WRITE rogue.txt bad\nMOCK_FINAL RO\n",
            )
            ro_resp, _ = submit(
                home, folder["id"], "readonly task", ro_prompt,
                extra=["--permission", "read-only"],
            )
            ro_id = ro_resp["task_id"]
            ro_status = wait_task(home, ro_id)
            self.assertEqual(ro_status["status"], "failed")
            self.assertEqual(ro_status["error_code"], "readonly_violation")
            data, _ = orch_json(
                home, ["task", "retry", ro_id, "--prompt-file", str(p2)],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "readonly_violation")

            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "closed"],
            )
            gid = group["group_id"]
            child_resp, _ = submit(
                home, project["id"], "child fail", fail_prompt,
                extra=["--parent-task", gid],
            )
            child_id = child_resp["task_id"]
            self.assertEqual(wait_task(home, child_id)["status"], "failed")
            execute_sql(home, "UPDATE tasks SET status = 'verified' WHERE id = ?", (gid,))
            data, _ = orch_json(
                home, ["task", "retry", child_id, "--prompt-file", str(p2)],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "group_closed")

    def test_retry_turn_no_drift_reevaluates_once_and_registers_only_new_turn(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home, _project, tid = self._failed_mockx_task(tmp_path, "retryturndrift")
            cfg = load_config(home)
            p2 = write_file(tmp_path / "p2.md", "MOCK_FINAL RETRY\n")
            calls = []
            def fake_eval(conn, cfg_, home_, task, turn, project_, prompt_text, explicit_timeout):
                decision = advisor.prepare_decision(
                    conn, cfg_, home_, task, turn, project_, prompt_text, explicit_timeout,
                )
                calls.append(turn["turn_no"])
                if len(calls) == 1:
                    execute_sql(
                        home,
                        "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status,"
                        " created_at) VALUES (?, ?, 2, ?, 'done', ?)",
                        ("turn_ext_2", tid, str(home / "runs" / tid / "turn_2"),
                         "2027-01-01T00:00:00Z"),
                    )
                return decision
            with closing(db.connect(home)) as conn, \
                    mock.patch("orch.retry_ops._advisor_evaluate", side_effect=fake_eval), \
                    mock.patch("orch.retry_ops.spawn_worker", return_value=4242), \
                    mock.patch("orch.retry_ops.process_start_token", return_value="tok"):
                payload = retry_task(
                    conn, cfg, home,
                    SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None),
                )
            self.assertEqual(calls, [2, 3])
            self.assertEqual(payload["turn_no"], 3)
            turns = query_rows(
                home,
                "SELECT turn_no, id FROM task_turns WHERE task_id = ? ORDER BY turn_no",
                (tid,),
            )
            self.assertEqual([t["turn_no"] for t in turns], [1, 2, 3])
            self.assertEqual(turns[-1]["id"], payload["turn_id"])
            self.assertNotEqual(turns[1]["id"], payload["turn_id"])
            decisions = query_rows(
                home,
                "SELECT attempt FROM advisor_decisions WHERE task_id = ? ORDER BY attempt",
                (tid,),
            )
            self.assertEqual([d["attempt"] for d in decisions], [1, 3])
            self.assertFalse((home / "runs" / tid / "turn_2").exists())
            self.assertTrue((home / "runs" / tid / "turn_3").is_dir())

    def test_retry_persist_decision_failure_leaves_no_residue(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home, _project, tid = self._failed_mockx_task(tmp_path, "retrypersist")
            cfg = load_config(home)
            before = self._snapshot_task_state(home, tid)
            before_decisions = query_rows(
                home,
                "SELECT * FROM advisor_decisions WHERE task_id = ? ORDER BY id",
                (tid,),
            )
            original = advisor.persist_decision
            def persist_then_raise(*args, **kwargs):
                original(*args, **kwargs)
                raise RuntimeError("persist boom")
            with closing(db.connect(home)) as conn, \
                    mock.patch("orch.advisor.persist_decision", side_effect=persist_then_raise), \
                    mock.patch("orch.retry_ops.spawn_worker", return_value=4242), \
                    mock.patch("orch.retry_ops.process_start_token", return_value="tok"):
                with self.assertRaises(OrchError) as raised:
                    retry_task(
                        conn, cfg, home,
                        SimpleNamespace(task_id=tid, prompt_file=None, timeout=None),
                    )
                self.assertEqual(raised.exception.code, "worker_spawn_failed")
                self.assertFalse(conn.in_transaction)
            self.assertEqual(self._snapshot_task_state(home, tid), before)
            self.assertEqual(
                query_rows(
                    home,
                    "SELECT * FROM advisor_decisions WHERE task_id = ? ORDER BY id",
                    (tid,),
                ),
                before_decisions,
            )
            self.assertFalse((home / "runs" / tid / "turn_2").exists())


if __name__ == "__main__":
    unittest.main()
