import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import helpers
from orch import tasks, worker
from orch.task_support import get_task as support_get_task
from orch.worker_state import _finish_db as state_finish_db


class SplitCompatibilityTest(unittest.TestCase):
    def test_public_symbols_are_reexported_from_original_modules(self):
        self.assertIs(tasks.get_task, support_get_task)
        self.assertIs(worker._finish_db, state_finish_db)
        self.assertIn("done", tasks.TERMINAL_STATUSES)
        self.assertIn("workspace-write", tasks.CAPABILITY_FOR)


class WaitTaskRegressionTest(unittest.TestCase):
    def test_invalid_task_id_error_is_immediate(self):
        error = RuntimeError("invalid task id")
        with mock.patch.object(helpers, "orch_json", side_effect=error) as cli, \
             mock.patch.object(helpers.time, "sleep", return_value=None) as sleeper:
            with self.assertRaisesRegex(RuntimeError, "invalid task id"):
                helpers.wait_task(None, "missing", timeout=5)
            cli.assert_called_once()
            sleeper.assert_not_called()

    def test_timeout_nonpositive_does_not_call_cli(self):
        with mock.patch.object(helpers, "orch_json") as cli:
            with self.assertRaisesRegex(AssertionError, r"task missing did not reach terminal state: None"):
                helpers.wait_task(None, "missing", timeout=0)
            cli.assert_not_called()

    def test_terminal_payload_is_returned_without_dropping_fields(self):
        payload = {
            "status": "done", "worktree_path": "C:/worktree", "branch": "task/x",
            "error_code": None,
        }
        with mock.patch.object(helpers, "orch_json", return_value=(payload, None)) as cli:
            self.assertIs(helpers.wait_task(None, "task1", timeout=1), payload)
            cli.assert_called_once()

    def test_extra_env_home_selects_read_only_database(self):
        with helpers.temp_dir() as tmp:
            home = Path(tmp) / "argument-home"
            override = Path(tmp) / "override-home"
            override.mkdir()
            database = override / "state.db"
            conn = sqlite3.connect(str(database))
            try:
                conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT)")
                conn.execute("INSERT INTO tasks VALUES (?, ?)", ("task1", "failed"))
                conn.commit()
            finally:
                conn.close()
            running = {"status": "running", "worktree_path": "before"}
            terminal = {
                "status": "failed", "worktree_path": "after", "branch": "task/x",
                "error_code": "worker_lost",
            }
            with mock.patch.object(
                helpers, "orch_json", side_effect=[(running, None), (terminal, None)]
            ) as cli:
                result = helpers.wait_task(
                    home, "task1", timeout=2, extra_env={"ORCH_HOME": str(override)},
                )
            self.assertEqual(result, terminal)
            self.assertEqual(cli.call_count, 2)

    def test_missing_database_uses_cli_fallback(self):
        with helpers.temp_dir() as tmp:
            running = {"status": "running"}
            terminal = {"status": "done", "worktree_path": "kept"}
            with mock.patch.object(
                helpers, "orch_json", side_effect=[(running, None), (terminal, None)]
            ) as cli:
                result = helpers.wait_task(Path(tmp), "task1", timeout=1)
            self.assertEqual(result, terminal)
            self.assertEqual(cli.call_count, 2)

    def test_dead_worker_reconcile_returns_failed_cli_payload(self):
        running = {"status": "running", "task_id": "task1"}
        failed = {"status": "failed", "error_code": "worker_lost", "task_id": "task1"}
        with mock.patch.object(
            helpers, "orch_json", side_effect=[(running, None), (failed, None)]
        ) as cli:
            result = helpers.wait_task(None, "task1", timeout=1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "worker_lost")
        self.assertEqual(cli.call_count, 2)

    def test_short_timeout_message_uses_last_cli_payload(self):
        payload = {"status": "running", "task_id": "task1"}
        with mock.patch.object(helpers, "orch_json", return_value=(payload, None)), \
             mock.patch.object(helpers.time, "sleep", return_value=None):
            with self.assertRaisesRegex(
                AssertionError, r"task task1 did not reach terminal state: .*'status': 'running'"
            ):
                helpers.wait_task(None, "task1", timeout=0.001)


if __name__ == "__main__":
    unittest.main()
