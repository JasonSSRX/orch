from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orch_flow import land
from orch_flow.common import annotate_gate_evidence, group_evidence_error
from orch_flow_support import TempCase, git_run


class LandSelfGuardTests(TempCase):
    def _case(self, name: str = "case") -> dict:
        root = self.root / name
        repo = root / "repo"
        repo.mkdir(parents=True)
        git_run(repo, "init", "-q")
        git_run(repo, "config", "user.email", "land-selfguard@example.invalid")
        git_run(repo, "config", "user.name", "Land Selfguard Test")
        (repo / "a.py").write_text("base\n", encoding="utf-8")
        git_run(repo, "add", "a.py")
        git_run(repo, "commit", "-qm", "base")
        git_run(repo, "branch", "-M", "main")
        old_head = git_run(repo, "rev-parse", "HEAD")
        git_run(repo, "checkout", "-qb", "feature")
        (repo / "a.py").write_text("feature\n", encoding="utf-8")
        git_run(repo, "commit", "-qam", "feature")
        target = git_run(repo, "rev-parse", "HEAD")
        git_run(repo, "checkout", "main")
        reports = root / "reports"
        reports.mkdir()
        accept = root / "accept"
        review = reports / "review_result_t1_stamp.md"
        review.write_text("REVIEW_VERDICT: PASS\nsummary\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
        meta = {
            "task_id": "t1", "review_task_id": "r1", "target_commit": target,
            "target_branch": "feature", "verdict": "PASS", "report_path": str(review),
        }
        (reports / "review_meta_t1_stamp.json").write_text(json.dumps(meta), encoding="utf-8")
        return {
            "root": root, "repo": repo, "worktree": repo, "reports": reports,
            "accept": accept, "old_head": old_head, "target": target,
        }

    def _args(self, case: dict, apply: bool = False, **changes) -> SimpleNamespace:
        values = dict(
            task_id="t1", allow=["a.py"], allow_file=[], no_scope_check=False,
            review_report=None, accept_dir=str(case["accept"]), plan="plan.md",
            gate_timeout=5, apply=apply, report_dir=str(case["reports"]), precheck_report=None,
        )
        values.update(changes)
        return SimpleNamespace(**values)

    def _group_case(self, name: str) -> dict:
        case = self._case(name)
        case["feature_target"] = case["target"]
        git_run(case["repo"], "branch", "integration", case["old_head"])
        integration_wt = case["root"] / "integration-wt"
        git_run(case["repo"], "worktree", "add", str(integration_wt), "integration")
        (integration_wt / "a.py").write_text("integration\n", encoding="utf-8")
        git_run(integration_wt, "commit", "-qam", "integration")
        case["worktree"] = integration_wt
        case["target"] = git_run(case["repo"], "rev-parse", "integration")
        meta_path = case["reports"] / "review_meta_t1_stamp.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.update(target_branch="integration", target_commit=case["target"])
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return case

    def _run(self, case: dict, *, apply: bool, code_root: Path | None = None, cleanup_exc: Exception | None = None, gate_result: dict | None = None, precheck_report: Path | None = None):
        status = {
            "project_id": "p1", "status": "done", "branch": "feature",
            "worktree_path": str(case["worktree"]), "title": "land task",
        }
        result = {"project_id": "p1", "changed_files": ["a.py"], "diff_stat": "a.py | 2"}
        project = {
            "id": "p1", "name": "Project One", "path": str(case["repo"]),
            "base_ref": "main", "verify_cmd": "echo gate",
        }
        orch_calls = []
        gate_calls = []

        def orch(command):
            orch_calls.append(command)
            if command[:2] == ["task", "status"]:
                return {"task": dict(status)}
            if command[:2] == ["task", "result"]:
                return {"result": result}
            if command[:2] == ["project", "list"]:
                return {"projects": [project]}
            if command[:2] == ["task", "cleanup"]:
                if cleanup_exc is not None:
                    raise cleanup_exc
                return {"cleaned": True}
            raise AssertionError(command)

        report_path = precheck_report or case["root"] / "pre.json"
        precheck = {"ok": True, "report_path": str(report_path), "gate": {"status": "passed"}}
        gate = gate_result or {"status": "passed", "gate_exit": 0, "gate_sec": 0.1, "gate_log": "main.log"}
        def run_gate(*args, **kwargs):
            gate_calls.append((args, kwargs))
            return gate

        patches = [
            patch("orch_flow.land.run_precheck", return_value=(0, precheck)),
            patch("orch_flow.land.run_orch", side_effect=orch),
            patch("orch_flow.land.run_isolated_gate", side_effect=run_gate),
        ]
        if code_root is not None:
            patches.append(patch("orch_flow.land._current_code_root", return_value=code_root))
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            code, output = land.run_land(self._args(case, apply=apply, precheck_report=str(precheck_report) if precheck_report else None))
        return code, output, orch_calls, gate_calls

    def _gate_report(self, case: dict) -> Path:
        log = case["root"] / "worktree-gate.log"
        log.write_text("passed\n", encoding="utf-8")
        gate = annotate_gate_evidence({
            "status": "passed", "gate_exit": 0, "gate_sec": 0.25, "isolated": True,
            "cleanup_error": None, "setup_status": "skipped", "gate_log": str(log),
        }, task_id="t1", project_id="p1", repo_root=case["repo"], target_commit=case["target"],
            verify_cmd="echo gate", setup_cmd="")
        path = case["root"] / "pre.json"
        path.write_text(json.dumps({
            "ok": True, "task_id": "t1", "target_commit": case["target"], "isolated": True,
            "cleanup_error": None, "setup_status": "skipped", "gate": gate,
        }), encoding="utf-8")
        return path

    def test_current_code_root_uses_imported_land_path(self):
        self.assertEqual(land._current_code_root(), Path(land.__file__).resolve().parents[1])

    def test_self_worktree_path_comparison_and_fail_open_fallback(self):
        root = Path(land.__file__).resolve().parents[1]
        variant = root / "subdir" / ".."
        self.assertTrue(land._is_self_worktree(variant))
        self.assertFalse(land._is_self_worktree(root.parent / "different-worktree"))
        with patch.object(land.Path, "resolve", side_effect=OSError("resolve unavailable")):
            self.assertTrue(land._is_self_worktree(root))
        with patch.object(land.Path, "resolve", side_effect=RuntimeError("resolve loop")):
            self.assertTrue(land._is_self_worktree(root))
        with patch.object(land.Path, "resolve", side_effect=OSError("resolve unavailable")), \
                patch.object(land.os.path, "realpath", side_effect=OSError("realpath unavailable")):
            self.assertFalse(land._is_self_worktree(root))
        with patch.object(land.Path, "resolve", side_effect=RuntimeError("resolve loop")), \
                patch.object(land.os.path, "realpath", side_effect=RuntimeError("realpath loop")):
            self.assertFalse(land._is_self_worktree(root))

    def test_self_worktree_skips_cleanup_and_writes_warning_evidence(self):
        case = self._case("self")
        code, output, orch_calls, gate_calls = self._run(case, apply=True, code_root=case["worktree"])
        warning = output["cleanup"]["warning"]
        self.assertEqual(code, 0)
        self.assertTrue(output["applied"])
        self.assertEqual(git_run(case["repo"], "rev-parse", "HEAD"), case["target"])
        self.assertFalse(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertEqual(output["cleanup"], {
            "ok": False, "cleaned": False, "skipped": True, "reason": "self_worktree", "warning": warning,
        })
        self.assertIn("orch task cleanup", warning)
        self.assertIn("t1", warning)
        self.assertEqual(len(gate_calls), 1)
        self.assertEqual(output["failures"], [])
        self.assertIsNone(output["error"])
        self.assertTrue(output["warnings"])
        self.assertEqual(output["stage"], "completed")
        accept = Path(output["accept_path"]).read_text(encoding="utf-8")
        self.assertIn(warning, accept)
        self.assertIn("skipped=True", accept)
        self.assertIn("reason=self_worktree", accept)
        report = json.loads(Path(output["report_path"]).read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        self.assertTrue(report["warnings"])

    def test_normal_apply_runs_cleanup_with_explicit_fields(self):
        case = self._case("normal")
        code, output, orch_calls, _ = self._run(case, apply=True, code_root=case["root"] / "other")
        cleanup_calls = [command for command in orch_calls if command[:2] == ["task", "cleanup"]]
        self.assertEqual(code, 0)
        self.assertEqual(len(cleanup_calls), 1)
        self.assertTrue(output["cleanup"]["cleaned"])
        self.assertFalse(output["cleanup"]["skipped"])
        self.assertIsNone(output["cleanup"]["reason"])
        self.assertTrue(Path(output["accept_path"]).is_file())

    def test_apply_reuses_valid_precheck_gate_evidence(self):
        case = self._case("reuse")
        evidence = self._gate_report(case)
        code, output, orch_calls, gate_calls = self._run(
            case, apply=True, code_root=case["root"] / "other", precheck_report=evidence,
        )
        self.assertEqual(code, 0)
        self.assertTrue(output["main_gate"]["reused"])
        self.assertFalse(output["main_gate"]["executed"])
        self.assertEqual(output["main_gate"]["reused_from"], str(evidence))
        self.assertTrue(output["checks"]["main_gate_reused"])
        self.assertEqual(gate_calls, [])
        self.assertTrue(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        accept = Path(output["accept_path"]).read_text(encoding="utf-8")
        self.assertIn("复用 precheck 证据", accept)
        self.assertIn(str(evidence), accept)
        self.assertIn(str(case["root"] / "worktree-gate.log"), accept)

    def test_invalid_explicit_precheck_evidence_stops_before_merge(self):
        case = self._case("invalid-evidence")
        invalid = case["root"] / "invalid.json"
        invalid.write_text("{}", encoding="utf-8")
        args = self._args(case, apply=True, precheck_report=str(invalid))
        precheck = {"ok": False, "report_path": str(case["root"] / "land-pre.json"),
                    "failures": [{"check": "gate_evidence_invalid", "message": "报告无效"}],
                    "gate": {"status": "skipped", "reason": "gate_evidence_invalid"}}
        with patch("orch_flow.land.run_precheck", return_value=(1, precheck)), patch("orch_flow.land.run_orch") as orch:
            code, output = land.run_land(args)
        self.assertEqual(code, 1)
        self.assertEqual(output["stage"], "precheck")
        self.assertTrue(output["error"].startswith("gate_evidence_invalid:"))
        self.assertEqual(self._git_head(case), case["old_head"])
        orch.assert_not_called()

    def _git_head(self, case: dict) -> str:
        return git_run(case["repo"], "rev-parse", "HEAD")

    def test_cleanup_exception_is_non_blocking_and_written_to_accept(self):
        case = self._case("cleanup-error")
        code, output, orch_calls, _ = self._run(
            case, apply=True, code_root=case["root"] / "other",
            cleanup_exc=RuntimeError("orch cleanup failed"),
        )
        cleanup_calls = [command for command in orch_calls if command[:2] == ["task", "cleanup"]]
        self.assertEqual(code, 0)
        self.assertTrue(output["applied"])
        self.assertEqual(output["cleanup"], {
            "ok": False, "cleaned": False, "skipped": False,
            "reason": None, "warning": "orch cleanup failed",
        })
        self.assertIn("cleanup 失败：orch cleanup failed", output["warnings"])
        self.assertEqual(len(cleanup_calls), 1)
        accept_path = Path(output["accept_path"])
        self.assertTrue(accept_path.is_file())
        self.assertIn("skipped=False", accept_path.read_text(encoding="utf-8"))

    def test_main_gate_cleanup_failure_rolls_back_without_cleanup_or_accept(self):
        case = self._case("main-gate-cleanup-failure")
        gate = {"status": "failed", "cleanup_error": "gate cleanup failed", "pre_cleanup_status": "passed"}
        code, output, orch_calls, _ = self._run(case, apply=True, code_root=case["root"] / "other", gate_result=gate)
        self.assertNotEqual(code, 0)
        self.assertEqual(git_run(case["repo"], "rev-parse", "HEAD"), case["old_head"])
        self.assertTrue(output["rolled_back"])
        self.assertEqual(output["main_gate"]["cleanup_error"], "gate cleanup failed")
        self.assertFalse(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertIsNone(output["accept_path"])
        self.assertFalse(list(case["accept"].glob("*.md")))

    def test_dry_run_does_not_check_selfguard_or_write_accept(self):
        case = self._case("dry")
        with patch("orch_flow.land._is_self_worktree") as selfguard:
            code, output, orch_calls, gate_calls = self._run(case, apply=False)
        self.assertEqual(code, 0)
        selfguard.assert_not_called()
        self.assertFalse(any(command[:2] == ["task", "cleanup"] for command in orch_calls))
        self.assertFalse(case["accept"].exists())
        self.assertFalse(output["cleanup"]["skipped"])
        self.assertEqual(gate_calls, [])

    def test_group_verified_apply_uses_integration_branch_and_cleanup(self):
        case = self._group_case("group")
        status = {"project_id": "p1", "kind": "group", "status": "verified", "error_code": None, "branch": "integration", "base_commit": case["old_head"], "worktree_path": str(case["worktree"]), "worktree_cleaned": 0, "integration_run_id": "run-1", "updated_at": "u", "title": "group"}
        result = {"project_id": "p1", "kind": "group", "input_fingerprint": "fp", "changed_files": ["a.py"], "diff_stat": "a.py | 2"}
        project = {"id": "p1", "name": "Project One", "path": str(case["repo"]), "base_ref": "main", "verify_cmd": "echo gate"}
        calls = []
        def orch(command):
            calls.append(command)
            if command[:2] == ["task", "status"]:
                return {"task": dict(status)}
            if command[:2] == ["task", "result"]:
                return {"result": dict(result)}
            if command[:2] == ["project", "list"]:
                return {"projects": [project]}
            if command[:2] == ["task", "integrate"]:
                return {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"}
            if command[:2] == ["task", "cleanup"]:
                status["worktree_cleaned"] = 1
                return {"cleaned": True}
            raise AssertionError(command)
        gate = {"status": "passed", "gate_exit": 0, "gate_sec": 0.1, "gate_log": "main.log"}
        with patch("orch_flow.land.run_precheck", return_value=(0, {"ok": True, "report_path": str(case["root"] / "pre.json"), "gate": {"status": "passed"}})), \
                patch("orch_flow.land.run_orch", side_effect=orch), \
                patch("orch_flow.land.run_isolated_gate", return_value=gate):
            code, output = land.run_land(self._args(case, apply=True))
        self.assertEqual(code, 0)
        self.assertTrue(output["applied"])
        self.assertEqual(git_run(case["repo"], "rev-parse", "HEAD"), case["target"])
        self.assertNotEqual(case["target"], case["feature_target"])
        self.assertTrue(any(command[:2] == ["task", "cleanup"] and command[2] == "t1" for command in calls))
        self.assertTrue(Path(output["accept_path"]).is_file())
        self.assertEqual(group_evidence_error("t1", status, result, project_path=str(case["repo"])), ("group_worktree_cleaned", "group worktree_cleaned 必须为 0、False 或 None"))

    def test_group_apply_rejects_fingerprint_or_status_changes_before_merge(self):
        for variant in ("fingerprint", "status"):
            with self.subTest(variant=variant):
                case = self._group_case(f"race-{variant}")
                initial_status = {"project_id": "p1", "kind": "group", "status": "verified", "error_code": None, "branch": "integration", "base_commit": case["old_head"], "worktree_path": str(case["worktree"]), "worktree_cleaned": 0, "integration_run_id": "run-1", "updated_at": "u", "title": "group"}
                changed_status = {**initial_status, "updated_at": "changed"}
                result = {"project_id": "p1", "kind": "group", "input_fingerprint": "fp", "changed_files": ["a.py"], "diff_stat": "a.py | 2"}
                changed_result = {**result, "input_fingerprint": "changed"}
                statuses = [initial_status, initial_status, changed_status, changed_status]
                results = [result, changed_result if variant == "fingerprint" else result]
                project = {"id": "p1", "name": "Project One", "path": str(case["repo"]), "base_ref": "main", "verify_cmd": "echo gate"}
                calls = []
                def orch(command):
                    calls.append(command)
                    if command[:2] == ["task", "status"]:
                        return {"task": statuses.pop(0)}
                    if command[:2] == ["task", "result"]:
                        return {"result": results.pop(0)}
                    if command[:2] == ["project", "list"]:
                        return {"projects": [project]}
                    if command[:2] == ["task", "integrate"]:
                        return {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"}
                    raise AssertionError(command)
                gate = {"status": "passed", "gate_exit": 0, "gate_sec": 0.1, "gate_log": "main.log"}
                with patch("orch_flow.land.run_precheck", return_value=(0, {"ok": True, "report_path": str(case["root"] / "pre.json"), "gate": {"status": "passed"}})), patch("orch_flow.land.run_orch", side_effect=orch), patch("orch_flow.land.run_isolated_gate", return_value=gate) as isolated:
                    code, output = land.run_land(self._args(case, apply=True))
                self.assertEqual(code, 1)
                self.assertFalse(output["applied"])
                self.assertEqual(git_run(case["repo"], "rev-parse", "HEAD"), case["old_head"])
                isolated.assert_not_called()


if __name__ == "__main__":
    import unittest
    unittest.main()
