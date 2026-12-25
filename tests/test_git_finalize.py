import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import create_project, submit, temp_dir, wait_task, write_file
from orch.git_ops import finalize_git, split_stat_patch
from orch.util import run_git


def _install_pre_commit(project_path):
    hook = Path(project_path) / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook-ran > hook_ran.txt\nexit 1\n", encoding="utf-8", newline="\n")
    return hook


class GitDiffSplitTest(unittest.TestCase):
    def test_split_empty_and_patch_only(self):
        self.assertEqual(split_stat_patch(""), ("", ""))
        patch = (
            "diff --git a/a.txt b/a.txt\n"
            "index 5626abf..814f4a4 100644\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1 +1,2 @@\n"
            " one\n"
            "+two\n"
        )
        self.assertEqual(split_stat_patch(patch), ("", patch))
        headerless = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
        self.assertEqual(split_stat_patch(headerless), ("", headerless))

    def test_split_stat_and_patch_boundary(self):
        combined = (
            " a.txt | 1 +\n"
            " 1 file changed, 1 insertion(+)\n"
            "\n"
            "diff --git a/a.txt b/a.txt\n"
            "index 5626abf..814f4a4 100644\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1 +1,2 @@\n"
            " one\n"
            "+two\n"
        )
        stat, patch = split_stat_patch(combined)
        self.assertEqual(stat, "a.txt | 1 +\n 1 file changed, 1 insertion(+)")
        self.assertEqual(patch, combined[combined.index("diff --git "):])
        self.assertNotIn("diff --git", stat)
        self.assertNotIn("1 file changed", patch)

    def test_split_binary_diff(self):
        combined = (
            " bin.dat | Bin 0 -> 6 bytes\n"
            " 1 file changed, 0 insertions(+), 0 deletions(-)\n"
            "\n"
            "diff --git a/bin.dat b/bin.dat\n"
            "new file mode 100644\n"
            "index 0000000..d43e6e8\n"
            "Binary files /dev/null and b/bin.dat differ\n"
        )
        stat, patch = split_stat_patch(combined)
        self.assertEqual(
            stat,
            "bin.dat | Bin 0 -> 6 bytes\n 1 file changed, 0 insertions(+), 0 deletions(-)",
        )
        self.assertTrue(patch.startswith("diff --git a/bin.dat b/bin.dat\n"))
        self.assertIn("Binary files /dev/null and b/bin.dat differ\n", patch)
        self.assertNotIn("Bin 0 -> 6 bytes", patch)

    def test_split_colored_combined_output(self):
        colored = (
            " a.txt | 1 \x1b[32m+\x1b[m\n"
            " 1 file changed, 1 insertion(+)\n"
            "\n"
            "\x1b[1mdiff --git a/a.txt b/a.txt\x1b[m\n"
            "\x1b[1mindex 5626abf..814f4a4 100644\x1b[m\n"
            "\x1b[1m--- a/a.txt\x1b[m\n"
            "\x1b[1m+++ b/a.txt\x1b[m\n"
            "\x1b[36m@@ -1 +1,2 @@\x1b[m\n"
            " one\x1b[m\n"
            "\x1b[32m+\x1b[m\x1b[32mtwo\x1b[m\n"
        )
        stat, patch = split_stat_patch(colored)
        self.assertEqual(stat, "a.txt | 1 +\n 1 file changed, 1 insertion(+)")
        self.assertEqual(
            patch,
            "diff --git a/a.txt b/a.txt\n"
            "index 5626abf..814f4a4 100644\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1 +1,2 @@\n"
            " one\n"
            "+two\n",
        )
        self.assertNotIn("\x1b", stat)
        self.assertNotIn("\x1b", patch)

    def test_split_preserves_escape_bytes_in_plain_patch_content(self):
        patch = (
            "diff --git a/a.txt b/a.txt\n"
            "index 1111111..2222222 100644\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+\x1b[31mred\x1b[m\n"
        )
        combined = " a.txt | 1 +\n 1 file changed\n\n" + patch
        stat, out = split_stat_patch(combined)
        self.assertEqual(stat, "a.txt | 1 +\n 1 file changed")
        self.assertEqual(out, patch)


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

    def test_combined_diff_matches_native_git_without_status(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            project, run_dir = self._repo(tmp_path)
            write_file(Path(project["path"]) / "a.txt", "hello\n")
            (Path(project["path"]) / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
            calls = []
            real_run_git = run_git

            def recording_run_git(args, cwd=None, timeout=120, check=False):
                calls.append(list(args))
                return real_run_git(args, cwd=cwd, timeout=timeout, check=check)

            task = self._task(project, project["base_commit"])
            result = finalize_git(task, run_dir, cfg={}, git_runner=recording_run_git)
            self.assertIsNone(result["error"])
            self.assertTrue(any("add" in args and "-A" in args for args in calls))
            self.assertTrue(any(
                "diff" in args and "--cached" in args and "--quiet" in args
                for args in calls
            ))
            self.assertFalse(any("status" in args and "--porcelain" in args for args in calls))
            diff_calls = [
                args for args in calls
                if "diff" in args and "--name-only" not in args and "--cached" not in args
            ]
            self.assertEqual(len(diff_calls), 1)
            self.assertIn("--no-color", diff_calls[0])
            self.assertIn("--stat", diff_calls[0])
            self.assertIn("--patch", diff_calls[0])

            base = project["base_commit"]
            native_stat = run_git(
                ["diff", "--stat", f"{base}..HEAD"], cwd=project["path"],
            ).stdout.strip()
            native_patch = run_git(
                ["diff", "--patch", f"{base}..HEAD"], cwd=project["path"],
            ).stdout
            native_names = [
                line.strip() for line in run_git(
                    ["diff", "--name-only", f"{base}..HEAD"], cwd=project["path"],
                ).stdout.splitlines() if line.strip()
            ]
            self.assertEqual(result["diff_stat"], native_stat)
            self.assertEqual(result["diff_text"], native_patch)
            self.assertEqual(result["changed_files"], native_names)
            self.assertEqual(sorted(result["changed_files"]), ["a.txt", "bin.dat"])
            self.assertEqual(
                (run_dir / "diff.patch").read_text(encoding="utf-8"), native_patch,
            )
            self.assertNotIn("files changed", result["diff_text"])

    def test_finalize_git_no_color_overrides_git_color_config(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            project, run_dir = self._repo(tmp_path)
            run_git(["config", "color.ui", "always"], cwd=project["path"])
            run_git(["config", "color.diff", "always"], cwd=project["path"])
            write_file(Path(project["path"]) / "a.txt", "hello\n")
            task = self._task(project, project["base_commit"])
            result = finalize_git(task, run_dir, cfg={})
            self.assertIsNone(result["error"])
            self.assertEqual(result["changed_files"], ["a.txt"])
            self.assertNotIn("\x1b", result["diff_stat"])
            self.assertNotIn("\x1b", result["diff_text"])
            patch = (run_dir / "diff.patch").read_text(encoding="utf-8")
            self.assertNotIn("\x1b", patch)
            self.assertTrue(result["diff_text"].startswith("diff --git a/a.txt b/a.txt\n"))
            self.assertIn("+hello", result["diff_text"])
            self.assertIn("file changed", result["diff_stat"])
            self.assertEqual(patch, result["diff_text"])
            base = project["base_commit"]
            plain_stat = run_git(
                ["-c", "color.ui=never", "-c", "color.diff=never",
                 "diff", "--stat", f"{base}..HEAD"],
                cwd=project["path"],
            ).stdout.strip()
            plain_patch = run_git(
                ["-c", "color.ui=never", "-c", "color.diff=never",
                 "diff", "--patch", f"{base}..HEAD"],
                cwd=project["path"],
            ).stdout
            self.assertEqual(result["diff_stat"], plain_stat)
            self.assertEqual(result["diff_text"], plain_patch)

    def test_no_changes_skips_commit(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            project, run_dir = self._repo(tmp_path)
            calls = []
            real_run_git = run_git

            def recording_run_git(args, cwd=None, timeout=120, check=False):
                calls.append(list(args))
                return real_run_git(args, cwd=cwd, timeout=timeout, check=check)

            head_before = run_git(
                ["rev-parse", "HEAD"], cwd=project["path"],
            ).stdout.strip()
            task = self._task(project, project["base_commit"])
            result = finalize_git(task, run_dir, cfg={}, git_runner=recording_run_git)
            head_after = run_git(
                ["rev-parse", "HEAD"], cwd=project["path"],
            ).stdout.strip()
            self.assertEqual(head_after, head_before)
            self.assertIsNone(result["error"])
            self.assertEqual(result["changed_files"], [])
            self.assertEqual(result["diff_stat"], "")
            self.assertEqual(result["diff_text"], "")
            self.assertTrue(any(
                "diff" in args and "--cached" in args and "--quiet" in args
                for args in calls
            ))
            self.assertFalse(any("commit" in args for args in calls))
            self.assertFalse(any("status" in args and "--porcelain" in args for args in calls))
            self.assertEqual((run_dir / "diff.patch").read_text(encoding="utf-8"), "")

    def test_cached_diff_error_is_reported_without_commit(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            project, run_dir = self._repo(tmp_path)
            write_file(Path(project["path"]) / "keep.txt", "keep\n")
            calls = []
            real_run_git = run_git

            def fake_run_git(args, cwd=None, timeout=120, check=False):
                calls.append(list(args))
                if "--cached" in args and "--quiet" in args:
                    return SimpleNamespace(returncode=128, stdout="", stderr="cached boom")
                return real_run_git(args, cwd=cwd, timeout=timeout, check=check)

            task = self._task(project, project["base_commit"])
            result = finalize_git(task, run_dir, cfg={}, git_runner=fake_run_git)
            self.assertIn("git diff --cached --quiet failed", result["error"])
            self.assertIn("cached boom", result["error"])
            self.assertFalse(any("commit" in args for args in calls))
            self.assertIn("keep.txt", result["changed_files"])
            self.assertIn("keep.txt", result["diff_stat"])

    def test_combined_diff_failure_reports_git_diff_failed(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            project, run_dir = self._repo(tmp_path)
            write_file(Path(project["path"]) / "keep.txt", "keep\n")
            real_run_git = run_git

            def fake_run_git(args, cwd=None, timeout=120, check=False):
                if "--patch" in args:
                    return SimpleNamespace(returncode=1, stdout="", stderr="diff boom")
                return real_run_git(args, cwd=cwd, timeout=timeout, check=check)

            task = self._task(project, project["base_commit"])
            result = finalize_git(task, run_dir, cfg={}, git_runner=fake_run_git)
            self.assertIn("git diff failed", result["error"])
            self.assertIn("diff boom", result["error"])
            self.assertEqual(result["diff_text"], "")
            self.assertEqual(result["diff_stat"], "")
            self.assertIn("keep.txt", result["changed_files"])
            self.assertEqual((run_dir / "diff.patch").read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
