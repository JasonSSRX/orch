import os
import tempfile
import unittest
import subprocess
from pathlib import Path
from unittest.mock import patch

from orch.inbox_ops import collect_inbox, format_inbox_text, sanitize_inbox_payload
from orch.inbox_ops import CODES


class InboxAggregationTest(unittest.TestCase):
    def _snapshot(self):
        return {
            "projects": [{"id": "p", "kind": "folder", "path": "C:/project"}],
            "tasks": [
                {
                    "id": "failed_task", "project_id": "p", "parent_task_id": None,
                    "kind": "task", "agent_id": "a", "task_type": "edit",
                    "permission": "workspace-write", "status": "failed", "error_code": None,
                    "branch": None, "worktree_path": None, "worktree_cleaned": 0,
                    "created_at": "1", "updated_at": "1",
                },
                {
                    "id": "group_a", "project_id": "p", "parent_task_id": None,
                    "kind": "group", "agent_id": None, "task_type": "edit",
                    "permission": None, "status": "open", "error_code": None,
                    "branch": None, "worktree_path": None, "worktree_cleaned": 0,
                    "created_at": "1", "updated_at": "1",
                },
                {
                    "id": "child_a", "project_id": "p", "parent_task_id": "group_a",
                    "kind": "task", "agent_id": "a", "task_type": "edit",
                    "permission": "workspace-write", "status": "done", "error_code": None,
                    "branch": "main", "worktree_path": "C:/gone", "worktree_cleaned": 0,
                    "created_at": "2", "updated_at": "2",
                },
            ],
            "turns": [{"task_id": "child_a", "turn_no": 1, "status": "done", "finished_at": "2"}],
        }

    def test_group_child_is_integrated_without_review_item(self):
        with tempfile.TemporaryDirectory() as tmp, patch(
            "orch.inbox_ops.snapshot_database", return_value=self._snapshot()
        ):
            payload = collect_inbox(tmp, {"limits": {"global": 3, "default_agent_concurrency": 1}})
        codes = [item["code"] for item in payload["items"]]
        self.assertEqual(codes, ["task_failed", "group_ready_integrate"])
        self.assertEqual(payload["counts"]["review_missing"], 0)

    def test_project_filter_and_text_format(self):
        with tempfile.TemporaryDirectory() as tmp, patch(
            "orch.inbox_ops.snapshot_database", return_value=self._snapshot()
        ):
            payload = collect_inbox(
                tmp, {"limits": {"global": 3, "default_agent_concurrency": 1}}, project="unknown"
            )
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["count"], 0)
        self.assertIn("inbox: 0 item(s)", format_inbox_text(payload))

    def test_sanitize_recomputes_command_and_marks_redacted_path(self):
        secret = "inbox-secret-value"
        old = os.environ.get("INBOX_TOKEN")
        os.environ["INBOX_TOKEN"] = secret
        try:
            payload = {
                "ok": True, "items": [{
                    "code": "task_failed", "task_id": "sk-abcdefgh", "project_id": "p",
                    "kind": "task", "status": "failed", "reason": secret,
                    "evidence": [f"C:/reports/{secret}/result.md"],
                    "next_argv": ["orch", "task", "status", "task_a", "--json"],
                    "next_exec": ["python", "-m", "orch"], "next_cwd": "C:/orch",
                    "next_env": {"ORCH_HOME": f"C:/home/{secret}"},
                    "next_executable": True, "next_requires": [], "next_command": "old",
                }], "count": 1, "counts": {}, "reports_dir": "C:/reports", "project": "sk-abcdefgh",
            }
            clean = sanitize_inbox_payload(payload)
        finally:
            if old is None:
                os.environ.pop("INBOX_TOKEN", None)
            else:
                os.environ["INBOX_TOKEN"] = old
        item = clean["items"][0]
        self.assertEqual(item["next_command"], "orch task status task_a --json")
        self.assertFalse(item["next_executable"])
        self.assertEqual(item["next_requires"], ["redacted_secret"])
        self.assertEqual(item["task_id"], "[REDACTED]")

    def test_counts_have_exactly_ten_codes_and_invalid_reviews_use_missing(self):
        task = self._snapshot()["tasks"][0].copy()
        task.update({
            "id": "review_task", "status": "done", "error_code": None,
            "branch": "main", "worktree_path": tempfile.gettempdir(),
            "worktree_cleaned": 0, "permission": "workspace-write",
        })
        snap = self._snapshot()
        snap["tasks"] = [task]
        snap["projects"] = [{"id": "p", "kind": "folder", "path": tempfile.gettempdir()}]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "orch.inbox_ops.snapshot_database", return_value=snap
        ), patch(
            "orch.inbox_ops.find_latest_candidate", return_value=((None, None), True, "review_evidence_invalid")
        ):
            payload = collect_inbox(tmp, {"limits": {}} , reports_dir=tmp)
        self.assertEqual(tuple(payload["counts"]), CODES)
        self.assertEqual(len(payload["counts"]), 10)
        self.assertEqual(payload["items"][0]["code"], "review_missing")
        self.assertEqual(payload["items"][0]["reason"], "review_evidence_invalid")

    def test_capacity_uses_configured_and_default_limits(self):
        task = self._snapshot()["tasks"][0].copy()
        task.update({"id": "queued", "status": "queued", "error_code": None, "agent_id": "agent-x"})
        snap = self._snapshot()
        snap["tasks"] = [task] + [dict(task, id="running", status="running")]
        snap["turns"] = [{"task_id": "queued", "turn_no": 1, "status": "queued", "finished_at": None}]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "orch.inbox_ops.snapshot_database", return_value=snap
        ):
            payload = collect_inbox(tmp, {"limits": {"global": 99, "default_agent_concurrency": 9}})
        self.assertEqual(payload["items"], [])
        with tempfile.TemporaryDirectory() as tmp, patch(
            "orch.inbox_ops.snapshot_database", return_value=snap
        ):
            payload = collect_inbox(tmp, {"limits": {"global": 1, "default_agent_concurrency": 9}})
        self.assertEqual(payload["items"][0]["code"], "queued_capacity_blocked")
        self.assertEqual(payload["items"][0]["reason"], "global_limit=1/1")

    def test_non_land_items_are_always_executable(self):
        snap = self._snapshot()
        with tempfile.TemporaryDirectory() as tmp, patch(
            "orch.inbox_ops.snapshot_database", return_value=snap
        ):
            payload = collect_inbox(tmp, {"limits": {}})
        for item in payload["items"]:
            self.assertTrue(item["next_executable"])
            self.assertEqual(item["next_requires"], [])

    def test_text_output_has_no_blank_item_separator(self):
        payload = {
            "items": [{
                "code": "task_failed", "task_id": "a", "kind": "task", "status": "failed",
                "reason": "failed", "evidence": [], "next_command": "orch task status a --json",
                "next_executable": True, "next_requires": [],
            }],
        }
        self.assertEqual(
            format_inbox_text(payload),
            "[task_failed] task_id=a kind=task status=failed reason=failed\n"
            "  evidence: -\n  next: orch task status a --json\n"
            "inbox: 1 item(s)",
        )

    def _review_snapshot(self, root, *, task_id="review_task", permission="workspace-write",
                         kind="git", branch="main", worktree=None, parent=None, status="done"):
        worktree = worktree or root
        task = {
            "id": task_id, "project_id": "p", "parent_task_id": parent,
            "kind": "task", "agent_id": "agent", "task_type": "edit",
            "permission": permission, "status": status, "error_code": None,
            "branch": branch, "worktree_path": str(worktree), "worktree_cleaned": 0,
            "created_at": "1", "updated_at": "2026-12-30T11:00:00+00:00",
        }
        return {
            "projects": [{"id": "p", "kind": kind, "path": str(root)}],
            "tasks": [task], "turns": [],
        }

    def test_review_state_matrix_and_group_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                ("branch_missing", None, root, "review_stale"),
                ("worktree_missing", "main", root / "gone", "review_stale"),
            ]
            for reason, branch, worktree, code in cases:
                snap = self._review_snapshot(root, branch=branch, worktree=worktree)
                with patch("orch.inbox_ops.snapshot_database", return_value=snap):
                    payload = collect_inbox(root, {"limits": {}}, reports_dir=root)
                self.assertEqual([(item["code"], item["reason"]) for item in payload["items"]], [(code, reason)])
                self.assertEqual(payload["items"][0]["evidence"], [])
            group = dict(self._snapshot()["tasks"][1], status="failed", error_code="group_error")
            snap = {"projects": self._snapshot()["projects"], "tasks": [group], "turns": []}
            with patch("orch.inbox_ops.snapshot_database", return_value=snap):
                payload = collect_inbox(root, {"limits": {}}, reports_dir=root)
            self.assertEqual(payload["items"][0]["code"], "group_failed")
            self.assertEqual(payload["items"][0]["reason"], "group_error")

    def test_read_only_and_folder_tasks_skip_review_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [
                self._review_snapshot(root, permission="read-only")["tasks"][0],
                self._review_snapshot(root, kind="folder")["tasks"][0],
                self._review_snapshot(root, task_id="research", permission="read-only")["tasks"][0],
            ]
            snap = {"projects": [{"id": "p", "kind": "git", "path": str(root)}], "tasks": rows, "turns": []}
            with patch("orch.inbox_ops.snapshot_database", return_value=snap), patch(
                "orch.inbox_ops.find_latest_candidate", return_value=(None, True, None)
            ) as find_candidate:
                payload = collect_inbox(root, {"limits": {}}, reports_dir=root)
            self.assertEqual(len(payload["items"]), 1)
            self.assertEqual(payload["items"][0]["reason"], "review_report_missing")
            find_candidate.assert_called_once()

    def test_review_candidate_states_and_land_next_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "report.md"
            meta = root / "meta.json"
            report.write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
            meta.write_text("{}", encoding="utf-8")
            pair = (report, meta)
            snap = self._review_snapshot(root)
            with patch("orch.inbox_ops.snapshot_database", return_value=snap), patch(
                "orch.inbox_ops.find_latest_candidate", return_value=(pair, True, None)
            ), patch("orch.inbox_ops.validate_candidate", return_value=("ready", "review_pass_ready_for_land_preflight", "PASS")):
                payload = collect_inbox(root, {"limits": {}}, reports_dir=root)
            item = payload["items"][0]
            self.assertEqual(item["code"], "task_ready_land")
            self.assertFalse(item["next_executable"])
            self.assertEqual(item["next_requires"], ["allow_file"])
            self.assertIn("<allow-file>", item["next_argv"])
            self.assertEqual(item["next_command"], subprocess.list2cmdline(item["next_argv"]))
            self.assertEqual(item["next_exec"], [__import__("sys").executable, "-X", "utf8", "-m", "orch_flow", *item["next_argv"][1:]])
            allow = root / "allow.txt"
            allow.write_text("allow", encoding="utf-8")
            with patch("orch.inbox_ops.snapshot_database", return_value=snap), patch(
                "orch.inbox_ops.find_latest_candidate", return_value=(pair, True, None)
            ), patch("orch.inbox_ops.validate_candidate", return_value=("ready", "review_pass_ready_for_land_preflight", "PASS")):
                payload = collect_inbox(root, {"limits": {}}, reports_dir=root, allow_file=str(allow.resolve()))
            item = payload["items"][0]
            self.assertTrue(item["next_executable"])
            self.assertEqual(item["next_requires"], [])
            self.assertEqual(item["next_argv"][item["next_argv"].index("--allow-file") + 1], str(allow.resolve()))

    def test_capacity_agent_limit_and_global_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queued = self._review_snapshot(root, task_id="queued")["tasks"][0]
            queued.update({"status": "queued", "permission": "read-only"})
            running_a = dict(queued, id="run_a", status="running")
            running_b = dict(queued, id="run_b", status="running", agent_id="other")
            snap = {"projects": [{"id": "p", "kind": "folder", "path": str(root)}],
                    "tasks": [queued, running_a, running_b],
                    "turns": [{"task_id": "queued", "turn_no": 1, "status": "queued"}]}
            with patch("orch.inbox_ops.snapshot_database", return_value=snap):
                payload = collect_inbox(root, {"limits": {"global": 99, "default_agent_concurrency": 1, "agent": 1}})
            self.assertEqual(payload["items"][0]["reason"], "agent_limit=agent:1/1")
            with patch("orch.inbox_ops.snapshot_database", return_value=snap):
                payload = collect_inbox(root, {"limits": {"global": 2, "default_agent_concurrency": 99}})
            self.assertEqual(payload["items"][0]["reason"], "global_limit=2/2")


if __name__ == "__main__":
    unittest.main()
