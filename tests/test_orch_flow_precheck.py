from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from orch_flow.cli import main
from orch_flow.precheck import run_gate, run_isolated_gate, run_precheck
from orch_flow_support import TempCase, make_fake_orch, make_git_repo


class PrecheckTests(TempCase):
    def _responses(self, repo: Path, base: str, branch: str, *, changed=None, verify="Write-Output gate-ok", setup="", status="done", dirty=False, worktree_cleaned=False):
        if dirty:
            (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        project = {"id": "p1", "repo_path": str(repo), "verify_cmd": verify}
        if setup:
            project["setup_cmd"] = setup
        return {
            f"task status t1": {"ok": True, "task": {"project_id": "p1", "status": status, "base_commit": base, "branch": branch, "worktree_path": str(repo), "worktree_cleaned": worktree_cleaned}},
            "task result t1": {"ok": True, "result": {"changed_files": changed or ["a.py"], "diff_stat": "1 file", "final_message": "done"}},
            "project list": {"ok": True, "projects": [project]},
        }

    def test_pass_and_json_output(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        with patch.dict("os.environ", {"ORCH_FLOW_DIR": str(self.root / "reports")}, clear=False):
            code, output = run_precheck(SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=True, no_scope_check=False, gate_timeout=10, report_dir=None))
        self.assertEqual(code, 0)
        self.assertTrue(output["ok"])
        self.assertTrue(Path(output["report_path"]).is_file())
        self.assertEqual(output["gate"]["status"], "skipped")

    def test_out_of_scope_and_allow_file_wildcard(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        allow_file = self.root / "allow.txt"
        allow_file.write_text("# comment\n*.py\n", encoding="utf-8")
        code, output = run_precheck(SimpleNamespace(task_id="t1", allow=[], allow_file=[str(allow_file)], no_gate=True, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports")))
        self.assertEqual(code, 0)
        self.assertFalse(any(x["check"] == "out_of_scope" for x in output["failures"]))
        code, output = run_precheck(SimpleNamespace(task_id="t1", allow=["other.py"], allow_file=[], no_gate=True, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports2")))
        self.assertEqual(code, 1)
        self.assertTrue(any(x["check"] == "out_of_scope" for x in output["failures"]))

    def test_status_mismatch_and_no_scope_warning(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch, status="failed", dirty=True))
        args = SimpleNamespace(task_id="t1", allow=[], allow_file=[], no_gate=True, no_scope_check=True, gate_timeout=10, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertTrue(any(x["check"] == "status" for x in output["failures"]))
        self.assertTrue(any("no-scope" in x for x in output["warnings"]))

    def test_changed_files_mismatch_and_dirty_worktree(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch, changed=["wrong.py"], dirty=True))
        args = SimpleNamespace(task_id="t1", allow=["**"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        checks = {item["check"] for item in output["failures"]}
        self.assertIn("changed_files_mismatch", checks)
        self.assertIn("worktree_dirty", checks)

    def test_gate_failure_saves_log_and_limits_json_tail(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        started = self.root / "verify-failure-started"
        command = f"Set-Content -LiteralPath '{started.as_posix()}' -Value started; Write-Output ('x' * 1000); exit 3"
        make_fake_orch(self.root, self._responses(repo, base, branch, verify=command))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertEqual(output["gate"]["status"], "failed")
        self.assertNotIn("evidence_version", output["gate"])
        self.assertTrue(Path(output["gate"]["gate_log"]).is_file())
        self.assertLessEqual(len(output.get("gate_tail", [])), 12)
        self.assertTrue(all(len(line) <= 300 for line in output.get("gate_tail", [])))
        self.assertTrue(started.is_file())
        self.assertNotIn("orch-gate-", subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], check=True, capture_output=True, text=True).stdout)
        self.assertEqual(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True).stdout, "")

    def test_gate_pass_omits_tail(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch, verify="Write-Output gate-ok", setup="Write-Output setup-ok"))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 0)
        self.assertEqual(output["gate"]["status"], "passed")
        self.assertTrue(output["gate"]["executed"])
        self.assertFalse(output["gate"]["reused"])
        self.assertEqual(output["gate"]["task_id"], "t1")
        self.assertEqual(output["gate"]["project_id"], "p1")
        self.assertEqual(output["gate"]["target_commit"], subprocess.run(
            ["git", "-C", str(repo), "rev-parse", branch], check=True, capture_output=True, text=True,
        ).stdout.strip())
        self.assertTrue(output["gate"]["tree_oid"])
        self.assertTrue(output["gate"]["gate_log_sha256"])
        self.assertTrue(output["gate"]["verify_cmd_sha256"])
        self.assertNotIn("gate_tail", output)
        gate_log = Path(output["gate"]["gate_log"])
        self.assertEqual(Path(output["gate"]["setup_log"]), gate_log.with_name(gate_log.stem + "_setup" + gate_log.suffix))

    def test_precheck_reuses_valid_external_gate_evidence(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False,
                               no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        _, original = run_precheck(args)
        args.precheck_report = original["report_path"]
        with patch("orch_flow.precheck.run_isolated_gate", side_effect=AssertionError("must reuse evidence")):
            code, output = run_precheck(args)
        self.assertEqual(code, 0)
        self.assertTrue(output["gate"]["reused"])
        self.assertFalse(output["gate"]["executed"])
        self.assertEqual(output["gate"]["reused_from"], original["report_path"])
        report = json.loads(Path(output["report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(report["input"]["precheck_report"], original["report_path"])

    def test_precheck_invalid_external_evidence_fails_closed_and_no_gate_stays_skipped(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        bad_report = self.root / "bad-report.json"
        bad_report.write_text("{broken", encoding="utf-8")
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False,
                               no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"),
                               precheck_report=str(bad_report))
        with patch("orch_flow.precheck.run_isolated_gate", side_effect=AssertionError("invalid evidence must not execute gate")):
            code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertEqual(output["gate"]["reason"], "gate_evidence_invalid")
        self.assertTrue(any(item["check"] == "gate_evidence_invalid" for item in output["failures"]))
        args.no_gate = True
        code, output = run_precheck(args)
        self.assertEqual(code, 0)
        self.assertEqual(output["gate"]["status"], "skipped")
        self.assertFalse(output["failures"])

    def test_precheck_explicit_empty_external_report_fails_closed(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False,
                               no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"),
                               precheck_report="")
        with patch("orch_flow.precheck.run_isolated_gate", side_effect=AssertionError("invalid evidence must not execute gate")):
            code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertEqual(output["gate"]["reason"], "gate_evidence_invalid")
        self.assertTrue(any(item["check"] == "gate_evidence_invalid" for item in output["failures"]))

    def test_precheck_validates_external_evidence_even_when_worktree_is_dirty(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False,
                               no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        _, original = run_precheck(args)
        (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        args.precheck_report = original["report_path"]
        code, output = run_precheck(args)
        checks = {item["check"] for item in output["failures"]}
        self.assertEqual(code, 1)
        self.assertTrue(output["gate"]["reused"])
        self.assertIn("worktree_dirty", checks)
        self.assertNotIn("gate_evidence_invalid", checks)

    def test_precheck_invalid_external_evidence_is_checked_when_worktree_is_dirty(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False,
                               no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        _, original = run_precheck(args)
        invalid_report = self.root / "invalid-precheck.json"
        invalid_report.write_text("{}", encoding="utf-8")
        (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        args.precheck_report = str(invalid_report)
        code, output = run_precheck(args)
        checks = {item["check"] for item in output["failures"]}
        self.assertEqual(code, 1)
        self.assertEqual(output["gate"]["reason"], "gate_evidence_invalid")
        self.assertIn("gate_evidence_invalid", checks)
        self.assertIn("worktree_dirty", checks)
        self.assertNotEqual(original["report_path"], args.precheck_report)

    def test_precheck_cannot_reuse_evidence_without_verify_command(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch, verify=""))
        report = self.root / "unused.json"
        report.write_text("{}", encoding="utf-8")
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False,
                               no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"),
                               precheck_report=str(report))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertEqual(output["gate"]["reason"], "gate_evidence_invalid")
        self.assertTrue(any(item["check"] == "gate_evidence_invalid" for item in output["failures"]))

    def test_gate_timeout_saves_log_and_has_no_exit_code(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        started = self.root / "verify-timeout-started"
        command = f"Set-Content -LiteralPath '{started.as_posix()}' -Value started; Start-Sleep -Seconds 2"
        make_fake_orch(self.root, self._responses(repo, base, branch, verify=command))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=1, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertEqual(output["gate"]["status"], "timeout")
        self.assertNotIn("evidence_version", output["gate"])
        self.assertIsNone(output["gate"]["gate_exit"])
        self.assertTrue(Path(output["gate"]["gate_log"]).is_file())
        self.assertTrue(started.is_file())
        self.assertNotIn("orch-gate-", subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], check=True, capture_output=True, text=True).stdout)
        self.assertEqual(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True).stdout, "")

    def test_meta_readonly_violation_and_truncation_are_reported(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        reports = self.root / "reports"
        meta_dir = reports / "t1"
        meta_dir.mkdir(parents=True)
        (meta_dir / "meta.json").write_text(json.dumps({"readonly_violation": True, "output_truncated": True}), encoding="utf-8")
        make_fake_orch(self.root, self._responses(repo, base, branch))
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=True, no_scope_check=False, gate_timeout=10, report_dir=str(reports))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertTrue(any(item["check"] == "readonly_violation" for item in output["failures"]))
        self.assertTrue(any("output_truncated" in warning for warning in output["warnings"]))

    def test_worktree_cleaned_integer_reports_missing_worktree(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        responses = self._responses(repo, base, branch, worktree_cleaned=None)
        responses["task result t1"]["result"]["worktree_cleaned"] = 1
        make_fake_orch(self.root, responses)
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertEqual(output["gate"]["status"], "skipped")
        self.assertTrue(any(item["check"] == "worktree_missing" for item in output["failures"]))

    def test_empty_git_refs_skip_git_diff(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        responses = self._responses(repo, base, branch)
        responses["task status t1"]["task"]["base_commit"] = ""
        responses["task status t1"]["task"]["branch"] = ""
        responses["task result t1"]["result"]["changed_files"] = []
        make_fake_orch(self.root, responses)
        args = SimpleNamespace(task_id="t1", allow=["**"], allow_file=[], no_gate=True, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        with patch("orch_flow.precheck._git_diff", side_effect=AssertionError("git diff should be skipped")):
            code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertTrue(any(item["check"] == "branch" for item in output["failures"]))
        self.assertFalse(any(item["check"] == "git_diff" for item in output["failures"]))

    def test_missing_base_commit_fails_diff_check(self):
        repo = self.root / "repo"
        repo.mkdir()
        _, branch = make_git_repo(repo)
        responses = self._responses(repo, "", branch)
        make_fake_orch(self.root, responses)
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=True, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 1)
        failure = next(item for item in output["failures"] if item["check"] == "missing_base_commit")
        self.assertIn("base_commit", failure["message"])

    def test_cli_json_is_one_line(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        make_fake_orch(self.root, self._responses(repo, base, branch))
        with patch.dict("os.environ", {"ORCH_FLOW_DIR": str(self.root / "reports")}, clear=False), patch("builtins.print") as printer:
            code = main(["precheck", "t1", "--allow", "a.py", "--no-gate", "--json"])
        self.assertEqual(code, 0)
        rendered = printer.call_args.args[0]
        json.loads(rendered)
        self.assertNotIn("gate-ok", rendered)

    def test_group_verified_runs_idempotent_evidence_check(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        status = {"project_id": "p1", "kind": "group", "status": "verified", "error_code": None, "base_commit": base, "branch": branch, "worktree_path": str(repo), "worktree_cleaned": 0, "integration_run_id": "run-1", "updated_at": "u"}
        responses = self._responses(repo, base, branch)
        responses["task status t1"] = [{"ok": True, "task": status}, {"ok": True, "task": dict(status)}]
        responses["task result t1"]["result"].update({"kind": "group", "input_fingerprint": "fp"})
        responses["task integrate t1"] = {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"}
        make_fake_orch(self.root, responses)
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        code, output = run_precheck(args)
        self.assertEqual(code, 0)
        self.assertEqual(output["subject_kind"], "group")
        self.assertEqual(output["gate"]["status"], "passed")

    def test_group_non_verified_is_rejected_before_gate(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        responses = self._responses(repo, base, branch, status="needs_integration")
        responses["task status t1"]["task"].update({"kind": "group", "error_code": None, "worktree_cleaned": 0})
        responses["task result t1"]["result"].update({"kind": "group", "input_fingerprint": "fp"})
        make_fake_orch(self.root, responses)
        args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "reports"))
        with patch("orch_flow.precheck.run_isolated_gate", wraps=run_isolated_gate) as isolated:
            code, output = run_precheck(args)
        self.assertEqual(code, 1)
        self.assertTrue(any(item["check"] == "group_not_verified" for item in output["failures"]))
        isolated.assert_not_called()
        self.assertEqual(output["gate"]["reason"], "group_evidence_failed")

    def test_isolated_gate_runs_setup_and_verify_then_cleans(self):
        repo = self.root / "repo"
        repo.mkdir()
        _, branch = make_git_repo(repo)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "refs/heads/feature"], check=True, capture_output=True, text=True).stdout.strip()
        log = self.root / "gate.log"
        output = run_isolated_gate(repo, commit, "Write-Output verify-ok", 10, log, setup_cmd="Write-Output setup-ok", task_worktree=repo)
        self.assertEqual(output["status"], "passed")
        self.assertEqual(output["setup_status"], "passed")
        self.assertTrue(output["isolated"])
        self.assertFalse(any("orch-gate-" in line for line in subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], check=True, capture_output=True, text=True).stdout.splitlines()))
        self.assertEqual(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True).stdout, "")

    def test_isolated_setup_failure_skips_verify_and_keeps_setup_log(self):
        repo = self.root / "repo"
        repo.mkdir()
        make_git_repo(repo)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        log = self.root / "gate.log"
        output = run_isolated_gate(repo, commit, "exit 7", 10, log, setup_cmd="Write-Output setup; exit 4")
        self.assertEqual(output["status"], "failed")
        self.assertEqual(output["setup_status"], "failed")
        self.assertEqual(output["gate_log"], output["setup_log"])
        self.assertTrue(Path(output["setup_log"]).is_file())

    def test_isolated_gate_markers_are_only_written_in_detached_checkout(self):
        repo = self.root / "repo"
        repo.mkdir()
        _, branch = make_git_repo(repo)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", branch], check=True, capture_output=True, text=True).stdout.strip()
        output = run_isolated_gate(
            repo, commit, "New-Item verify.marker -ItemType File", 10,
            self.root / "gate.log", setup_cmd="New-Item setup.marker -ItemType File",
        )
        self.assertEqual(output["status"], "passed")
        self.assertFalse((repo / "setup.marker").exists())
        self.assertFalse((repo / "verify.marker").exists())

    def test_setup_timeout_skips_verify_and_cleanup_still_completes(self):
        repo = self.root / "repo"
        repo.mkdir()
        make_git_repo(repo)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        output = run_isolated_gate(repo, commit, "New-Item verify.marker", 1, self.root / "gate.log", setup_cmd="Start-Sleep -Seconds 2")
        self.assertEqual(output["status"], "timeout")
        self.assertEqual(output["setup_status"], "timeout")
        self.assertFalse((repo / "verify.marker").exists())
        self.assertEqual(output["cleanup_error"], None)
        self.assertNotIn("orch-gate-", subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], check=True, capture_output=True, text=True).stdout)

    def test_invalid_branch_or_missing_tip_skips_isolated_gate(self):
        for branch in ("-bad", "missing"):
            with self.subTest(branch=branch):
                repo = self.root / branch.replace("-", "bad")
                repo.mkdir()
                base, source_branch = make_git_repo(repo)
                responses = self._responses(repo, base, branch)
                make_fake_orch(self.root, responses)
                args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / branch.replace("-", "reports")))
                with patch("orch_flow.precheck.run_isolated_gate", side_effect=AssertionError("gate must be skipped")):
                    code, output = run_precheck(args)
                self.assertEqual(code, 1)
                self.assertTrue(any(item["check"] in {"branch_invalid", "target_commit_missing"} for item in output["failures"]))

    def test_cleanup_residual_is_failed_after_final_worktree_list(self):
        repo = self.root / "repo"
        repo.mkdir()
        make_git_repo(repo)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        base = self.root / "forced-gate"
        base.mkdir()
        with patch("orch_flow.precheck.tempfile.mkdtemp", return_value=str(base)), patch("orch_flow.precheck._worktree_list", return_value=(True, [str(base / "wt")], "")):
            output = run_isolated_gate(repo, commit, "Write-Output ok", 10, self.root / "gate.log")
        self.assertEqual(output["pre_cleanup_status"], "passed")
        self.assertEqual(output["status"], "failed")
        self.assertIn("worktree list", output["cleanup_error"])

    def test_isolated_gate_ignores_git_dir_work_tree_traps(self):
        repo = self.root / "repo"
        repo.mkdir()
        make_git_repo(repo)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        with patch.dict("os.environ", {"GIT_DIR": str(self.root / "wrong"), "GIT_WORK_TREE": str(self.root / "wrong-tree")}, clear=False):
            output = run_isolated_gate(repo, commit, "Write-Output ok", 10, self.root / "gate.log")
        self.assertEqual(output["status"], "passed")
        self.assertEqual(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True).stdout, "")

    def test_group_idempotence_and_fingerprint_failures_skip_gate(self):
        repo = self.root / "repo"
        repo.mkdir()
        base, branch = make_git_repo(repo)
        status = {"project_id": "p1", "kind": "group", "status": "verified", "error_code": None, "base_commit": base, "branch": branch, "worktree_path": str(repo), "worktree_cleaned": 0, "integration_run_id": "run-1", "updated_at": "u"}
        for integrate in (
            {"ok": True, "status": "verified", "idempotent": False, "input_fingerprint": "fp", "run_id": "run-1"},
            {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "other", "run_id": "run-1"},
        ):
            responses = self._responses(repo, base, branch)
            responses["task status t1"]["task"] = status
            responses["task result t1"]["result"].update({"kind": "group", "input_fingerprint": "fp"})
            responses["task integrate t1"] = integrate
            make_fake_orch(self.root, responses)
            args = SimpleNamespace(task_id="t1", allow=["a.py"], allow_file=[], no_gate=False, no_scope_check=False, gate_timeout=10, report_dir=str(self.root / "group-fail"))
            with patch("orch_flow.precheck.run_isolated_gate", side_effect=AssertionError("gate must be skipped")):
                code, output = run_precheck(args)
            self.assertEqual(code, 1)
            self.assertTrue(any(item["check"] in {"group_integration_not_idempotent", "group_fingerprint_mismatch"} for item in output["failures"]))

    def test_run_gate_popen_failure_is_structured(self):
        with patch("orch_flow.precheck.subprocess.Popen", side_effect=OSError("spawn failed")):
            output = run_gate(self.root, "echo gate", 1, self.root / "gate.log")
        self.assertEqual(output["status"], "failed")
        self.assertIsNone(output["gate_exit"])
        self.assertIn("spawn failed", output["tail"][0])

    def test_isolated_cleanup_failure_fails_closed(self):
        repo = self.root / "repo"
        repo.mkdir()
        make_git_repo(repo)
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        with patch("orch_flow.precheck._worktree_list", return_value=(False, [], "injected list failure")):
            output = run_isolated_gate(repo, commit, "Write-Output ok", 10, self.root / "gate.log")
        self.assertEqual(output["pre_cleanup_status"], "passed")
        self.assertEqual(output["status"], "failed")
        self.assertIn("injected list failure", output["cleanup_error"])
