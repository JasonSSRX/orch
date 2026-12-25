import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import create_project, submit, temp_dir, wait_task, write_file
from orch.git_ops import finalize_git
from orch.util import run_git


def _install_pre_commit(project_path):
    hook = Path(project_path) / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook-ran > hook_ran.txt\nexit 1\n", encoding="utf-8", newline="\n")
    return hook


class GitFinalizeTaskTest(unittest.TestCase):
    def test_default_flags_bypass_hook_and_bad_gpg(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "phook", "git")
            _install_pre_commit(project["path"])
            run_git(["config", "commit.gpgsign", "true"], cwd=project["path"])
            run_git(
                ["config", "gpg.program", str(tmp_path / "missing-gpg-program")],
                cwd=project["path"],
            )
            prompt = write_file(
                tmp_path / "p.txt", "MOCK_WRITE a.txt hook-safe\nMOCK_FINAL HOOK_OK\n",
            )
            resp, _ = submit(home, project["id"], "hook gpg", prompt)
            tid = resp["task_id"]
            status = wait_task(home, tid)
            self.assertEqual(status["status"], "done", status)
            self.assertIsNone(status["error_code"])
            self.assertFalse((Path(status["worktree_path"]) / "hook_ran.txt").exists())
            self.assertFalse((Path(project["path"]) / "hook_ran.txt").exists())
            subject = run_git(
                ["log", "-1", "--pretty=%s", status["branch"]], cwd=project["path"],
            )
            self.assertEqual(subject.returncode, 0, subject.stderr)
            self.assertEqual(subject.stdout.strip(), f"task: {tid} hook gpg")

    def test_commit_failure_marks_failed_and_keeps_worktree_changes(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcommitfail", "git")
            _install_pre_commit(project["path"])
            write_file(
                home / "config.toml",
                "[git]\nsnapshot_no_verify = false\nsnapshot_no_gpg_sign = false\n",
            )
            prompt = write_file(
                tmp_path / "p.txt", "MOCK_WRITE keep.txt work remains\nMOCK_FINAL GIT_FAIL\n",
            )
            resp, _ = submit(home, project["id"], "commit fail", prompt)
            tid = resp["task_id"]
            status = wait_task(home, tid)
            self.assertEqual(status["status"], "failed", status)
            self.assertEqual(status["error_code"], "git_finalize_failed")
            wt = Path(status["worktree_path"])
            self.assertTrue((wt / "keep.txt").is_file())
            branch_head = run_git(
                ["rev-parse", status["branch"]], cwd=project["path"],
            ).stdout.strip()
            self.assertEqual(branch_head, status["base_commit"])
            turn_dir = home / "runs" / tid / "turn_1"
            meta_text = (turn_dir / "meta.json").read_text(encoding="utf-8")
            self.assertIn("git_finalize_error", meta_text)
            self.assertIn("git commit failed", meta_text)
            self.assertNotIn('"status": "done"', meta_text)
            meta = json.loads(meta_text)
            self.assertIn("keep.txt", meta["changed_files"])
            self.assertIn("keep.txt", meta["diff_stat"])
            diff_patch = (turn_dir / "diff.patch").read_text(encoding="utf-8")
            self.assertIn("keep.txt", diff_patch)
            self.assertIn("work remains", diff_patch)
            result_text = (turn_dir / "result.md").read_text(encoding="utf-8")
            self.assertIn("git_finalize_error", result_text)


class GitFinalizeMockTest(unittest.TestCase):
    def _repo(self, tmp_path):
        project = create_project(tmp_path / "home", tmp_path, "pmockgit", "git")
        project["base_commit"] = run_git(
            ["rev-parse", "HEAD"], cwd=project["path"],
        ).stdout.strip()
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        return project, run_dir

    def _task(self, project, base_commit):
        return {
            "id": "task_mock",
            "title": "mock git",
            "worktree_path": project["path"],
            "base_commit": base_commit,
            "permission": "workspace-write",
        }

    def _run_with_mock(self, project, run_dir, fail_token):
        real_run_git = run_git

        def fake_run_git(args, cwd=None, timeout=120, check=False):
            if fail_token in args:
                return SimpleNamespace(returncode=1, stdout="", stderr=f"{fail_token} failed")
            return real_run_git(args, cwd=cwd, timeout=timeout, check=check)

        task = self._task(project, project["base_commit"])
        with mock.patch("orch.git_ops.run_git", side_effect=fake_run_git):
            return finalize_git(task, run_dir, cfg={})

    def test_commit_failure_with_mock(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            project, run_dir = self._repo(tmp_path)
            write_file(Path(project["path"]) / "keep.txt", "work remains\n")
            result = self._run_with_mock(project, run_dir, "commit")
            self.assertTrue(result["error"])
            self.assertIn("commit failed", result["error"])
            self.assertTrue((Path(project["path"]) / "keep.txt").is_file())
            self.assertIn("keep.txt", result["changed_files"])
            self.assertIn("work remains", result["diff_text"])
            self.assertTrue((run_dir / "diff.patch").is_file())
            diff_patch = (run_dir / "diff.patch").read_text(encoding="utf-8")
            self.assertIn("keep.txt", diff_patch)
            self.assertIn("work remains", diff_patch)

    def test_name_only_failure_with_mock_keeps_diff_text(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            project, run_dir = self._repo(tmp_path)
            write_file(Path(project["path"]) / "a.txt", "diff content\n")
            result = self._run_with_mock(project, run_dir, "--name-only")
            self.assertIn("--name-only failed", result["error"])
            self.assertIn("a.txt", result["diff_text"])
            self.assertEqual(result["changed_files"], [])
            self.assertTrue((run_dir / "diff.patch").is_file())


if __name__ == "__main__":
    unittest.main()
