from __future__ import annotations

import json
from pathlib import Path
import os
from unittest.mock import patch

from orch_flow.review import _review_fields, parse_review_verdict, run_review
from orch_flow_support import TempCase, git_run, make_fake_orch, make_git_repo


class ReviewTests(TempCase):
    def setUp(self):
        super().setUp()
        project = self.root / "project"
        project.mkdir()
        base, _ = make_git_repo(project)
        self.target_commit = git_run(project, "rev-parse", "HEAD")
        self.base_commit = base
        self.project = project

    def _responses(self, *, verdict="PASS", status="done"):
        message = f"REVIEW_VERDICT: {verdict}\nREVIEW_SUMMARY: summary\nREVIEW_BLOCKERS: {'无' if verdict == 'PASS' else 'fix issue'}\nbody\nREVIEW_VERDICT: {verdict}\n"
        return {
            "task status t1": {"ok": True, "task": {"project_id": "p1", "status": status, "branch": "feature", "base_commit": self.base_commit, "worktree_path": str(self.root / "work")}},
            "task status r1": {"ok": True, "task": {"project_id": "p1", "status": "running", "base_commit": self.target_commit}},
            "task result t1": {"ok": True, "result": {"changed_files": ["a.py"], "diff_stat": "a.py | 1", "diff_path": "d.patch", "final_message": "finished"}},
            "project list": {"ok": True, "projects": [{"id": "p1", "path": str(self.project)}]},
            "task submit --project p1 --title 独立只读审查 t1 --agent opencode --task-type review --permission read-only --base-ref feature --timeout 600 --prompt-file": {"ok": True, "task": {"task_id": "r1"}},
            "task wait r1 --timeout 720": {"ok": True, "task": {"status": "done", "final_message": message}},
            "task cleanup r1": {"ok": True},
        }

    def _args(self, **changes):
        values = dict(task_id="t1", agent="opencode", allow=[], allow_file=[], plan="plan.md", spec="spec.md", timeout=600, wait_timeout=720, no_wait=False, keep_worktree=False, report_dir=str(self.root / "reports"))
        values.update(changes)
        return type("Args", (), values)()

    def test_submit_wait_parse_and_cleanup(self):
        responses = self._responses()
        # The fake command key contains the generated prompt path, so use a prefix-aware fixture below.
        responses["task submit --project p1 --title 独立只读审查 t1 --agent opencode --task-type review --permission read-only --base-ref feature --timeout 600 --prompt-file"] = {"ok": True, "task": {"task_id": "r1"}}
        make_fake_orch(self.root, responses)
        log = self.root / "orch.log"
        with patch.dict(os.environ, {"FAKE_ORCH_LOG": str(log)}, clear=False):
            code, output = run_review(self._args())
        self.assertEqual(code, 0)
        self.assertEqual(output["verdict"], "PASS")
        prompt = Path(output["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("只读", prompt)
        self.assertIn("REVIEW_VERDICT", prompt)
        self.assertIn("source_worktree:", prompt)
        self.assertIn(f"project_path: {self.root / 'project'}", prompt)
        self.assertIn("当前审查任务的只读 worktree 已检出目标分支", prompt)
        self.assertTrue(Path(output["report_path"]).is_file())
        meta = json.loads(Path(output["meta_path"]).read_text(encoding="utf-8"))
        self.assertEqual(meta["target_commit"], self.target_commit)
        self.assertEqual(meta["task_id"], "t1")
        self.assertEqual(meta["review_task_id"], "r1")
        self.assertEqual(meta["verdict"], "PASS")
        self.assertEqual(Path(meta["report_path"]), Path(output["report_path"]).resolve())
        commands = log.read_text(encoding="utf-8")
        self.assertIn("--permission\", \"read-only", commands)
        self.assertIn("--base-ref\", \"feature", commands)
        self.assertIn("--task-type\", \"review", commands)
        self.assertIn('"task", "cleanup", "r1"', commands)

    def test_needs_changes_no_wait_and_keep_worktree(self):
        make_fake_orch(self.root, self._responses(verdict="NEEDS_CHANGES"))
        log = self.root / "keep-worktree.log"
        with patch.dict(os.environ, {"FAKE_ORCH_LOG": str(log)}, clear=False):
            code, output = run_review(self._args(keep_worktree=True))
        self.assertEqual(code, 1)
        self.assertEqual(output["verdict"], "NEEDS_CHANGES")
        self.assertNotIn('"task", "cleanup", "r1"', log.read_text(encoding="utf-8"))
        make_fake_orch(self.root, self._responses())
        code, output = run_review(self._args(no_wait=True))
        self.assertEqual(code, 0)
        self.assertEqual(output["verdict"], "SUBMITTED")
        submitted_meta = json.loads(Path(output["meta_path"]).read_text(encoding="utf-8"))
        self.assertEqual(submitted_meta["verdict"], "SUBMITTED")
        self.assertIsNone(submitted_meta["report_path"])

    def test_unknown_verdict_and_bad_source(self):
        responses = self._responses()
        result_path = self.root / "plain-result.md"
        result_path.write_text("plain report", encoding="utf-8")
        responses["task wait r1 --timeout 720"] = {"ok": True, "task": {"status": "done", "final_message": "plain report", "result_path": str(result_path)}}
        make_fake_orch(self.root, responses)
        code, output = run_review(self._args())
        self.assertEqual(code, 1)
        self.assertEqual(output["verdict"], "UNKNOWN")
        self.assertEqual(output["result_path"], str(result_path))
        self.assertEqual(json.loads(Path(output["meta_path"]).read_text(encoding="utf-8"))["verdict"], "UNKNOWN")
        make_fake_orch(self.root, self._responses(status="running"))
        try:
            run_review(self._args())
        except Exception as exc:
            self.assertIn("status=done", str(exc))
        else:
            self.fail("非 done 来源任务应失败")

    def test_timeout_terminal_generates_report_and_cleans_up(self):
        responses = self._responses()
        message = "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: timeout result\nREVIEW_BLOCKERS: 无\n"
        responses["task wait r1 --timeout 720"] = {"ok": True, "task": {"status": "timeout", "final_message": message}}
        make_fake_orch(self.root, responses)
        log = self.root / "orch.log"
        with patch.dict(os.environ, {"FAKE_ORCH_LOG": str(log)}, clear=False):
            code, output = run_review(self._args())
        self.assertEqual(code, 1)
        self.assertEqual(output["verdict"], "UNKNOWN")
        self.assertTrue(Path(output["report_path"]).is_file())
        self.assertIn('"task", "cleanup", "r1"', log.read_text(encoding="utf-8"))

    def test_failed_readonly_violation_with_pass_body_is_unknown_and_cleaned(self):
        responses = self._responses()
        responses["task wait r1 --timeout 720"] = {
            "ok": True,
            "task": {
                "status": "failed",
                "error_code": "readonly_violation",
                "final_message": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: summary\nREVIEW_BLOCKERS: 无\n",
            },
        }
        make_fake_orch(self.root, responses)
        log = self.root / "failed-review.log"
        with patch.dict(os.environ, {"FAKE_ORCH_LOG": str(log)}, clear=False):
            code, output = run_review(self._args())
        self.assertEqual(code, 1)
        self.assertEqual(output["verdict"], "UNKNOWN")
        self.assertTrue(Path(output["report_path"]).is_file())
        self.assertIn("REVIEW_VERDICT: PASS", Path(output["report_path"]).read_text(encoding="utf-8"))
        self.assertIn('"task", "cleanup", "r1"', log.read_text(encoding="utf-8"))

    def test_full_result_path_report_preserves_long_body_and_final_verdict(self):
        result_path = self.root / "full-result.md"
        full_text = "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: full report\nREVIEW_BLOCKERS: 无\n" + ("details\n" * 1200) + "REVIEW_VERDICT: PASS\n"
        result_path.write_text(full_text, encoding="utf-8")
        responses = self._responses()
        responses["task wait r1 --timeout 720"] = {
            "ok": True,
            "task": {"status": "done", "final_message": full_text[:6000], "result_path": str(result_path)},
        }
        make_fake_orch(self.root, responses)
        code, output = run_review(self._args())
        self.assertEqual(code, 0)
        self.assertEqual(Path(output["report_path"]).read_text(encoding="utf-8"), full_text)
        self.assertTrue(Path(output["report_path"]).read_text(encoding="utf-8").rstrip().endswith("REVIEW_VERDICT: PASS"))

    def test_verdict_requires_matching_first_and_last_nonempty_lines(self):
        mismatch = "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: summary\nREVIEW_VERDICT: NEEDS_CHANGES\n"
        single = "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: summary\n"
        example_body = "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: summary\n```text\nREVIEW_VERDICT: NEEDS_CHANGES\n```\nREVIEW_VERDICT: PASS\n"
        self.assertEqual(_review_fields(mismatch)[0], "UNKNOWN")
        self.assertEqual(_review_fields(single)[0], "UNKNOWN")
        self.assertEqual(_review_fields(example_body)[0], "PASS")
        self.assertEqual(parse_review_verdict(example_body), "PASS")

    def test_missing_review_base_commit_falls_back_to_branch_tip(self):
        responses = self._responses()
        responses["task status r1"] = {"ok": True, "task": {"status": "running"}}
        make_fake_orch(self.root, responses)
        code, output = run_review(self._args(no_wait=True))
        self.assertEqual(code, 0)
        meta = json.loads(Path(output["meta_path"]).read_text(encoding="utf-8"))
        self.assertEqual(meta["target_commit"], self.target_commit)

    def test_cleanup_failure_warning_keeps_pass_verdict(self):
        responses = self._responses()
        responses["task cleanup r1"] = {"ok": False, "error": "cleanup unavailable"}
        make_fake_orch(self.root, responses)
        code, output = run_review(self._args())
        self.assertEqual(code, 0)
        self.assertEqual(output["verdict"], "PASS")
        self.assertIn("cleanup 失败", output["warning"])

    def test_project_list_failure_is_returned_as_warning(self):
        responses = self._responses()
        responses["project list"] = {"ok": False, "error": "project list unavailable"}
        make_fake_orch(self.root, responses)
        code, output = run_review(self._args(no_wait=True))
        self.assertEqual(code, 0)
        self.assertTrue(any("project list 获取 project_path 失败" in warning for warning in output["warnings"]))
        prompt = Path(output["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("- project_path: \n", prompt)

    def test_group_verified_uses_integration_branch_and_rejects_stale(self):
        branch = git_run(self.project, "branch", "integration")
        worktree = self.root / "integration-wt"
        git_run(self.project, "worktree", "add", str(worktree), "integration")
        status = {"project_id": "p1", "kind": "group", "status": "verified", "error_code": None, "branch": "integration", "base_commit": self.base_commit, "worktree_path": str(worktree), "worktree_cleaned": 0, "integration_run_id": "run-1", "updated_at": "u"}
        result = {"kind": "group", "input_fingerprint": "fp", "changed_files": ["a.py"]}
        responses = self._responses()
        responses["task status t1"] = [{"ok": True, "task": status}, {"ok": True, "task": dict(status)}]
        responses["task result t1"] = {"ok": True, "result": result}
        responses["task integrate t1"] = {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"}
        responses["task submit --project p1 --title 独立只读审查 t1 --agent opencode --task-type review --permission read-only --base-ref integration --timeout 600 --prompt-file"] = {"ok": True, "task": {"task_id": "r1"}}
        responses["project list"]["projects"][0]["path"] = str(self.project)
        make_fake_orch(self.root, responses)
        code, output = run_review(self._args(no_wait=True))
        self.assertEqual(code, 0)
        meta = json.loads(Path(output["meta_path"]).read_text(encoding="utf-8"))
        self.assertEqual(meta["target_branch"], "integration")
        stale = dict(responses)
        stale["task integrate t1"] = {"ok": False, "error": "integration_stale"}
        make_fake_orch(self.root, stale)
        with self.assertRaises(Exception) as caught:
            run_review(self._args(no_wait=True))
        self.assertIn("group_fingerprint_mismatch", str(caught.exception))

    def test_group_non_verified_is_rejected_without_submitting_review(self):
        responses = self._responses()
        responses["task status t1"]["task"].update({"kind": "group", "status": "needs_integration", "worktree_cleaned": 0})
        responses["task result t1"]["result"].update({"kind": "group", "input_fingerprint": "fp"})
        make_fake_orch(self.root, responses)
        log = self.root / "non-verified-review.log"
        with patch.dict("os.environ", {"FAKE_ORCH_LOG": str(log)}, clear=False):
            with self.assertRaises(Exception) as caught:
                run_review(self._args(no_wait=True))
        self.assertIn("group_not_verified", str(caught.exception))
        self.assertNotIn('"task", "submit"', log.read_text(encoding="utf-8"))

    def test_meta_report_path_is_absolute_for_relative_report_dir(self):
        original_cwd = Path.cwd()
        try:
            os.chdir(self.root)
            make_fake_orch(self.root, self._responses())
            code, output = run_review(self._args(report_dir="relative-reports"))
            self.assertEqual(code, 0)
            meta = json.loads(Path(output["meta_path"]).read_text(encoding="utf-8"))
            expected = (self.root / "relative-reports" / Path(output["report_path"]).name).resolve()
            self.assertEqual(meta["report_path"], str(expected))
            self.assertTrue(Path(meta["report_path"]).is_absolute())
        finally:
            os.chdir(original_cwd)
