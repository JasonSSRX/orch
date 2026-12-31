from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from orch_flow import land
from orch_flow_support import TempCase, git_run


class LandTests(TempCase):
    def _git(self, repo: Path, *args: str) -> str:
        return git_run(repo, *args)

    def _case(self, name: str = "case") -> dict:
        root = self.root / name
        repo = root / "repo"
        repo.mkdir(parents=True)
        self._git(repo, "init", "-q")
        self._git(repo, "config", "user.email", "land@example.invalid")
        self._git(repo, "config", "user.name", "Land Test")
        (repo / "a.py").write_text("base\n", encoding="utf-8")
        self._git(repo, "add", "a.py")
        self._git(repo, "commit", "-qm", "base")
        self._git(repo, "branch", "-M", "main")
        old_head = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "checkout", "-qb", "feature")
        (repo / "a.py").write_text("feature\n", encoding="utf-8")
        self._git(repo, "commit", "-qam", "feature")
        target = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "checkout", "main")
        # The fixture's main repo also stands in for the source worktree. This
        # avoids Git's local-clone transport, which requires a shell process on
        # Windows and is unavailable in the restricted test runner.
        worktree = repo
        reports = root / "reports"
        reports.mkdir()
        accept = root / "accept"
        report = reports / "review_result_t1_stamp.md"
        report.write_text("REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: okay\nREVIEW_BLOCKERS: 无\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
        meta = {
            "version": 1, "task_id": "t1", "review_task_id": "r1", "target_commit": target,
            "target_branch": "feature", "base_ref": old_head, "verdict": "PASS",
            "report_path": str(report), "summary": "okay", "blockers": "无",
        }
        meta_path = reports / "review_meta_t1_stamp.json"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return {"root": root, "repo": repo, "worktree": worktree, "reports": reports, "accept": accept,
                "report": report, "meta_path": meta_path, "meta": meta, "old_head": old_head, "target": target}

    def _args(self, case: dict, **changes):
        values = dict(task_id="t1", allow=["a.py"], allow_file=[], no_scope_check=False,
                      review_report=None, accept_dir=str(case["accept"]), plan="plan.md", gate_timeout=5,
                      apply=False, report_dir=str(case["reports"]))
        values.update(changes)
        return SimpleNamespace(**values)

    def _execute(self, case: dict, *, apply=False, status_updates=None, gate=None, cleanup=None, on_recheck=None, git_spy=None, git_override=None, args_changes=None):
        status_updates = status_updates or []
        status = {"project_id": "p1", "status": "done", "branch": "feature", "base_commit": case["old_head"],
                  "worktree_path": str(case["worktree"]), "title": "land task"}
        result = {"project_id": "p1", "changed_files": ["a.py"], "diff_stat": "a.py | 2"}
        project = {"id": "p1", "name": "Project One", "path": str(case["repo"]), "base_ref": "main", "verify_cmd": "echo gate"}
        calls = []
        status_count = 0

        def orch(command):
            nonlocal status_count
            calls.append(command)
            if command[:2] == ["task", "status"]:
                status_count += 1
                if status_count > 1 and on_recheck:
                    on_recheck(case)
                updated = status_updates[min(status_count - 2, len(status_updates) - 1)] if status_count > 1 and status_updates else status
                return {"ok": True, "task": dict(updated)}
            if command[:2] == ["task", "result"]:
                return {"ok": True, "result": result}
            if command[:2] == ["project", "list"]:
                return {"ok": True, "projects": [project]}
            if command[:2] == ["task", "cleanup"]:
                return cleanup if cleanup is not None else {"ok": True, "cleaned": True}
            raise AssertionError(command)

        original_git = land._git

        def git_call(repo, *command):
            if git_spy is not None:
                git_spy.append(command)
            if git_override is not None:
                return git_override(repo, *command)
            return original_git(repo, *command)

        precheck = {"ok": True, "report_path": str(case["root"] / "precheck.json"), "gate": {"status": "passed"}}
        with patch("orch_flow.land.run_precheck", return_value=(0, precheck)), \
                patch("orch_flow.land.run_orch", side_effect=orch), \
                patch("orch_flow.land._git", side_effect=git_call), \
                patch("orch_flow.land.run_isolated_gate", return_value=gate or {"status": "passed", "gate_exit": 0, "gate_sec": 0.1, "gate_log": "main.log"}):
            code, output = land.run_land(self._args(case, apply=apply, **(args_changes or {})))
        return code, output, calls

    def test_dry_run_checks_without_merge_cleanup_or_accept(self):
        case = self._case("dry")
        before = self._git(case["repo"], "rev-parse", "HEAD")
        git_calls = []
        code, output, orch_calls = self._execute(case, git_spy=git_calls)
        self.assertEqual(code, 0)
        self.assertFalse(output["applied"])
        self.assertTrue(output["would_merge"])
        self.assertEqual(self._git(case["repo"], "rev-parse", "HEAD"), before)
        self.assertFalse(any(call[:2] in (("merge", "--ff-only"), ("reset", "--keep")) for call in git_calls))
        self.assertFalse(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertFalse(case["accept"].exists())
        self.assertTrue(Path(output["report_path"]).is_file())

    def test_precheck_failure_stops_before_review_and_merge(self):
        case = self._case("precheck-fail")
        with patch("orch_flow.land.run_precheck", return_value=(1, {"ok": False, "failures": ["gate"]})), \
                patch("orch_flow.land.run_orch") as orch:
            code, output = land.run_land(self._args(case))
        self.assertEqual(code, 1)
        self.assertEqual(output["stage"], "precheck")
        self.assertEqual(orch.call_count, 0)

    def test_missing_verify_cmd_skipped_gate_reports_task_error(self):
        case = self._case("verify-cmd-missing")
        with patch("orch_flow.land.run_precheck", return_value=(0, {
                "ok": True, "report_path": "pre", "gate": {"status": "skipped_no_verify_cmd"}})), \
                patch("orch_flow.land.run_orch") as orch, \
                patch("orch_flow.land._git") as git:
            code, output = land.run_land(self._args(case, apply=True))
        self.assertEqual(code, 1)
        self.assertIn("verify_cmd_missing", output["error"])
        self.assertEqual(output["failures"][0]["check"], "verify_cmd_missing")
        self.assertTrue(Path(output["report_path"]).is_file())
        report = json.loads(Path(output["report_path"]).read_text(encoding="utf-8"))
        self.assertIn("verify_cmd_missing", report["error"])
        self.assertEqual(report["stage"], "task")
        git.assert_not_called()
        orch.assert_not_called()
        self.assertFalse(case["accept"].exists())

    def test_failed_worktree_gate_reports_gate_error(self):
        case = self._case("gate-failed")
        with patch("orch_flow.land.run_precheck", return_value=(0, {
                "ok": True, "report_path": "pre", "gate": {"status": "failed"}})), \
                patch("orch_flow.land.run_orch") as orch:
            code, output = land.run_land(self._args(case, apply=True))
        self.assertEqual(code, 1)
        self.assertIn("worktree_gate_not_passed", output["error"])
        self.assertTrue(Path(output["report_path"]).is_file())
        orch.assert_not_called()
        self.assertFalse(case["accept"].exists())

    def test_review_evidence_rejections_fail_closed(self):
        for label, edit, remove in (
            ("no-meta", None, True),
            ("needs-changes", lambda case: case["report"].write_text("REVIEW_VERDICT: NEEDS_CHANGES\n", encoding="utf-8"), False),
            ("mismatched-boundaries", lambda case: case["report"].write_text("REVIEW_VERDICT: PASS\nbody\nREVIEW_VERDICT: NEEDS_CHANGES\n", encoding="utf-8"), False),
            ("unknown", lambda case: case["report"].write_text("plain text\n", encoding="utf-8"), False),
            ("task-mismatch", lambda case: case["meta"].update(task_id="other"), False),
            ("report-mismatch", lambda case: case["meta"].update(report_path=str(case["root"] / "other.md")), False),
            ("meta-unknown", lambda case: case["meta"].update(verdict="UNKNOWN"), False),
            ("meta-needs-changes", lambda case: case["meta"].update(verdict="NEEDS_CHANGES"), False),
            ("old-commit", lambda case: case["meta"].update(target_commit=case["old_head"]), False),
            ("no-latest", None, "report"),
        ):
            case = self._case(label)
            if remove is True:
                case["meta_path"].unlink()
            elif remove == "report":
                case["report"].unlink()
            if edit:
                edit(case)
                case["meta_path"].write_text(json.dumps(case["meta"]), encoding="utf-8")
            with self.subTest(label=label):
                code, output, _ = self._execute(case)
                self.assertEqual(code, 1)
                self.assertEqual(output["stage"], "review")
                if label in ("meta-unknown", "meta-needs-changes"):
                    self.assertIn("review_not_pass", output["error"])

    def test_explicit_old_review_report_is_used_over_newer_report(self):
        case = self._case("explicit-old-review")
        latest = case["reports"] / "review_result_t1_newer.md"
        latest.write_text("REVIEW_VERDICT: NEEDS_CHANGES\nbody\nREVIEW_VERDICT: NEEDS_CHANGES\n", encoding="utf-8")
        latest_meta = dict(case["meta"], report_path=str(latest), verdict="NEEDS_CHANGES")
        (case["reports"] / "review_meta_t1_newer.json").write_text(json.dumps(latest_meta), encoding="utf-8")
        os.utime(case["report"], (1, 1))
        os.utime(latest, (2, 2))
        code, output, _ = self._execute(case)
        self.assertEqual(code, 1)
        self.assertEqual(output["review_report"], str(latest))
        self.assertIn("review_not_pass", output["error"])
        code, output, _ = self._execute(case, args_changes={"review_report": str(case["report"])})
        self.assertEqual(code, 0)
        self.assertEqual(output["review_report"], str(case["report"]))

    def test_main_dirty_wrong_branch_and_non_fast_forward_do_not_merge(self):
        for label in ("dirty", "wrong-branch", "non-ff"):
            case = self._case(label)
            if label == "dirty":
                (case["repo"] / "untracked").write_text("dirty", encoding="utf-8")
            elif label == "wrong-branch":
                self._git(case["repo"], "checkout", "feature")
            else:
                self._git(case["repo"], "checkout", "--orphan", "unrelated")
                self._git(case["repo"], "rm", "-rf", ".")
                (case["repo"] / "other.py").write_text("other\n", encoding="utf-8")
                self._git(case["repo"], "add", "other.py")
                self._git(case["repo"], "commit", "-qm", "unrelated")
                unrelated = self._git(case["repo"], "rev-parse", "HEAD")
                self._git(case["repo"], "branch", "-f", "feature", unrelated)
                self._git(case["repo"], "checkout", "main")
                case["meta"]["target_commit"] = unrelated
                case["meta_path"].write_text(json.dumps(case["meta"]), encoding="utf-8")
            calls = []
            code, output, _ = self._execute(case, apply=True, git_spy=calls)
            self.assertEqual(code, 1)
            self.assertFalse(any(call[:1] == ("merge",) for call in calls))
            self.assertFalse(output["applied"])

    def test_apply_ff_only_gate_cleanup_and_accept(self):
        case = self._case("apply")
        calls = []
        code, output, orch_calls = self._execute(case, apply=True, git_spy=calls)
        self.assertEqual(code, 0)
        self.assertTrue(output["applied"])
        self.assertIn(("merge", "--ff-only", case["target"]), calls)
        self.assertEqual(self._git(case["repo"], "rev-parse", "HEAD"), case["target"])
        self.assertTrue(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertTrue(Path(output["accept_path"]).is_file())
        accept = Path(output["accept_path"]).read_text(encoding="utf-8")
        for evidence in (case["target"], output["precheck_report"], output["review_report"], "五项自查", "待人工确认"):
            self.assertIn(evidence, accept)
        self.assertIn("未 push", accept)
        self.assertFalse(any("push" in " ".join(command) for command in orch_calls))

    def test_merge_failure_skips_cleanup_and_accept(self):
        case = self._case("merge-fail")
        original_git = land._git
        calls = []
        orch_calls = []

        def fail_merge(repo, *args):
            calls.append(args)
            if args[:1] == ("merge",):
                return 1, "", "merge refused"
            return original_git(repo, *args)

        def orch_call(command):
            orch_calls.append(command)
            return self._orch_simple(case, command)

        with patch("orch_flow.land.run_precheck", return_value=(0, {"ok": True, "report_path": "pre", "gate": {"status": "passed"}})), \
                patch("orch_flow.land.run_orch", side_effect=orch_call), \
                patch("orch_flow.land._git", side_effect=fail_merge):
            code, output = land.run_land(self._args(case, apply=True))
        self.assertEqual(code, 1)
        self.assertIn("merge_failed", output["error"])
        self.assertTrue(any(command[:1] == ("merge",) for command in calls))
        self.assertFalse(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertFalse(list(case["accept"].glob("accept_*.md")))

    def test_merge_head_mismatch_skips_cleanup_and_accept(self):
        case = self._case("merge-head-mismatch")
        merged = False
        original_git = land._git

        def override(repo, *args):
            nonlocal merged
            if args[:1] == ("merge",):
                merged = True
                return 0, "", ""
            if merged and args == ("rev-parse", "HEAD"):
                return 0, case["old_head"], ""
            return original_git(repo, *args)

        calls = []
        code, output, orch_calls = self._execute(case, apply=True, git_spy=calls, git_override=override)
        self.assertEqual(code, 1)
        self.assertIn("merge_head_mismatch", output["error"])
        self.assertIn(("merge", "--ff-only", case["target"]), calls)
        self.assertFalse(output["applied"])
        self.assertEqual(output["main_gate"]["status"], "not_run")
        self.assertTrue(Path(output["report_path"]).is_file())
        self.assertFalse(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertFalse(list(case["accept"].glob("accept_*.md")))

    def test_main_gate_failure_resets_and_skips_cleanup_accept(self):
        case = self._case("gate-fail")
        calls = []
        code, output, orch_calls = self._execute(case, apply=True, gate={"status": "failed", "gate_exit": 1, "gate_sec": 1, "gate_log": "gate.log"}, git_spy=calls)
        self.assertEqual(code, 1)
        self.assertTrue(output["rolled_back"])
        self.assertEqual(self._git(case["repo"], "rev-parse", "HEAD"), case["old_head"])
        self.assertIn(("reset", "--keep", case["old_head"]), calls)
        self.assertFalse(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertFalse(list(case["accept"].glob("accept_*.md")))

    def test_rollback_failure_reports_manual_recovery(self):
        case = self._case("rollback-fail")
        original_git = land._git

        def failed_reset(repo, *args):
            if args[:2] == ("reset", "--keep"):
                return 1, "", "reset denied"
            return original_git(repo, *args)

        with patch("orch_flow.land.run_precheck", return_value=(0, {"ok": True, "report_path": "pre", "gate": {"status": "passed"}})), \
                patch("orch_flow.land.run_orch", side_effect=lambda cmd: self._orch_simple(case, cmd)), \
                patch("orch_flow.land._git", side_effect=failed_reset), \
                patch("orch_flow.land.run_isolated_gate", return_value={"status": "timeout", "gate_exit": None, "gate_sec": 5, "gate_log": "gate.log"}):
            code, output = land.run_land(self._args(case, apply=True))
        self.assertEqual(code, 1)
        self.assertFalse(output["rolled_back"])
        self.assertEqual(output["rollback_exit"], 1)
        self.assertEqual(output["rollback_head"], case["target"])
        self.assertEqual(output["rollback_stderr"], "reset denied")
        self.assertIn("reset denied", output["rollback_error"])
        self.assertIn(case["target"], output["rollback_error"])
        self.assertTrue(Path(output["report_path"]).is_file())
        self.assertIn("主分支仍含合并提交，需人工处理", output["error"])
        self.assertFalse(list(case["accept"].glob("accept_*.md")))

    def _orch_simple(self, case: dict, command: list[str]) -> dict:
        if command[:2] == ["task", "status"]:
            return {"task": {"project_id": "p1", "status": "done", "branch": "feature", "worktree_path": str(case["worktree"])}}
        if command[:2] == ["task", "result"]:
            return {"result": {"project_id": "p1", "changed_files": ["a.py"]}}
        if command[:2] == ["project", "list"]:
            return {"projects": [{"id": "p1", "name": "Project One", "path": str(case["repo"]), "base_ref": "main", "verify_cmd": "echo gate"}]}
        return {"cleaned": True}

    def test_cleanup_failure_is_warning_and_accept_still_written(self):
        case = self._case("cleanup-fail")
        code, output, _ = self._execute(case, apply=True, cleanup={"ok": True, "cleaned": False, "error": "busy"})
        self.assertEqual(code, 0)
        self.assertTrue(output["ok"])
        self.assertFalse(output["cleanup"]["ok"])
        self.assertTrue(output["warnings"])
        self.assertTrue(Path(output["accept_path"]).is_file())

    def test_apply_race_checks_task_head_tip_and_worktree(self):
        cases = ("task", "head", "tip", "worktree")
        for label in cases:
            case = self._case(f"race-{label}")
            status_updates = []

            def change(current):
                if label == "head":
                    (current["repo"] / "race.txt").write_text("race\n", encoding="utf-8")
                    self._git(current["repo"], "add", "race.txt")
                    self._git(current["repo"], "commit", "-qm", "advance main")
                elif label == "tip":
                    self._git(current["repo"], "checkout", "feature")
                    (current["repo"] / "a.py").write_text("moved\n", encoding="utf-8")
                    self._git(current["repo"], "commit", "-qam", "advance feature")
                    self._git(current["repo"], "checkout", "main")
                elif label == "worktree":
                    (current["source_worktree"] / "dirty.txt").write_text("dirty\n", encoding="utf-8")
            if label == "task":
                status_updates = [{"project_id": "p1", "status": "running", "branch": "feature", "worktree_path": str(case["worktree"])}]
            elif label == "worktree":
                source = case["root"] / "source-worktree"
                source.mkdir()
                self._git(source, "init", "-q")
                self._git(source, "config", "user.email", "source@example.invalid")
                self._git(source, "config", "user.name", "Source Test")
                (source / "source.txt").write_text("clean\n", encoding="utf-8")
                self._git(source, "add", "source.txt")
                self._git(source, "commit", "-qm", "source")
                case["source_worktree"] = source
                status_updates = [{"project_id": "p1", "status": "done", "branch": "feature", "worktree_path": str(source)}]
            calls = []
            code, output, _ = self._execute(case, apply=True, status_updates=status_updates, on_recheck=change if label != "task" else None, git_spy=calls)
            self.assertEqual(code, 1)
            self.assertFalse(any(call[:1] == ("merge",) for call in calls))
            self.assertFalse(output["applied"])
            if label == "worktree":
                self.assertIn("worktree_dirty", output["error"])

    def test_accept_dir_file_fails_before_merge_and_writes_report(self):
        case = self._case("accept-dir-file")
        case["accept"].write_text("existing file", encoding="utf-8")
        calls = []
        code, output, _ = self._execute(case, apply=True, git_spy=calls)
        self.assertEqual(code, 1)
        self.assertIn("accept_write_failed", output["error"])
        self.assertFalse(output["applied"])
        self.assertFalse(any(call[:1] == ("merge",) for call in calls))
        self.assertEqual(self._git(case["repo"], "rev-parse", "HEAD"), case["old_head"])
        self.assertTrue(Path(output["report_path"]).is_file())
        report = json.loads(Path(output["report_path"]).read_text(encoding="utf-8"))
        self.assertIn("accept_write_failed", report["error"])

    def test_accept_dir_failure_after_merge_keeps_applied_state_in_report(self):
        case = self._case("accept-dir-late-failure")
        original_mkdir = Path.mkdir
        accept_mkdir_calls = 0

        def fail_final_accept_mkdir(path, *args, **kwargs):
            nonlocal accept_mkdir_calls
            if path == case["accept"]:
                accept_mkdir_calls += 1
                if accept_mkdir_calls == 2:
                    raise OSError("accept directory disappeared")
            return original_mkdir(path, *args, **kwargs)

        with patch.object(Path, "mkdir", fail_final_accept_mkdir):
            code, output, _ = self._execute(case, apply=True)
        self.assertEqual(code, 1)
        self.assertIn("accept_write_failed", output["error"])
        self.assertTrue(output["applied"])
        self.assertTrue(output["cleanup"]["cleaned"])
        self.assertTrue(Path(output["report_path"]).is_file())
        report = json.loads(Path(output["report_path"]).read_text(encoding="utf-8"))
        self.assertTrue(report["applied"])
        self.assertTrue(report["cleanup"]["cleaned"])

    def test_argument_failures_write_minimal_land_report(self):
        for label, changes in (
            ("allow-missing", {"allow": [], "allow_file": []}),
            ("allow-file-missing", {"allow": [], "allow_file": ["missing-allow.txt"]}),
        ):
            case = self._case(label)
            code, output = land.run_land(self._args(case, **changes))
            with self.subTest(label=label):
                self.assertEqual(code, 2)
                self.assertFalse(output["ok"])
                self.assertIn("error", output)
                self.assertTrue(Path(output["report_path"]).is_file())
                report = json.loads(Path(output["report_path"]).read_text(encoding="utf-8"))
                self.assertFalse(report["ok"])
                self.assertIn("error", report)

    def test_accept_is_exclusive_and_preserves_existing_file(self):
        case = self._case("accept-exists")
        case["accept"].mkdir()
        existing = case["accept"] / "accept_Project-One_t1_collision.md"
        existing.write_text("keep this", encoding="utf-8")
        with patch("orch_flow.land.timestamp", return_value="collision"):
            code, output, _ = self._execute(case, apply=True)
        self.assertEqual(code, 1)
        self.assertIn("accept_exists", output["error"])
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep this")


if __name__ == "__main__":
    import unittest
    unittest.main()
