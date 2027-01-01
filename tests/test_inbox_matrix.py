import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orch.inbox_ops import CODES, collect_inbox, sanitize_inbox_payload


class InboxMatrixTest(unittest.TestCase):
    def task(self, ident, **changes):
        row = {
            "id": ident, "project_id": "p", "parent_task_id": None,
            "kind": "task", "agent_id": "agent", "task_type": "edit",
            "permission": "workspace-write", "status": "failed", "error_code": None,
            "branch": None, "worktree_path": None, "worktree_cleaned": 0,
            "created_at": "2026-12-30T10:00:00+00:00",
            "updated_at": "2026-12-30T10:00:00+00:00",
        }
        row.update(changes)
        return row

    def collect(self, rows, turns=(), projects=(), **kwargs):
        snapshot = {"tasks": rows, "turns": list(turns), "projects": list(projects)}
        with tempfile.TemporaryDirectory() as tmp, patch(
            "orch.inbox_ops.snapshot_database", return_value=snapshot,
        ):
            return collect_inbox(tmp, kwargs.pop("cfg", {"limits": {"global": 1, "default_agent_concurrency": 1}}), **kwargs)

    def test_all_codes_sort_and_project_counts(self):
        rows = [
            self.task("z-fail", status="failed"), self.task("timeout", status="timeout"),
            self.task("q", status="queued"), self.task("running", status="running"),
            self.task("review", status="done"),
            self.task("land", status="done"), self.task("needs", status="done"),
            self.task("stale", status="done"), self.task("missing", status="done"),
            self.task("grp-f", kind="group", status="failed"),
            self.task("grp-n", kind="group", status="needs_integration"),
            self.task("other-fail", project_id="other", status="failed"),
        ]
        turns = [{"task_id": "q", "turn_no": 1, "status": "queued"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = {"id": "p", "kind": "git", "path": str(root)}
            (root / "r.md").write_text("report", encoding="utf-8")
            (root / "m.json").write_text("{}", encoding="utf-8")
            for row in rows:
                if row["id"] in {"review", "land", "needs", "stale", "missing"}:
                    row.update(branch="main", worktree_path=str(root))
            rows.extend([
                self.task("group", kind="group", status="open", permission=None),
                self.task("group-child", parent_task_id="group", status="done", permission="read-only"),
            ])
            canned = {"review": "needs_changes", "land": "ready", "needs": "needs_changes", "stale": "stale", "missing": "missing"}
            def candidate(_reports_dir, task_id):
                mode = canned[task_id]
                pair = (root / "r.md", root / "m.json") if mode != "missing" else None
                return pair, True, "review_report_missing" if mode == "missing" else None
            def validate(task, *_args):
                mode = canned[task["id"]]
                return ({"needs_changes": "needs_changes", "ready": "ready", "stale": "stale"}.get(mode, "invalid"),
                        {"needs_changes": "review_verdict_needs_changes", "ready": "review_pass_ready_for_land_preflight", "stale": "branch_tip_unverifiable"}.get(mode, "review_evidence_invalid"), "PASS")
            with patch("orch.inbox_ops.snapshot_database", return_value={"tasks": rows, "turns": turns, "projects": [project]}), \
                 patch("orch.inbox_ops.find_latest_candidate", side_effect=candidate), \
                 patch("orch.inbox_ops.validate_candidate", side_effect=validate):
                payload = collect_inbox(root, {"limits": {"global": 1, "default_agent_concurrency": 1}}, reports_dir=root)
            self.assertEqual(set(item["code"] for item in payload["items"]), set(CODES))
            self.assertEqual(payload["counts"]["review_needs_changes"], 2)
            needs = next(item for item in payload["items"] if item["task_id"] == "needs")
            self.assertEqual(needs["next_argv"][1:3], ["task", "result"])
            self.assertEqual(needs["evidence"], [str(root / "r.md"), str(root / "m.json")])
            ordered = [(CODES.index(i["code"]), i["task_id"]) for i in payload["items"]]
            self.assertEqual(ordered, sorted(ordered))
            with patch("orch.inbox_ops.snapshot_database", return_value={"tasks": rows, "turns": turns, "projects": [project]}), \
                 patch("orch.inbox_ops.find_latest_candidate", side_effect=candidate), \
                 patch("orch.inbox_ops.validate_candidate", side_effect=validate):
                filtered = collect_inbox(root, {"limits": {}}, project="missing", reports_dir=root)
            self.assertEqual(filtered["items"], [])
            self.assertEqual(tuple(filtered["counts"]), CODES)
            with patch("orch.inbox_ops.snapshot_database", return_value={"tasks": rows, "turns": turns, "projects": [project]}), \
                 patch("orch.inbox_ops.find_latest_candidate", side_effect=candidate), \
                 patch("orch.inbox_ops.validate_candidate", side_effect=validate):
                filtered = collect_inbox(root, {"limits": {}}, project="p", reports_dir=root)
            self.assertNotIn("other-fail", [item["task_id"] for item in filtered["items"]])
            self.assertEqual(sum(filtered["counts"].values()), filtered["count"])

    def test_group_rules_child_failures_and_evidence_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / "runs" / "g").mkdir(parents=True)
            (home / "runs" / "g" / "turn_2").mkdir()
            (home / "runs" / "g" / "turn_2" / "result.md").write_text("two", encoding="utf-8")
            (home / "runs" / "c2" / "turn_2").mkdir(parents=True)
            (home / "runs" / "c2" / "turn_2" / "result.md").write_text("child", encoding="utf-8")
            group = self.task("g", kind="group", status="open", permission=None)
            children = [
                self.task("c2", parent_task_id="g", status="done", permission="read-only", created_at="2"),
                self.task("cf", parent_task_id="g", status="failed", error_code="bad"),
                self.task("ct", parent_task_id="g", status="timeout"),
                self.task("cq", parent_task_id="g", status="queued"),
                self.task("cr", parent_task_id="g", status="running"),
            ]
            turns = [{"task_id": "c2", "turn_no": 2, "finished_at": "2"}, {"task_id": "c2", "turn_no": "bad"}, {"task_id": "cq", "status": "queued"}]
            snap = {"tasks": [group, *children], "turns": turns, "projects": []}
            with patch("orch.inbox_ops.snapshot_database", return_value=snap):
                payload = collect_inbox(home, {"limits": {}}, reports_dir=root)
            codes = [(item["task_id"], item["code"]) for item in payload["items"]]
            self.assertIn(("cf", "task_failed"), codes)
            self.assertIn(("ct", "task_timeout"), codes)
            self.assertIn(("cq", "queued_capacity_blocked"), codes)
            self.assertFalse(any(item["code"] == "group_ready_integrate" for item in payload["items"]))
            self.assertNotIn(("c2", "group_ready_integrate"), codes)
            self.assertFalse(any(code.startswith("review_") or code == "task_ready_land" for _, code in codes))
            snap["tasks"] = [group, children[0]]
            with patch("orch.inbox_ops.snapshot_database", return_value=snap):
                payload = collect_inbox(home, {"limits": {}}, reports_dir=root)
            item = next(item for item in payload["items"] if item["code"] == "group_ready_integrate")
            self.assertEqual(item["evidence"], [str(home / "runs" / "c2" / "turn_2" / "result.md")])
            self.assertEqual([item["code"] for item in payload["items"]], ["group_ready_integrate"])

    def test_group_evidence_order_missing_turn_and_verified_child_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            for task_id, turn_no, body in (
                ("a", 1, "a-old"), ("a", 2, "a-new"), ("b", 1, "b"), ("z", 2, "z"),
            ):
                path = home / "runs" / task_id / f"turn_{turn_no}" / "result.md"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            group = self.task("group", kind="group", status="open")
            children = [
                self.task("z", parent_task_id="group", status="done", created_at="2026-01-02", permission="read-only"),
                self.task("a", parent_task_id="group", status="done", created_at="2026-01-01", permission="workspace-write"),
                self.task("b", parent_task_id="group", status="done", created_at="2026-01-01", permission="workspace-write"),
                self.task("no-turn", parent_task_id="group", status="done", created_at="2026-01-03", permission="read-only"),
            ]
            turns = [
                {"task_id": "z", "turn_no": 2, "finished_at": "2"},
                {"task_id": "a", "turn_no": 1, "finished_at": "1"},
                {"task_id": "a", "turn_no": 2, "finished_at": "2"},
                {"task_id": "b", "turn_no": 1, "finished_at": "1"},
            ]
            with patch("orch.inbox_ops.snapshot_database", return_value={"tasks": [group, *children], "turns": turns, "projects": []}):
                payload = collect_inbox(home, {"limits": {}}, reports_dir=home)
            ready = [item for item in payload["items"] if item["code"] == "group_ready_integrate"]
            self.assertEqual(len(ready), 1)
            self.assertEqual(ready[0]["evidence"], [
                str(home / "runs" / "a" / "turn_2" / "result.md"),
                str(home / "runs" / "b" / "turn_1" / "result.md"),
                str(home / "runs" / "z" / "turn_2" / "result.md"),
            ])
            self.assertFalse(any(item["code"].startswith("review_") or item["code"] == "task_ready_land" for item in payload["items"]))
            self.assertEqual([item["code"] for item in payload["items"]], ["group_ready_integrate"])
            group["status"] = "verified"
            with patch("orch.inbox_ops.snapshot_database", return_value={"tasks": [group, *children], "turns": turns, "projects": []}):
                payload = collect_inbox(home, {"limits": {}}, reports_dir=home)
            self.assertEqual(payload["items"], [])

    def test_real_needs_changes_report_flows_through_collect(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = self.task("needs", status="done", branch="main", worktree_path=str(root))
            task["project_id"] = "p"
            stamp = "20261230_123456_123456_ab12cd34"
            report = root / f"review_result_needs_{stamp}.md"
            meta = root / f"review_meta_needs_{stamp}.json"
            report.write_text("REVIEW_VERDICT: NEEDS_CHANGES\n", encoding="utf-8")
            meta.write_text(json.dumps({"task_id": "needs", "report_path": str(report), "verdict": "NEEDS_CHANGES",
                                        "target_commit": "a" * 40, "target_branch": "main",
                                        "reviewed_at": "2026-12-30T12:00:00+00:00"}), encoding="utf-8")
            snap = {"tasks": [task], "turns": [], "projects": [{"id": "p", "kind": "git", "path": str(root)}]}
            with patch("orch.inbox_ops.snapshot_database", return_value=snap):
                payload = collect_inbox(root, {"limits": {}}, reports_dir=root)
            item = next(item for item in payload["items"] if item["task_id"] == "needs")
            self.assertEqual(item["code"], "review_needs_changes")
            self.assertEqual(item["next_argv"][1:3], ["task", "result"])
            self.assertEqual(item["evidence"], [str(report.resolve()), str(meta.resolve())])

    def test_review_eligibility_and_capacity_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = {"id": "p", "kind": "git", "path": str(root)}
            rows = [
                self.task("folder-ro", permission="read-only", status="done"),
                self.task("git-ro", permission="read-only", status="done"),
                self.task("folder", permission="workspace-write", status="done", branch=None),
                self.task("full-research", permission="full-access", task_type="research", status="done", branch="main", worktree_path=str(root)),
                self.task("review-write", permission="workspace-write", task_type="review", status="done", branch="main", worktree_path=str(root)),
                self.task("cleaned", status="done", worktree_cleaned=1),
                self.task("open", status="open"),
            ]
            with patch("orch.inbox_ops.find_latest_candidate", return_value=(None, True, None)) as find:
                payload = self.collect(rows, projects=[project], reports_dir=root)
            self.assertEqual([item["task_id"] for item in payload["items"]], ["folder", "full-research", "review-write"])
            self.assertEqual(payload["items"][0]["reason"], "branch_missing")
            self.assertEqual(find.call_count, 2)
            queued = self.task("q", status="queued", permission="read-only")
            running = self.task("running", status="running", project_id="other")
            result = self.collect([queued, running], [{"task_id": "q", "status": "queued"}], cfg={"limits": {"global": 1, "default_agent_concurrency": 9}})
            self.assertEqual(result["items"][0]["reason"], "global_limit=1/1")
            missing = self.collect([queued], [], cfg={"limits": {"global": 1, "default_agent_concurrency": 1}})
            self.assertEqual(missing["items"], [])

    def test_default_global_limit_and_nonqueued_status(self):
        queued = self.task("queued", status="queued")
        running = [self.task(f"r{i}", status="running", project_id=f"p{i}") for i in range(3)]
        payload = self.collect([queued, *running], [{"task_id": "queued", "status": "queued"}], cfg={})
        self.assertEqual(payload["items"][0]["reason"], "global_limit=3/3")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_turn = self.collect([self.task("open", status="open"), *running], [], cfg={})
            self.assertEqual(no_turn["items"], [])
            nonqueued = self.collect([self.task("active", status="running"), *running],
                                     [{"task_id": "active", "status": "queued"}], cfg={})
            self.assertEqual(nonqueued["items"], [])

    def test_redaction_path_order_project_and_command_rebuild(self):
        secret = "secret with ' quote"
        old = os.environ.get("INBOX_PASSWORD")
        os.environ["INBOX_PASSWORD"] = secret
        try:
            item = {
                "code": "task_ready_land", "task_id": "Bearer " + secret, "project_id": "p",
                "kind": "task", "status": "done", "reason": secret,
                "evidence": ["C:/sk-abc/" + secret],
                "next_argv": ["orch-flow", "land", "a", "--allow-file", "C:/" + secret],
                "next_exec": [], "next_cwd": "C:/" + secret,
                "next_env": {"ORCH_HOME": "C:/" + secret}, "next_command": "old",
                "next_executable": True, "next_requires": ["allow_file"],
            }
            payload = sanitize_inbox_payload({"ok": True, "items": [item], "count": 1,
                                               "counts": {}, "reports_dir": "C:/" + secret,
                                               "project": secret})
        finally:
            if old is None:
                os.environ.pop("INBOX_PASSWORD", None)
            else:
                os.environ["INBOX_PASSWORD"] = old
        clean = payload["items"][0]
        self.assertEqual(payload["reports_dir"], "C:/[REDACTED]")
        self.assertEqual(payload["project"], "[REDACTED]")
        self.assertIn("sk-abc", clean["evidence"][0])
        self.assertEqual(clean["next_requires"], ["allow_file", "redacted_secret"])
        self.assertEqual(clean["next_command"], __import__("subprocess").list2cmdline(clean["next_argv"]))
        self.assertFalse(clean["next_executable"])

    def test_path_punctuation_and_percent_limit_are_preserved_and_documented(self):
        value = "C:/path with spaces/$cash/%VAR%/sk-abcdefgh"
        payload = sanitize_inbox_payload({
            "items": [{
                "code": "task_failed", "task_id": "t", "project_id": "p", "kind": "task",
                "status": "failed", "reason": "failed", "evidence": [value],
                "next_argv": ["orch", "task", "status", value, "--json"],
                "next_exec": [], "next_cwd": value, "next_env": {},
                "next_command": "old", "next_executable": True, "next_requires": [],
            }],
        })
        item = payload["items"][0]
        self.assertEqual(item["evidence"], [value])
        self.assertEqual(item["next_argv"][3], value)
        self.assertEqual(item["next_command"], __import__("subprocess").list2cmdline(item["next_argv"]))
        readme = Path(__file__).resolve().parents[1] / "README.md"
        documentation = readme.read_text(encoding="utf-8")
        self.assertIn("%VAR%", documentation)
        self.assertIn("不承诺", documentation)


if __name__ == "__main__":
    unittest.main()
