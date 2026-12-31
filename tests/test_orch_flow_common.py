from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import orch
import orch_flow
from orch_flow.common import OrchError, clean_git_env, default_accept_dir, default_orch_cmd, default_report_dir, group_evidence_error, report_directory, run_orch
from orch_flow.cli import build_parser


class CommonDefaultsTest(unittest.TestCase):
    def _group_case(self, temp: str):
        repo = Path(temp) / "repo"
        repo.mkdir()
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        git("add", "a.txt")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        git("branch", "integration")
        worktree = Path(temp) / "integration-wt"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", str(worktree), "integration"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "checkout", "--detach", base], check=True, capture_output=True)
        status = {"project_id": "p", "kind": "group", "status": "verified", "error_code": None, "branch": "integration", "worktree_path": str(worktree), "worktree_cleaned": 0, "integration_run_id": "run-1", "updated_at": "u"}
        result = {"kind": "group", "input_fingerprint": "fp"}
        return repo, status, result, base

    def test_orch_command_defaults_to_package_root_and_can_be_overridden(self):
        expected = Path(orch_flow.__file__).resolve().parents[1] / "bin" / "orch.cmd"
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Path(default_orch_cmd()), expected)
            self.assertTrue(expected.is_file())
        with patch.dict(os.environ, {"ORCH_CMD": "custom-orch"}, clear=True):
            self.assertEqual(default_orch_cmd(), "custom-orch")

    def test_report_directory_environment_precedence_and_dynamic_lookup(self):
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "local"
            custom = Path(temp) / "custom"
            env = {"LOCALAPPDATA": str(local), "HOME": temp, "USERPROFILE": temp}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(default_report_dir(), local / "orch-flow" / "reports")
                os.environ["ORCH_FLOW_DIR"] = str(custom)
                self.assertEqual(default_report_dir(), custom)
                self.assertEqual(report_directory(), custom)
                self.assertEqual(report_directory(Path(temp) / "explicit"), Path(temp) / "explicit")
                del os.environ["ORCH_FLOW_DIR"]
                self.assertEqual(default_report_dir(), local / "orch-flow" / "reports")

    def test_accept_directory_localappdata_override_and_home_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            local, home, custom = (Path(temp) / name for name in ("local", "home", "custom"))
            env = {"LOCALAPPDATA": str(local), "HOME": str(home), "USERPROFILE": str(home)}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(default_accept_dir(), local / "orch-flow" / "accept")
                os.environ["ORCH_FLOW_ACCEPT_DIR"] = str(custom)
                self.assertEqual(default_accept_dir(), custom)
                del os.environ["ORCH_FLOW_ACCEPT_DIR"]
                del os.environ["LOCALAPPDATA"]
                self.assertEqual(default_report_dir(), home / ".orch-flow" / "reports")
                self.assertEqual(default_accept_dir(), home / ".orch-flow" / "accept")

    def test_non_windows_ignores_localappdata(self):
        with tempfile.TemporaryDirectory() as temp:
            home, local = Path(temp) / "home", Path(temp) / "local"
            env = {"LOCALAPPDATA": str(local), "HOME": str(home), "USERPROFILE": str(home)}
            with patch.dict(os.environ, env, clear=True), patch("orch_flow.common.os.name", "posix"), patch("orch_flow.common.Path.home", return_value=home):
                self.assertEqual(default_report_dir(), home / ".orch-flow" / "reports")
                self.assertEqual(default_accept_dir(), home / ".orch-flow" / "accept")

    def test_cli_directory_overrides_are_parsed(self):
        args = build_parser().parse_args([
            "land", "task-1", "--allow", "src/*.py", "--report-dir", "reports/custom",
            "--accept-dir", "accept/custom",
        ])
        self.assertEqual(args.report_dir, "reports/custom")
        self.assertEqual(args.accept_dir, "accept/custom")

    def test_run_orch_does_not_add_orch_home_and_passes_explicit_value(self):
        class Process:
            returncode = 0
            pid = 123
            stdout = None
            stderr = None

            def communicate(self, timeout=None):
                return b'{"ok":true}', b""

        with patch("orch_flow.common.subprocess.Popen", return_value=Process()) as popen:
            with patch.dict(os.environ, {"ORCH_CMD": "orch-test"}, clear=True):
                run_orch(["--json"])
                self.assertNotIn("ORCH_HOME", popen.call_args.kwargs["env"])
                os.environ["ORCH_HOME"] = "caller-home"
                run_orch(["--json"])
                self.assertEqual(popen.call_args.kwargs["env"]["ORCH_HOME"], "caller-home")

    def test_clean_git_env_removes_repository_overrides(self):
        env = {"GIT_DIR": "wrong", "git_work_tree": "wrong-too", "PATH": "path"}
        self.assertEqual(clean_git_env(env), {"PATH": "path"})

    def test_versions_match(self):
        self.assertEqual(orch_flow.__version__, orch.__version__)

    def test_group_evidence_accepts_verified_idempotent_integration(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, status, result, _ = self._group_case(temp)
            def orch(args, timeout=None):
                if args[:3] == ["task", "integrate", "g"]:
                    return {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"}
                if args[:3] == ["task", "status", "g"]:
                    return {"ok": True, "task": dict(status)}
                raise AssertionError(args)
            with patch("orch_flow.common.run_orch", side_effect=orch):
                self.assertIsNone(group_evidence_error("g", status, result, project_path=str(repo)))

    def test_group_evidence_rejects_invalid_fields_and_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, status, result, _ = self._group_case(temp)
            self.assertEqual(group_evidence_error("g", {**status, "status": "needs_integration"}, result, project_path=str(repo))[0], "group_not_verified")
            self.assertEqual(group_evidence_error("g", {**status, "error_code": "failed"}, result, project_path=str(repo))[0], "group_error_code")
            for branch, expected in (("", "group_branch_missing"), ("missing", "group_branch_tip_missing"), ("-bad", "group_branch_invalid")):
                with self.subTest(branch=branch):
                    self.assertEqual(group_evidence_error("g", {**status, "branch": branch}, result, project_path=str(repo))[0], expected)

    def test_group_evidence_rejects_worktree_cleaned_types_and_missing_repo(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, status, result, _ = self._group_case(temp)
            for value in (1, "0", True):
                self.assertEqual(group_evidence_error("g", {**status, "worktree_cleaned": value}, result, project_path=str(repo))[0], "group_worktree_cleaned")
            self.assertEqual(group_evidence_error("g", status, result, project_path="")[0], "group_worktree_missing")
            self.assertEqual(group_evidence_error("g", {**status, "branch": "-bad"}, result, project_path=str(repo))[0], "group_branch_invalid")

    def test_group_evidence_rejects_worktree_head_dirty_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, status, result, _ = self._group_case(temp)
            def runner(args, timeout=None):
                return {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"} if args[:2] == ["task", "integrate"] else {"task": status}
            (Path(status["worktree_path"]) / "a.txt").write_text("dirty\n", encoding="utf-8")
            self.assertEqual(group_evidence_error("g", status, result, project_path=str(repo), run_orch_fn=runner)[0], "group_worktree_dirty")
            subprocess.run(["git", "-C", str(Path(status["worktree_path"])), "reset", "--hard", "HEAD"], check=True, capture_output=True)
            self.assertEqual(group_evidence_error("g", {**status, "worktree_path": str(Path(temp) / "missing")}, result, project_path=str(repo))[0], "group_worktree_missing")
            self.assertEqual(group_evidence_error("g", status, {"kind": "group"}, project_path=str(repo))[0], "group_fingerprint_missing")

    def test_group_evidence_rejects_head_mismatch_and_integrate_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, status, result, base = self._group_case(temp)
            (repo / "other.txt").write_text("other\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "other.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "other"], check=True, capture_output=True)
            new_tip = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(repo), "update-ref", "refs/heads/integration", new_tip], check=True, capture_output=True)
            self.assertEqual(group_evidence_error("g", status, result, project_path=str(repo))[0], "group_worktree_commit_mismatch")
            subprocess.run(["git", "-C", str(repo), "update-ref", "refs/heads/integration", base], check=True, capture_output=True)
            responses = (
                ({}, "group_integration_invalid"),
                ({"ok": False}, "group_integration_invalid"),
                ({"ok": True, "status": "pending", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"}, "group_integration_invalid"),
                ({"ok": True, "status": "verified", "idempotent": False, "input_fingerprint": "fp", "run_id": "run-1"}, "group_integration_not_idempotent"),
                ({"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "other"}, "group_integration_not_idempotent"),
                ({"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "other", "run_id": "run-1"}, "group_fingerprint_mismatch"),
            )
            for integrated, expected in responses:
                runner = lambda args, timeout=None, value=integrated: value if args[:2] == ["task", "integrate"] else {"task": status}
                error = group_evidence_error("g", status, result, project_path=str(repo), run_orch_fn=runner)
                self.assertEqual(error[0], expected)

    def test_group_evidence_maps_status_changes_stale_and_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, status, result, _ = self._group_case(temp)
            good = {"ok": True, "status": "verified", "idempotent": True, "input_fingerprint": "fp", "run_id": "run-1"}
            changed = {**status, "updated_at": "changed"}
            def changed_runner(args, timeout=None):
                return good if args[:2] == ["task", "integrate"] else {"task": changed}
            self.assertEqual(group_evidence_error("g", status, result, project_path=str(repo), run_orch_fn=changed_runner)[0], "group_status_changed")
            def stale_runner(args, timeout=None):
                raise OrchError("integration_stale")
            def timeout_runner(args, timeout=None):
                raise OrchError("orch 调用超时")
            self.assertEqual(group_evidence_error("g", status, result, project_path=str(repo), run_orch_fn=stale_runner)[0], "group_fingerprint_mismatch")
            self.assertEqual(group_evidence_error("g", status, result, project_path=str(repo), run_orch_fn=timeout_runner)[0], "group_integration_timeout")

    def test_run_orch_kills_process_tree_on_timeout_and_cleans_git_env(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, status, result, _ = self._group_case(temp)
            ready = Path(temp) / "ready"
            go = Path(temp) / "go"
            marker = Path(temp) / "late-marker"
            env_path = Path(temp) / "env.json"
            child = f"import pathlib,time; time.sleep(2.0); pathlib.Path({str(marker)!r}).write_text('late')"
            script = (
                "import json,os,pathlib,subprocess,sys,time; "
                f"pathlib.Path({str(env_path)!r}).write_text(json.dumps({{k: os.environ.get(k) for k in ('GIT_DIR', 'GIT_WORK_TREE')}})); "
                f"pathlib.Path({str(ready)!r}).write_text('ready'); "
                f"go=pathlib.Path({str(go)!r})\n"
                "while not go.exists(): time.sleep(0.01)\n"
                f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(5)"
            )
            box = {}
            def runner(args, timeout=None):
                return run_orch(["-c", script, *args], timeout=timeout)
            def check():
                box["error"] = group_evidence_error("g", status, result, project_path=str(repo), run_orch_fn=runner, integrate_timeout=0.8)
            try:
                with patch("orch_flow.common.default_orch_cmd", return_value=sys.executable), patch.dict(os.environ, {"GIT_DIR": "wrong", "GIT_WORK_TREE": "wrong-too"}, clear=False):
                    started = time.monotonic()
                    thread = threading.Thread(target=check)
                    thread.start()
                    deadline = time.monotonic() + 2
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(ready.exists())
                    go.write_text("go", encoding="utf-8")
                    thread.join(timeout=3)
            finally:
                thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(box["error"][0], "group_integration_timeout")
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(json.loads(env_path.read_text(encoding="utf-8")), {"GIT_DIR": None, "GIT_WORK_TREE": None})
            time.sleep(2.2)
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
