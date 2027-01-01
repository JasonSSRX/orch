import hashlib
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import (
    create_project, execute_sql, orch_json, query_rows, submit, temp_dir, wait_task,
    write_file,
)
from orch import db, retry_ops
from orch.config import load_config
from orch.errors import OrchError


class RetryPromptTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(temp_dir())).resolve()
        self.home = self.root / "home"
        # Setup runs only on turn 1. The same prompt can succeed on a real retry.
        project = create_project(
            self.home, self.root, "prompt", "git", extra=["--setup-cmd", "exit 1"],
        )
        self.prompt = self.root / "original.md"
        self.text = "中文 😀\nMOCK_FINAL RETRIED\n"
        self.prompt.write_bytes(self.text.replace("\n", "\r\n").encode("utf-8"))
        self.digest = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
        response, _ = submit(self.home, project["id"], "prompt", self.prompt)
        self.tid = response["task_id"]
        failed = wait_task(self.home, self.tid)
        self.assertEqual((failed["status"], failed["error_code"]), ("failed", "setup_failed"))
        self.meta = Path(self._turns()[0]["prompt_path"])
        self.command = ["task", "retry", self.tid]

    def _turns(self):
        return query_rows(
            self.home, "SELECT * FROM task_turns WHERE task_id = ? ORDER BY turn_no", (self.tid,),
        )

    def _task(self):
        return query_rows(self.home, "SELECT * FROM tasks WHERE id = ?", (self.tid,))[0]

    def _snapshot_task_state(self):
        paths = {
            path.relative_to(self.home): path.read_bytes() if path.is_file() else None
            for folder in ("runs", "worktrees")
            for path in (self.home / folder).rglob("*")
        }
        return self._task(), self._turns(), paths

    def _assert_cli_rejected(self, code, *extra):
        before = self._snapshot_task_state()
        data, proc = orch_json(self.home, self.command + list(extra), expect_ok=False)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"]["code"], code)
        self.assertEqual(self._snapshot_task_state(), before)

    def _assert_direct_rejected(self, code, *, cfg=None, prompt_file=None):
        before = self._snapshot_task_state()
        args = SimpleNamespace(task_id=self.tid, prompt_file=prompt_file, timeout=None)
        with closing(db.connect(self.home)) as conn:
            cfg = cfg or load_config(self.home)
            with self.assertRaises(OrchError) as raised:
                retry_ops.retry_task(conn, cfg, self.home, args)
            self.assertEqual(raised.exception.code, code)
            self.assertFalse(conn.in_transaction)
            args.dry_run = True
            report = retry_ops.retry_task(conn, cfg, self.home, args)
        self.assertEqual([b["code"] for b in report["blockers"]], [code])
        self.assertFalse(report["retryable"])
        self.assertEqual(self._snapshot_task_state(), before)
        return report

    def test_reuse_utf8_crlf_and_complete_second_turn(self):
        before = self._task()
        self.assertEqual(before["prompt_path"], str(self.prompt.resolve()))
        self.assertIn(b"\r\n", self.prompt.read_bytes())
        self.assertNotEqual(hashlib.sha256(self.prompt.read_bytes()).hexdigest(), self.digest)
        data, proc = orch_json(self.home, self.command)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(data["prompt_source"], "reused")
        self.assertEqual(data["prompt_sha256"], self.digest)
        self.assertEqual(data["turn_no"], 2)
        done = wait_task(self.home, self.tid)
        self.assertEqual((done["status"], done["retry_count"]), ("done", 1))
        after = self._task()
        self.assertEqual(after["prompt_path"], before["prompt_path"])
        self.assertEqual(after["worktree_path"], before["worktree_path"])
        turns = self._turns()
        self.assertEqual([(t["turn_no"], t["status"]) for t in turns], [(1, "failed"), (2, "done")])
        for turn in turns:
            metadata = Path(turn["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn(f"prompt_sha256: {self.digest}", metadata.splitlines())
            self.assertNotIn("MOCK_FINAL", metadata)
        result, _ = orch_json(self.home, ["task", "result", self.tid])
        self.assertEqual(result["final_message"].strip(), "RETRIED")

    def test_missing_or_relative_stored_path(self):
        for path in (None, "", "original.md", str(self.root / "missing.md"), str(self.root)):
            with self.subTest(path=path):
                execute_sql(self.home, "UPDATE tasks SET prompt_path = ? WHERE id = ?", (path, self.tid))
                self._assert_cli_rejected("prompt_file_missing")

    def test_invalid_or_changed_prompt_contents(self):
        for content, code in (
            (b"\t\r\n ", "prompt_invalid"),
            (b"\xff", "prompt_invalid"),
            (b"changed\n", "prompt_changed"),
        ):
            with self.subTest(content=content):
                self.prompt.write_bytes(content)
                self._assert_cli_rejected(code)

    def test_read_errors_distinguish_metadata_stored_and_explicit(self):
        read_text = Path.read_text
        for target, explicit, error, code in (
            (self.meta, None, PermissionError, "prompt_hash_missing"),
            (self.prompt, None, PermissionError, "prompt_invalid"),
            (self.prompt, None, FileNotFoundError, "prompt_invalid"),
            (self.prompt, self.prompt, PermissionError, "invalid_argument"),
        ):
            with self.subTest(target=target, explicit=explicit, error=error):
                def selective_read(path, *args, **kwargs):
                    if path == target:
                        raise error("PRIVATE_PROMPT_BODY")
                    return read_text(path, *args, **kwargs)

                with mock.patch.object(Path, "read_text", selective_read):
                    report = self._assert_direct_rejected(code, prompt_file=explicit)
                self.assertNotIn("PRIVATE_PROMPT_BODY", str(report))
                self.assertEqual(report["prompt"]["error_code"], code)
                self.assertEqual(report["prompt"]["path"], str(self.prompt))
                expected = self.digest if code == "prompt_invalid" else None
                self.assertEqual(report["prompt"]["expected_sha256"], expected)
                self.assertFalse(report["prompt"]["reused"])

    def test_metadata_requires_one_exact_lowercase_hash_line(self):
        line = f"prompt_sha256: {self.digest}"
        for content in (
            b"prompt_chars: 42\n", b"\xff", f"{line}\n{line}\n".encode(),
            f"prompt_sha256: {self.digest.upper()}".encode(), f"{line} ".encode(),
            f" {line}".encode(), line[:-1].encode(),
        ):
            with self.subTest(content=content):
                self.meta.write_bytes(content)
                self._assert_cli_rejected("prompt_hash_missing")
        self.meta.unlink()
        self._assert_cli_rejected("prompt_hash_missing")

    def test_missing_turn_or_invalid_metadata_path_cannot_fall_back(self):
        for path in ("relative.md", str(self.root / "missing.md"), str(self.root)):
            with self.subTest(path=path):
                execute_sql(
                    self.home, "UPDATE task_turns SET prompt_path = ? WHERE task_id = ?",
                    (path, self.tid),
                )
                self.assertTrue(self.meta.is_file())
                self._assert_cli_rejected("prompt_hash_missing")
        execute_sql(self.home, "DELETE FROM task_turns WHERE task_id = ?", (self.tid,))
        self._assert_cli_rejected("prompt_hash_missing")

    def test_empty_or_null_metadata_path_uses_run_dir(self):
        for value in (None, ""):
            with self.subTest(value=value):
                execute_sql(
                    self.home, "UPDATE task_turns SET prompt_path = ? WHERE task_id = ?",
                    (value, self.tid),
                )
                report, _ = orch_json(self.home, self.command + ["--dry-run"])
                self.assertTrue(report["retryable"])
                self.assertTrue(report["prompt"]["reused"])
                self.assertEqual(report["prompt"]["expected_sha256"], self.digest)
        data, _ = orch_json(self.home, self.command)
        self.assertEqual(data["prompt_source"], "reused")
        self.assertEqual(wait_task(self.home, self.tid)["status"], "done")

    def test_explicit_file_replaces_path_and_hash_even_if_original_is_missing(self):
        self._assert_cli_rejected("invalid_argument", "--prompt-file", "")
        self.prompt.unlink()
        self.meta.unlink()
        replacement = write_file(self.root / "replacement.md", "MOCK_FINAL EXPLICIT\n")
        digest = hashlib.sha256(replacement.read_bytes()).hexdigest()
        data, _ = orch_json(self.home, self.command + ["--prompt-file", replacement])
        self.assertEqual(data["prompt_source"], "explicit")
        self.assertEqual(data["prompt_sha256"], digest)
        self.assertEqual(wait_task(self.home, self.tid)["status"], "done")
        self.assertEqual(self._task()["prompt_path"], str(replacement.resolve()))
        metadata = Path(self._turns()[-1]["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn(f"prompt_sha256: {digest}", metadata.splitlines())

    def test_retry_uses_latest_continue_prompt(self):
        orch_json(self.home, self.command)
        self.assertEqual(wait_task(self.home, self.tid)["status"], "done")
        followup = write_file(self.root / "continue.md", "MOCK_EXIT 1\nMOCK_FINAL FOLLOWUP\n")
        orch_json(self.home, ["task", "continue", self.tid, "--prompt-file", followup])
        self.assertEqual(wait_task(self.home, self.tid)["status"], "failed")
        self.prompt.unlink()
        data, _ = orch_json(self.home, self.command)
        self.assertEqual(data["prompt_source"], "reused")
        self.assertEqual(data["prompt_sha256"], hashlib.sha256(followup.read_bytes()).hexdigest())
        self.assertEqual(wait_task(self.home, self.tid)["status"], "failed")
        self.assertEqual(self._task()["prompt_path"], str(followup.resolve()))

    def test_invalid_timeout_precedes_file_creation_and_writes(self):
        for extra in ([], ["--prompt-file", self.prompt]):
            with self.subTest(extra=extra):
                self._assert_cli_rejected("invalid_argument", "--timeout", "not-a-duration", *extra)
        execute_sql(self.home, "UPDATE tasks SET timeout_sec = NULL WHERE id = ?", (self.tid,))
        for default in ("bad", None):
            with self.subTest(default=default):
                report = self._assert_direct_rejected(
                    "invalid_argument", cfg={"timeouts": {"task_sec": default}},
                )
                self.assertIsNone(report["timeout_sec"])

    def test_real_retry_resolves_prompt_inside_transaction_after_rereading_task(self):
        original = retry_ops.get_project
        other = write_file(self.root / "other.md", "changed\n")

        def change_before_begin(conn, project_id):
            project = original(conn, project_id)
            execute_sql(self.home, "UPDATE tasks SET prompt_path = ? WHERE id = ?", (str(other), self.tid))
            return project

        with closing(db.connect(self.home)) as conn:
            trace = []
            conn.set_trace_callback(trace.append)
            with mock.patch("orch.retry_ops.get_project", change_before_begin), \
                    mock.patch("orch.retry_ops.prepare_turn_files") as prepare, \
                    self.assertRaises(OrchError) as raised:
                retry_ops.retry_task(conn, load_config(self.home), self.home, SimpleNamespace(task_id=self.tid))
            self.assertEqual(raised.exception.code, "prompt_changed")
            prepare.assert_not_called()
            self.assertIn("BEGIN IMMEDIATE", trace)
            self.assertEqual(trace[-1], "ROLLBACK")
        self.assertEqual(len(self._turns()), 1)


if __name__ == "__main__":
    unittest.main()
