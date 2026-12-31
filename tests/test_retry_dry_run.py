import hashlib
import io
import json
import os
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import (
    create_project, execute_sql, orch_json, query_rows, run_orch, submit, temp_dir,
    wait_task, write_file,
)
from orch import cli, db
from orch.config import load_config
from orch.group_lock import FRESH_LOCK_MS, acquire_group_lock, group_lock_busy, lock_dir_for
from orch.orphan_ops import ORPHAN_GRACE_SEC
from orch.retry_ops import retry_task


class RetryDryRunTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(temp_dir()))
        self.home = self.root / "home"
        self.agent = self.home / "agents" / "mockx.toml"

    def _write_mockx_agent(self, enabled=True, capabilities=("exec_json", "workspace_write")):
        write_file(
            self.agent,
            'id = "mockx"\nkind = "mock"\nbuiltin = true\n'
            f"enabled = {json.dumps(enabled)}\ncapabilities = {json.dumps(capabilities)}\n",
        )

    def _failed_task(self, grouped=False):
        project = create_project(self.home, self.root, "dry", "git")
        self._write_mockx_agent()
        extra = []
        if grouped:
            group, _ = orch_json(
                self.home, ["task", "group", "--project", project["id"], "--title", "g"],
            )
            self.gid = group["group_id"]
            extra = ["--parent-task", self.gid]
        self.prompt = write_file(self.root / "prompt.md", "MOCK_EXIT 1\nMOCK_FINAL DRY\n")
        self.digest = hashlib.sha256(self.prompt.read_bytes()).hexdigest()
        response, _ = submit(
            self.home, project["id"], "dry", self.prompt, agent="mockx", extra=extra,
        )
        self.tid = response["task_id"]
        self.assertEqual(wait_task(self.home, self.tid)["status"], "failed")
        self.command = ["task", "retry", self.tid]
        self.run_dir = self.home / "runs" / self.tid / "turn_1"

    def _snapshot_task_state(self):
        rows = [
            query_rows(self.home, f"SELECT * FROM {table} ORDER BY id")
            for table in ("tasks", "task_turns", "advisor_decisions")
        ]
        # Include lock directories, their owner files, and sibling .lock.guard files.
        paths = {
            p.relative_to(self.home): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for folder in ("runs", "worktrees", "locks")
            for p in (self.home / folder).rglob("*")
        }
        return rows, paths, (self.home / "locks").exists()

    def _dry_run(self, *extra, codes=()):
        before = self._snapshot_task_state()
        payload, proc = orch_json(self.home, self.command + ["--dry-run", *extra])
        self.assertEqual(self._snapshot_task_state(), before)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["task_id"], self.tid)
        self.assertIs(payload["retryable"], not codes)
        for item in payload["blockers"]:
            self.assertEqual(set(item), {"code", "message"})
            self.assertTrue(item["message"])
        self.assertEqual([b["code"] for b in payload["blockers"]], list(codes))
        return payload, proc

    def _assert_no_writes_or_dispatch(self, **extra):
        before = self._snapshot_task_state()
        args = SimpleNamespace(task_id=self.tid, dry_run=True, **extra)
        with closing(db.connect(self.home)) as conn, \
                mock.patch("orch.retry_ops.acquire_group_lock") as lock, \
                mock.patch("orch.retry_ops._advisor_evaluate") as advisor, \
                mock.patch("orch.retry_ops.spawn_worker") as spawn, \
                mock.patch("orch.retry_ops.cleanup_run_dir") as cleanup, \
                mock.patch("orch.retry_ops.prepare_turn_files") as prepare:
            sql = []
            conn.set_trace_callback(sql.append)
            report = retry_task(conn, load_config(self.home), self.home, args)
            self.assertTrue(all(stmt.lstrip().upper().startswith("SELECT") for stmt in sql), sql)
            for operation in (lock, advisor, spawn, cleanup, prepare):
                operation.assert_not_called()
        self.assertEqual(self._snapshot_task_state(), before)
        return report

    def test_stored_and_explicit_fields_and_read_only_behavior(self):
        self._failed_task()
        explicit = write_file(self.root / "explicit.md", "MOCK_FINAL OTHER\n")
        for source, file, extra, timeout in (
            ("stored", self.prompt, [], 1800),
            ("explicit", explicit, ["--prompt-file", explicit, "--timeout", "2m"], 120),
        ):
            with self.subTest(source=source):
                payload, _ = self._dry_run(*extra)
                self.assertEqual(payload["status"], "failed")
                self.assertEqual(payload["timeout_sec"], timeout)
                self.assertEqual(payload["agent"], {
                    "agent_id": "mockx", "config_ok": True, "error_code": None, "warnings": [],
                })
                self.assertEqual(payload["prompt"], {
                    "source": source, "reused": source == "stored", "path": str(file.resolve()),
                    "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
                    "expected_sha256": self.digest if source == "stored" else None,
                    "error_code": None,
                })
                report = self._assert_no_writes_or_dispatch(
                    prompt_file=file if extra else None, timeout="2m" if extra else None,
                )
                self.assertEqual(report, payload)

    def test_status_worktree_readonly_and_timeout_blockers(self):
        self._failed_task()
        for status, codes in (
            ("done", ["task_not_retryable"]), ("running", ["already_running"]),
            ("queued", ["already_running"]), ("timeout", []),
        ):
            with self.subTest(status=status):
                execute_sql(self.home, "UPDATE tasks SET status = ? WHERE id = ?", (status, self.tid))
                report, _ = self._dry_run(codes=codes)
                self.assertEqual(report["status"], status)
                self.assertTrue(report["prompt"]["reused"])
        report, _ = self._dry_run("--timeout", "not-a-duration", codes=["invalid_argument"])
        self.assertIsNone(report["timeout_sec"])
        meta = self.run_dir / "meta.json"
        original = meta.read_bytes()
        write_file(meta, '{"readonly_violation": true}')
        self._dry_run(codes=["readonly_violation"])
        meta.write_bytes(original)
        orch_json(self.home, ["task", "cleanup", self.tid])
        self._dry_run(codes=["worktree_cleaned"])

    def test_group_child_unlocked_busy_and_closed(self):
        self._failed_task(grouped=True)
        self.assertTrue(self._assert_no_writes_or_dispatch()["retryable"])
        self._dry_run()
        with acquire_group_lock(self.home, self.gid, "active"):
            self._dry_run(codes=["group_busy"])
            self.assertFalse(self._assert_no_writes_or_dispatch()["retryable"])
        execute_sql(self.home, "UPDATE tasks SET status = 'verified' WHERE id = ?", (self.gid,))
        self._dry_run(codes=["group_closed"])

    def test_lock_probe_never_creates_guards_or_reclaims(self):
        gid = "group_check"
        lock = lock_dir_for(self.home, gid)
        self.assertFalse(group_lock_busy(self.home, gid))
        self.assertFalse(lock.parent.exists())
        lock.mkdir(parents=True)
        owner = write_file(lock / "owner.json", "{")
        for age, busy in ((None, True), (FRESH_LOCK_MS - 1, True), (FRESH_LOCK_MS, False)):
            with self.subTest(age=age), mock.patch("orch.group_lock._lock_age_ms", return_value=age):
                self.assertIs(group_lock_busy(self.home, gid), busy)
                self.assertEqual(owner.read_bytes(), b"{")
        write_file(owner, '{"pid": 1, "token": "stale"}')
        with mock.patch("orch.group_lock._owner_alive", return_value=False):
            self.assertFalse(group_lock_busy(self.home, gid))
        self.assertEqual(list(lock.parent.iterdir()), [lock])
        self.assertTrue(owner.is_file())

    def test_agent_load_failures_and_informational_warnings(self):
        self._failed_task()
        self.agent.unlink()
        for code in ("not_found", "config_invalid"):
            with self.subTest(code=code):
                if code == "config_invalid":
                    write_file(self.agent, 'kind = [\n')
                payload, _ = self._dry_run(codes=[code])
                self.assertEqual(payload["agent"], {
                    "agent_id": "mockx", "config_ok": False, "error_code": code, "warnings": [],
                })
                self.assertTrue(payload["prompt"]["reused"])
        for enabled, caps, warnings in (
            (False, ["exec_json", "workspace_write"], ["agent_disabled"]),
            (True, ["workspace_write"], ["exec_json_missing"]),
            (True, ["exec_json"], ["unsupported_permission"]),
            (False, [], ["agent_disabled", "exec_json_missing", "unsupported_permission"]),
        ):
            with self.subTest(warnings=warnings):
                self._write_mockx_agent(enabled, caps)
                payload, _ = self._dry_run()
                self.assertTrue(payload["agent"]["config_ok"])
                self.assertIsNone(payload["agent"]["error_code"])
                self.assertEqual(payload["agent"]["warnings"], warnings)

    def test_collects_all_blockers_in_check_order(self):
        self._failed_task(grouped=True)
        execute_sql(self.home, "UPDATE tasks SET status = 'verified' WHERE id = ?", (self.gid,))
        execute_sql(
            self.home, "UPDATE tasks SET status = 'done', worktree_cleaned = 1, "
            "project_id = 'missing', timeout_sec = 'bad' WHERE id = ?", (self.tid,),
        )
        write_file(self.run_dir / "meta.json", '{"readonly_violation": true}')
        write_file(self.agent, "invalid toml")
        self.prompt.unlink()
        codes = [
            "task_not_retryable", "group_closed", "group_busy", "worktree_cleaned",
            "readonly_violation", "config_invalid", "not_found", "prompt_file_missing",
            "invalid_argument",
        ]
        with acquire_group_lock(self.home, self.gid, "active"):
            payload, _ = self._dry_run(codes=codes)
        self.assertEqual(payload["agent"]["error_code"], "config_invalid")
        self.assertIsNone(payload["timeout_sec"])
        self.assertEqual(payload["prompt"]["error_code"], "prompt_file_missing")
        self.assertFalse(payload["prompt"]["reused"])
        self.assertIsNone(payload["prompt"]["sha256"])
        self.assertEqual(payload["prompt"]["expected_sha256"], self.digest)

    def test_invalid_explicit_does_not_fall_back_and_missing_hash_is_reported(self):
        self._failed_task()
        for value in ("", str(self.root / "missing.md")):
            with self.subTest(value=value):
                payload, _ = self._dry_run("--prompt-file", value, codes=["invalid_argument"])
                self.assertEqual(payload["prompt"], {
                    "source": "explicit", "reused": False, "path": value,
                    "sha256": None, "expected_sha256": None, "error_code": "invalid_argument",
                })
        (self.run_dir / "prompt.md").unlink()
        payload, _ = self._dry_run(codes=["prompt_hash_missing"])
        self.assertEqual(payload["prompt"]["error_code"], "prompt_hash_missing")
        self.assertIsNone(payload["prompt"]["expected_sha256"])
        self.assertFalse(payload["prompt"]["reused"])

    def test_missing_task_group_id_and_argparse_errors(self):
        self._failed_task(grouped=True)
        for args, code, rc in (
            (["missing"], "not_found", 1), ([self.gid], "invalid_argument", 1),
            ([self.tid, "--timeout"], "invalid_argument", 2),
        ):
            with self.subTest(args=args):
                data, proc = orch_json(
                    self.home, ["task", "retry", "--dry-run", *args], expect_ok=False,
                )
                self.assertEqual(proc.returncode, rc)
                self.assertFalse(data["ok"])
                self.assertEqual(data["error"]["code"], code)

    def test_cli_skips_reconcile_only_for_dry_run(self):
        self._failed_task()
        with mock.patch.dict(os.environ, {"ORCH_HOME": str(self.home)}), \
                mock.patch("orch.orphan_ops.reconcile_orphans") as reconcile:
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main([*self.command, "--dry-run", "--json"]), 0)
            self.assertTrue(json.loads(output.getvalue())["retryable"])
            reconcile.assert_not_called()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["task", "list", "--json"]), 0)
            reconcile.assert_called_once()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([*self.command, "--timeout", "bad", "--json"]), 1)
            self.assertEqual(reconcile.call_count, 2)

    def test_cli_preserves_expired_orphan_until_ordinary_command(self):
        self._failed_task()
        orphan = self.home / "runs" / "task_00000000"
        orphan.mkdir()
        old = time.time() - 2 * ORPHAN_GRACE_SEC
        os.utime(orphan, (old, old))
        self._dry_run()
        self.assertTrue(orphan.is_dir())
        orch_json(self.home, ["task", "list"])
        self.assertFalse(orphan.exists())

    def test_prompt_body_absent_from_errors_reports_and_human_output(self):
        self._failed_task()
        marker = "BODY_ONLY_DO_NOT_PRINT"
        write_file(self.prompt, marker + "\n")
        actual = hashlib.sha256(self.prompt.read_bytes()).hexdigest()
        error, real_proc = orch_json(self.home, self.command, expect_ok=False)
        self.assertEqual(error["error"]["code"], "prompt_changed")
        self.assertNotIn(marker, json.dumps(error))
        report, dry_proc = self._dry_run(codes=["prompt_changed"])
        self.assertNotIn(marker, report["blockers"][0]["message"])
        self.assertEqual(report["prompt"], {
            "source": "stored", "path": str(self.prompt.resolve()), "reused": False,
            "sha256": actual, "expected_sha256": self.digest, "error_code": "prompt_changed",
        })
        _, explicit_proc = self._dry_run("--prompt-file", self.prompt)
        human_error = run_orch(self.home, self.command)
        self.assertEqual(human_error.returncode, 1)
        self.assertIn("prompt_changed", human_error.stderr)
        self._write_mockx_agent(enabled=False)
        human = run_orch(self.home, [*self.command, "--dry-run", "--timeout", "bad"])
        self.assertEqual(human.returncode, 0)
        for part in (
            f"task={self.tid} dry_run=True status=failed retryable=False",
            "agent=mockx config_ok=True error=None", "warnings=agent_disabled",
            f"prompt source=stored reused=False sha256={actual} error=prompt_changed",
            "blocker: prompt_changed", "blocker: invalid_argument",
        ):
            self.assertIn(part, human.stdout)
        for proc in (real_proc, dry_proc, explicit_proc, human_error, human):
            self.assertNotIn(marker, proc.stdout)
            self.assertNotIn(marker, proc.stderr)

    def test_old_human_retry_payload_without_dry_run_key(self):
        args = SimpleNamespace(cmd="task", task_cmd="retry")
        old = {"task_id": "task_x", "turn_id": "turn_x", "status": "queued", "worker_pid": 7}
        output = io.StringIO()
        with redirect_stdout(output):
            cli.print_text(args, old)
        self.assertEqual(output.getvalue().strip(), "task=task_x turn=turn_x status=queued worker_pid=7")


if __name__ == "__main__":
    unittest.main()
