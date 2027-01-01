import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import temp_dir
from orch import cli, db, orphan_ops, worker, worker_helpers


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


class StartupReconcileWarningsTest(unittest.TestCase):
    def test_reconcile_exception_redacted_on_stderr_and_success_json(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            fake_key = "sk-abcdefgh12345678"
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   side_effect=RuntimeError(f"boom {fake_key}")):
                code, out, err = _invoke_cli(home, ["agent", "list", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(len(out.strip().splitlines()), 1)
            payload = json.loads(out.strip())
            self.assertTrue(payload["ok"])
            self.assertEqual(len(payload["reconcile_warnings"]), 1)
            self.assertIn("reconcile_orphans failed: RuntimeError: boom [REDACTED]",
                          payload["reconcile_warnings"][0])
            self.assertIn("WARNING: reconcile_orphans failed:", err)
            self.assertIn("[REDACTED]", err)
            self.assertNotIn(fake_key, out + err)

    def test_reconcile_partial_errors_warning(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            fake_key = "sk-zxcvbnmasdfghjk"
            errors = [f"path_{i} {fake_key}" for i in range(5)]
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   return_value={"runs": [], "worktrees": [], "errors": errors}):
                code, out, err = _invoke_cli(home, ["agent", "list", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out.strip())
            warning = payload["reconcile_warnings"][0]
            self.assertIn("reconcile_orphans partial: 5 cleanup error(s):", warning)
            self.assertIn(" (+2 more)", warning)
            self.assertIn("[REDACTED]", warning)
            self.assertNotIn(fake_key, out + err)
            self.assertIn("WARNING: reconcile_orphans partial:", err)

    def test_clean_reconcile_adds_no_output_or_field(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   return_value={"runs": [], "worktrees": [], "errors": []}):
                code, out, err = _invoke_cli(home, ["agent", "list", "--json"])
            self.assertEqual(code, 0)
            self.assertNotIn("reconcile_warnings", json.loads(out.strip()))
            self.assertEqual(err, "")

    def test_error_envelope_has_no_reconcile_warnings_field(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   side_effect=RuntimeError("reconcile broken")):
                code, out, err = _invoke_cli(home, ["task", "status", "task_missing", "--json"])
            self.assertEqual(code, 1)
            payload = json.loads(out.strip())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "not_found")
            self.assertNotIn("reconcile_warnings", payload)
            self.assertIn("WARNING: reconcile_orphans failed:", err)

    def test_startup_warnings_helper_survives_malformed_values(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            with mock.patch.object(orphan_ops, "reconcile_orphans", side_effect=ValueError("secret")), \
                 mock.patch.object(orphan_ops, "redact", side_effect=RuntimeError("redact broken")):
                self.assertEqual(
                    orphan_ops.startup_reconcile_warnings(None, home),
                    ["reconcile_orphans failed: ValueError"],
                )
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   return_value={"errors": [object()]}), \
                 mock.patch.object(orphan_ops, "redact", side_effect=RuntimeError("redact broken")):
                self.assertEqual(
                    orphan_ops.startup_reconcile_warnings(None, home),
                    ["reconcile_orphans partial: warning formatting failed"],
                )
            with mock.patch.object(orphan_ops, "reconcile_orphans", return_value=None):
                self.assertEqual(orphan_ops.startup_reconcile_warnings(None, home), [])

    def test_watch_and_retry_dry_run_skip_startup_reconcile(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            with mock.patch.object(orphan_ops, "reconcile_orphans",
                                   side_effect=RuntimeError("must not run")) as reconcile, \
                 mock.patch.object(cli, "watch_task", return_value=iter(())):
                code, _, err = _invoke_cli(home, ["task", "watch", "task_missing", "--json"])
                self.assertEqual(code, 0)
                reconcile.assert_not_called()
                _invoke_cli(home, ["task", "retry", "task_missing", "--dry-run", "--json"])
                reconcile.assert_not_called()
            self.assertNotIn("WARNING:", err)


class FinishTurnTest(unittest.TestCase):
    def test_truthy_finish_db_short_circuits(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home)
            conn = db.connect(home)
            try:
                with mock.patch.object(worker, "_finish_db", return_value=mock.MagicMock()) as finish:
                    self.assertTrue(worker._finish_turn(
                        conn, "task_f1", "turn_f1", run_dir, "failed", None, "x", None, 10,
                    ))
                finish.assert_called_once_with(
                    conn, "task_f1", "turn_f1", "failed", None, "x", None, 10,
                )
                self.assertEqual(
                    db.fetchone(conn, "SELECT status FROM tasks WHERE id = 'task_f1'")["status"],
                    "running",
                )
            finally:
                conn.close()

    def test_cancelled_finish_db_rejection_logs_and_keeps_cancelled(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home, status="cancelled", turn_status="cancelled")
            conn = db.connect(home)
            try:
                with mock.patch.object(worker, "_finish_db", return_value=False):
                    self.assertFalse(worker._finish_turn(
                        conn, "task_f1", "turn_f1", run_dir, "failed", None, "worker_error",
                        None, 5,
                    ))
                log = (run_dir / "worker.log").read_text(encoding="utf-8")
                self.assertIn(
                    "finish_db_skipped reason=cancelled task_id=task_f1 turn_id=turn_f1"
                    " task_status=cancelled turn_status=cancelled", log,
                )
                task = db.fetchone(conn, "SELECT status FROM tasks WHERE id = 'task_f1'")
                turn = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = 'turn_f1'")
                self.assertEqual((task["status"], turn["status"]), ("cancelled", "cancelled"))
            finally:
                conn.close()

    def test_non_cancelled_finish_db_rejection_raises(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home, active_turn_id="turn_other")
            conn = db.connect(home)
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    worker._finish_turn(
                        conn, "task_f1", "turn_f1", run_dir, "done", 0, None, "sess_1", 7,
                    )
                message = str(ctx.exception)
                self.assertIn("finish_db_rejected task_id=task_f1 turn_id=turn_f1", message)
                self.assertIn("task_status=running turn_status=running", message)
                self.assertFalse((run_dir / "worker.log").exists())
                task = db.fetchone(conn, "SELECT status FROM tasks WHERE id = 'task_f1'")
                turn = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = 'turn_f1'")
                self.assertEqual((task["status"], turn["status"]), ("running", "running"))
            finally:
                conn.close()


class WorkerErrorLogTest(unittest.TestCase):
    def test_fail_worker_error_appends_after_sentinel_with_traceback(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home)
            log = run_dir / "worker.log"
            log.write_text("old-marker", encoding="utf-8", newline="\n")
            conn = db.connect(home)
            try:
                with self.assertRaisesRegex(RuntimeError, "finish_db_rejected"):
                    try:
                        raise RuntimeError("finish_db_rejected task_id=task_f1 turn_id=turn_f1")
                    except RuntimeError as exc:
                        worker_helpers.fail_worker_error(conn, home, "task_f1", "turn_f1", exc)
                        raise
                lines = log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines[0], "old-marker")
                self.assertTrue(any("Traceback (most recent call last):" in line for line in lines[1:]))
                self.assertTrue(any("RuntimeError: finish_db_rejected" in line for line in lines[1:]))
                task = db.fetchone(conn, "SELECT status, error_code FROM tasks WHERE id = 'task_f1'")
                turn = db.fetchone(conn, "SELECT status, error_code FROM task_turns WHERE id = 'turn_f1'")
                self.assertEqual((task["status"], task["error_code"]), ("failed", "worker_error"))
                self.assertEqual((turn["status"], turn["error_code"]), ("failed", "worker_error"))
            finally:
                conn.close()

    def test_worker_main_fail_worker_error_real_db(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home, worker_pid=os.getpid(), worker_token="wtok")
            log = run_dir / "worker.log"
            log.write_text("old-sentinel", encoding="utf-8", newline="\n")
            conn = db.connect(home)
            try:
                task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = 'task_f1'")
                turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = 'turn_f1'")
            finally:
                conn.close()
            rejected = RuntimeError(
                "finish_db_rejected task_id=task_f1 turn_id=turn_f1"
                " task_status=running turn_status=running",
            )
            with mock.patch.dict(os.environ, {"ORCH_HOME": str(home)}), \
                 mock.patch.object(sys, "stdin", io.StringIO("prompt")), \
                 mock.patch.object(worker, "create_job_for_current_process", return_value=True), \
                 mock.patch.object(worker, "wait_for_rows", return_value=(task, turn)), \
                 mock.patch.object(worker, "wait_for_claim", return_value="claimed"), \
                 mock.patch.object(worker, "_execute", side_effect=rejected):
                self.assertEqual(worker.worker_main("task_f1", "turn_f1"), 0)
            conn = db.connect(home)
            try:
                row = db.fetchone(conn, "SELECT status, error_code FROM tasks WHERE id = 'task_f1'")
                trow = db.fetchone(conn, "SELECT status, error_code FROM task_turns WHERE id = 'turn_f1'")
            finally:
                conn.close()
            self.assertEqual((row["status"], row["error_code"]), ("failed", "worker_error"))
            self.assertEqual((trow["status"], trow["error_code"]), ("failed", "worker_error"))
            lines = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "old-sentinel")
            self.assertTrue(any("RuntimeError: finish_db_rejected" in line for line in lines[1:]))


class _FakeAdapter:
    kind = "fake"

    @staticmethod
    def build_exec(task, turn, prompt, cwd, resume=False):
        return {"argv": ["fake-agent"], "stdin": prompt}

    @staticmethod
    def parse_stream(lines):
        return {"final_message": "OK", "session_id": "sess_terminal_1"}


class _FakeProc:
    pid = 999999

    def __init__(self, *args, **kwargs):
        self.returncode = 0
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class WorkerExecuteFinishCallTest(unittest.TestCase):
    @staticmethod
    def _base_task(home, run_dir, session="sess_1"):
        return {
            "id": "task_f1", "project_id": "proj_f", "agent_id": "mock",
            "permission": "workspace-write", "worktree_path": None,
            "agent_session_id": session, "timeout_sec": 60,
        }

    @staticmethod
    def _base_turn(run_dir):
        return {"id": "turn_f1", "turn_no": 1, "run_dir": str(run_dir), "status": "running"}

    def test_prompt_missing_calls_finish_turn(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home)
            conn = db.connect(home)
            try:
                with mock.patch.object(worker, "load_agent", return_value={}), \
                     mock.patch.object(worker, "create_adapter", return_value=_FakeAdapter()), \
                     mock.patch.object(worker, "owns_turn", return_value=True), \
                     mock.patch.object(worker, "write_meta"), \
                     mock.patch.object(worker, "_finish_turn", return_value=True) as finish:
                    worker._execute(
                        conn, {}, home, self._base_task(home, run_dir),
                        self._base_turn(run_dir), "",
                    )
                args = finish.call_args.args
                self.assertEqual(len(args), 9)
                self.assertEqual(args[0], conn)
                self.assertEqual(args[1:3], ("task_f1", "turn_f1"))
                self.assertEqual(Path(args[3]), run_dir)
                self.assertEqual(args[4:7], ("failed", None, "prompt_missing"))
                self.assertEqual(args[7], "sess_1")
                self.assertIsInstance(args[8], int)
            finally:
                conn.close()

    def test_setup_failed_calls_finish_turn(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home)
            conn = db.connect(home)
            try:
                with mock.patch.object(worker, "load_agent", return_value={}), \
                     mock.patch.object(worker, "create_adapter", return_value=_FakeAdapter()), \
                     mock.patch.object(worker, "owns_turn", return_value=True), \
                     mock.patch.object(worker, "_run_setup", return_value=(False, "setup broke")), \
                     mock.patch.object(worker, "write_meta"), \
                     mock.patch.object(worker, "_finish_turn", return_value=True) as finish:
                    worker._execute(
                        conn, {}, home, self._base_task(home, run_dir),
                        self._base_turn(run_dir), "prompt",
                    )
                args = finish.call_args.args
                self.assertEqual(len(args), 9)
                self.assertEqual(Path(args[3]), run_dir)
                self.assertEqual(args[4:7], ("failed", None, "setup_failed"))
                self.assertEqual(args[7], "sess_1")
                self.assertIsInstance(args[8], int)
            finally:
                conn.close()

    def test_normal_terminal_calls_finish_turn_with_done(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home)
            conn = db.connect(home)
            try:
                task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = 'task_f1'")
                turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = 'turn_f1'")
                with mock.patch.object(worker, "load_agent", return_value={}), \
                     mock.patch.object(worker, "create_adapter", return_value=_FakeAdapter()), \
                     mock.patch.object(worker.subprocess, "Popen", side_effect=_FakeProc), \
                     mock.patch.object(worker, "create_anonymous_job", return_value=None), \
                     mock.patch.object(worker, "_finalize_git",
                                       return_value={"changed_files": [], "diff_stat": "", "error": None}), \
                     mock.patch.object(worker, "_finish_turn", return_value=True) as finish:
                    worker._execute(conn, {}, home, task, turn, "prompt")
                args = finish.call_args.args
                self.assertEqual(len(args), 9)
                self.assertEqual(args[0], conn)
                self.assertEqual(args[1:3], ("task_f1", "turn_f1"))
                self.assertEqual(Path(args[3]), run_dir)
                self.assertEqual(args[4:7], ("done", 0, None))
                self.assertEqual(args[7], "sess_terminal_1")
                self.assertIsInstance(args[8], int)
            finally:
                conn.close()

    def test_cancelled_db_finish_db_rejection_logs_from_prompt_missing(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True, exist_ok=True)
            db.init_db(home)
            run_dir = _seed_task(home, status="cancelled", turn_status="cancelled")
            conn = db.connect(home)
            try:
                task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = 'task_f1'")
                turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = 'turn_f1'")
                with mock.patch.object(worker, "load_agent", return_value={}), \
                     mock.patch.object(worker, "create_adapter", return_value=_FakeAdapter()), \
                     mock.patch.object(worker, "owns_turn", return_value=True), \
                     mock.patch.object(worker, "_finish_db", return_value=False), \
                     mock.patch.object(worker, "write_meta"):
                    worker._execute(conn, {}, home, task, turn, "")
                log = (run_dir / "worker.log").read_text(encoding="utf-8")
                self.assertIn(
                    "finish_db_skipped reason=cancelled task_id=task_f1 turn_id=turn_f1"
                    " task_status=cancelled turn_status=cancelled", log,
                )
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
