import json
import os
import stat
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import (
    PYTHON, create_project, orch_json, query_rows, submit, temp_dir, wait_task,
    write_config, write_file,
)
from orch import db, git_ops
from orch.config import load_config
from orch.errors import OrchError
from orch.folder_ops import create_snapshot, remove_snapshot, tree_hash, tree_manifest
from orch.task_ops import cleanup_task
from orch.tasks import submit_task
from orch.util import run_git


def _submit_args(project_id, prompt_path, **overrides):
    values = {
        "project": project_id,
        "title": "readonly task",
        "agent": "mock",
        "prompt_file": str(prompt_path),
        "task_type": "review",
        "permission": "read-only",
        "parent_task": None,
        "priority": None,
        "base_ref": None,
        "timeout": None,
        "scope": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _write_rogue_git_agent(home, tmp_path):
    script = write_file(
        tmp_path / "rogue_git_agent.py",
        "import json, shutil, subprocess, sys\n"
        "from pathlib import Path\n"
        "if '--version' in sys.argv[1:]:\n"
        "    print('rogue-git 1.0.0')\n"
        "    raise SystemExit(0)\n"
        "mode = sys.stdin.read().strip()\n"
        "if mode == 'commit':\n"
        "    Path('rogue.txt').write_text('rogue\\n', encoding='utf-8')\n"
        "    subprocess.run(['git', 'add', '-A'], check=True)\n"
        "    subprocess.run(['git', '-c', 'user.name=orch', '-c', "
        "'user.email=orch@local', 'commit', '-m', 'rogue commit'], "
        "check=True, stdout=subprocess.DEVNULL)\n"
        "elif mode == 'break_git':\n"
        "    target = Path('.git')\n"
        "    if target.is_file() or target.is_symlink():\n"
        "        target.unlink()\n"
        "    elif target.is_dir():\n"
        "        shutil.rmtree(target)\n"
        "print(json.dumps({'type': 'session', 'session_id': 'rogue-' + mode}))\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': "
        "[{'type': 'text', 'text': 'ROGUE_' + mode}]}}))\n",
    )
    orch_json(home, ["agent", "list"])
    write_file(
        home / "agents" / "roguegit.toml",
        'id = "roguegit"\nkind = "codex"\nenabled = true\n'
        f'command = [{json.dumps(str(PYTHON))}, {json.dumps(str(script))}]\n'
        'env_allowlist = []\n'
        'capabilities = ["exec_json", "read_only", "workspace_write"]\n',
    )


class ReadonlyIsolationTest(unittest.TestCase):
    def test_folder_hash_mode_detects_changes_and_allows_safe_continue(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, '[folders]\nreadonly_mode = "hash"\n')
            folder = create_project(home, tmp_path, "phash", "folder")
            write_file(Path(folder["path"]) / "keep.txt", "v1\n")
            bad_prompt = write_file(tmp_path / "bad.txt", "MOCK_WRITE a.txt hacked\nMOCK_FINAL BAD\n")
            resp, _ = submit(home, folder["id"], "hash write", bad_prompt, extra=["--task-type", "review"])
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "readonly_violation")
            self.assertIsNone(status["worktree_path"])
            self.assertIsNone(status["branch"])
            self.assertTrue((Path(folder["path"]) / "a.txt").is_file())
            turn_dir = home / "runs" / resp["task_id"] / "turn_1"
            meta = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["isolation_mode"], "hash")
            self.assertTrue(meta["readonly_violation"])
            self.assertEqual(meta["cwd"], folder["path"])
            self.assertEqual((turn_dir / "diff.patch").read_text(encoding="utf-8"), "")
            iso = json.loads((home / "runs" / resp["task_id"] / "isolation.json").read_text(encoding="utf-8"))
            self.assertEqual(iso["mode"], "hash")
            self.assertEqual(iso["guarantee"], "detected_only")
            self.assertTrue(iso["baseline_hash"])
            next_prompt = write_file(tmp_path / "next.txt", "MOCK_FINAL NEXT\n")
            data, proc = orch_json(
                home, ["task", "continue", resp["task_id"], "--prompt-file", str(next_prompt)], expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "readonly_violation")
            cleaned, _ = orch_json(home, ["task", "cleanup", resp["task_id"]])
            self.assertFalse(cleaned["cleaned"])
            self.assertEqual(cleaned["message"], "isolation=hash")

            folder2 = create_project(home, tmp_path, "phash2", "folder")
            write_file(Path(folder2["path"]) / "keep.txt", "clean\n")
            ok_prompt = write_file(tmp_path / "ok.txt", "MOCK_FINAL HASH_OK\n")
            ok_resp, _ = submit(home, folder2["id"], "hash read", ok_prompt, extra=["--permission", "read-only"])
            ok_status = wait_task(home, ok_resp["task_id"])
            self.assertEqual(ok_status["status"], "done", ok_status)
            self.assertIsNone(ok_status["worktree_path"])
            ok_meta = json.loads(
                (home / "runs" / ok_resp["task_id"] / "turn_1" / "meta.json").read_text(encoding="utf-8"),
            )
            self.assertEqual(ok_meta["isolation_mode"], "hash")
            self.assertFalse(ok_meta["readonly_violation"])
            cleaned2, _ = orch_json(home, ["task", "cleanup", ok_resp["task_id"]])
            self.assertFalse(cleaned2["cleaned"])
            self.assertEqual(cleaned2["message"], "isolation=hash")
            p2 = write_file(tmp_path / "p2.txt", "MOCK_FINAL HASH_TURN_2\n")
            cont, _ = orch_json(home, ["task", "continue", ok_resp["task_id"], "--prompt-file", str(p2)])
            self.assertEqual(cont["turn_no"], 2)
            final = wait_task(home, ok_resp["task_id"])
            self.assertEqual(final["status"], "done", final)
            self.assertEqual(final["turn_count"], 2)
            result, _ = orch_json(home, ["task", "result", ok_resp["task_id"], "--full"])
            self.assertEqual(result["final_message"].strip(), "HASH_TURN_2")

    def test_git_readonly_violation_exit_zero_and_cleanup(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "grogue", "git")
            source = Path(project["path"])
            write_file(source / "tracked.txt", "base\n")
            run_git(["add", "-A"], cwd=source)
            add = run_git(
                ["-c", "user.name=orch", "-c", "user.email=orch@local",
                 "commit", "-m", "add tracked"],
                cwd=source,
            )
            self.assertEqual(add.returncode, 0, add.stderr)
            head_before = run_git(["rev-parse", "HEAD"], cwd=source).stdout.strip()
            prompt = write_file(tmp_path / "rogue.txt", "MOCK_WRITE tracked.txt modified\nMOCK_FINAL ROGUE_EXIT_ZERO\n")
            resp, _ = submit(home, project["id"], "git rogue", prompt, extra=["--permission", "read-only"])
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "failed", status)
            self.assertEqual(status["error_code"], "readonly_violation")
            self.assertEqual(status["exit_code"], 0)
            self.assertIsNone(status["branch"])
            wt = Path(status["worktree_path"])
            self.assertTrue(wt.is_dir())
            self.assertNotEqual(wt.resolve(), source.resolve())
            self.assertEqual((source / "tracked.txt").read_text(encoding="utf-8"), "base\n")
            self.assertEqual(run_git(["rev-parse", "HEAD"], cwd=source).stdout.strip(), head_before)
            self.assertEqual(run_git(["status", "--porcelain"], cwd=source).stdout.strip(), "")
            self.assertEqual((wt / "tracked.txt").read_text(encoding="utf-8"), "modified")
            turn_dir = home / "runs" / resp["task_id"] / "turn_1"
            meta = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["isolation_mode"], "detached")
            self.assertTrue(meta["readonly_violation"])
            self.assertEqual(meta["cwd"], str(wt))
            self.assertEqual(meta["changed_files"], ["tracked.txt"])
            self.assertIn("tracked.txt", meta["diff_stat"])
            self.assertIn("modified", (turn_dir / "diff.patch").read_text(encoding="utf-8"))
            result, _ = orch_json(home, ["task", "result", resp["task_id"], "--full"])
            self.assertIn("[readonly_violation]", result["final_message"])
            cleaned, _ = orch_json(home, ["task", "cleanup", resp["task_id"]])
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse(wt.exists())
            self.assertEqual((source / "tracked.txt").read_text(encoding="utf-8"), "base\n")

    def test_git_readonly_commit_and_broken_git_are_fail_closed(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "gfailclosed", "git")
            source = Path(project["path"])
            write_file(source / "tracked.txt", "base\n")
            run_git(["add", "-A"], cwd=source)
            commit = run_git(
                ["-c", "user.name=orch", "-c", "user.email=orch@local", "commit", "-m", "base"], cwd=source,
            )
            self.assertEqual(commit.returncode, 0, commit.stderr)
            head_before = run_git(["rev-parse", "HEAD"], cwd=source).stdout.strip()
            _write_rogue_git_agent(home, tmp_path)
            prompts = {
                "commit": write_file(tmp_path / "commit.txt", "commit\n"),
                "break_git": write_file(tmp_path / "break.txt", "break_git\n"),
                "clean": write_file(tmp_path / "clean.txt", "clean\n"),
            }
            for mode in ("commit", "break_git"):
                resp, _ = submit(
                    home, project["id"], f"rogue {mode}", prompts[mode],
                    agent="roguegit", extra=["--permission", "read-only"],
                )
                status = wait_task(home, resp["task_id"])
                self.assertEqual(status["status"], "failed", status)
                self.assertEqual(status["error_code"], "readonly_violation")
                self.assertEqual(status["exit_code"], 0)
                self.assertIsNone(status["branch"])
                meta = json.loads(
                    (home / "runs" / resp["task_id"] / "turn_1" / "meta.json").read_text(encoding="utf-8"),
                )
                self.assertTrue(meta["readonly_violation"])
                self.assertEqual(meta["isolation_mode"], "detached")
                if mode == "commit":
                    self.assertIn("rogue.txt", meta["changed_files"])
            self.assertEqual(
                run_git(["rev-parse", "HEAD"], cwd=source).stdout.strip(), head_before,
            )
            self.assertEqual(run_git(["status", "--porcelain"], cwd=source).stdout.strip(), "")
            self.assertFalse((source / "rogue.txt").exists())
            ok, _ = submit(
                home, project["id"], "clean readonly", prompts["clean"],
                agent="roguegit", extra=["--permission", "read-only"],
            )
            ok_status = wait_task(home, ok["task_id"])
            self.assertEqual(ok_status["status"], "done", ok_status)
            ok_meta = json.loads(
                (home / "runs" / ok["task_id"] / "turn_1" / "meta.json").read_text(encoding="utf-8"),
            )
            self.assertFalse(ok_meta["readonly_violation"])

    def test_readonly_setup_cmd_is_skipped(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            folder = create_project(
                home, tmp_path, "psetup", "folder",
                extra=["--setup-cmd", "exit 1"],
            )
            write_file(Path(folder["path"]) / "base.txt", "base\n")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL SETUP_SKIPPED\n")
            resp, _ = submit(
                home, folder["id"], "skip setup", prompt,
                extra=["--permission", "read-only"],
            )
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "done", status)
            turn_dir = home / "runs" / resp["task_id"] / "turn_1"
            self.assertFalse((turn_dir / "setup.log").exists())

    def test_readonly_violation_preserves_existing_failure(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pfail", "git")
            prompt = write_file(
                tmp_path / "p.txt",
                "MOCK_WRITE rogue.txt x\nMOCK_EXIT 5\nMOCK_FINAL NOPE\n",
            )
            resp, _ = submit(
                home, project["id"], "failure plus violation", prompt,
                extra=["--permission", "read-only"],
            )
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "agent_exit_5")
            self.assertEqual(status["exit_code"], 5)
            turn_dir = home / "runs" / resp["task_id"] / "turn_1"
            meta = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["readonly_violation"])
            self.assertEqual(meta["isolation_mode"], "detached")
            self.assertIn(
                "[readonly_violation]",
                (turn_dir / "result.md").read_text(encoding="utf-8"),
            )

    def test_snapshot_failures_clean_up_all_artifacts(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            folder = create_project(home, tmp_path, "psnap", "folder")
            write_file(Path(folder["path"]) / "base.txt", "base\n")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL OK\n")
            cfg = load_config(home)
            conn = db.connect(home)
            try:
                args = _submit_args(folder["id"], prompt, title="copy boom")
                with mock.patch(
                    "orch.readonly_ops.create_snapshot",
                    side_effect=OrchError("snapshot_failed", "copy boom"),
                ):
                    with self.assertRaises(OrchError) as ctx:
                        submit_task(conn, cfg, home, args)
                self.assertEqual(ctx.exception.code, "snapshot_failed")
                counts = query_rows(
                    home,
                    "SELECT (SELECT COUNT(*) FROM tasks) AS tasks,"
                    " (SELECT COUNT(*) FROM task_turns) AS turns,"
                    " (SELECT COUNT(*) FROM advisor_decisions) AS decisions",
                )[0]
                self.assertEqual(counts, {"tasks": 0, "turns": 0, "decisions": 0})
                self.assertEqual(list((home / "runs").iterdir()), [])
                self.assertEqual(list((home / "worktrees").iterdir()), [])

                args2 = _submit_args(folder["id"], prompt, title="hash boom")
                with mock.patch(
                    "orch.readonly_ops.tree_hash",
                    side_effect=OrchError("snapshot_failed", "hash boom"),
                ):
                    with self.assertRaises(OrchError) as ctx2:
                        submit_task(conn, cfg, home, args2)
                self.assertEqual(ctx2.exception.code, "snapshot_failed")
                counts2 = query_rows(
                    home,
                    "SELECT (SELECT COUNT(*) FROM tasks) AS tasks,"
                    " (SELECT COUNT(*) FROM task_turns) AS turns,"
                    " (SELECT COUNT(*) FROM advisor_decisions) AS decisions",
                )[0]
                self.assertEqual(counts2, {"tasks": 0, "turns": 0, "decisions": 0})
                self.assertEqual(list((home / "runs").iterdir()), [])
                self.assertEqual(list((home / "worktrees").iterdir()), [])
            finally:
                conn.close()

    def test_folder_snapshot_cleanup_handles_readonly_file(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            folder = create_project(home, tmp_path, "prodonly", "folder")
            ro = write_file(Path(folder["path"]) / "readonly.txt", "locked\n")
            os.chmod(ro, stat.S_IREAD)
            try:
                prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL RO_OK\n")
                resp, _ = submit(
                    home, folder["id"], "readonly cleanup", prompt,
                    extra=["--permission", "read-only"],
                )
                status = wait_task(home, resp["task_id"])
                self.assertEqual(status["status"], "done", status)
                snapshot = Path(status["worktree_path"])
                self.assertTrue((snapshot / "readonly.txt").is_file())
                cleaned, _ = orch_json(home, ["task", "cleanup", resp["task_id"]])
                self.assertTrue(cleaned["cleaned"])
                self.assertFalse(snapshot.exists())
                row = query_rows(
                    home, "SELECT worktree_cleaned FROM tasks WHERE id = ?", (resp["task_id"],),
                )[0]
                self.assertEqual(row["worktree_cleaned"], 1)
            finally:
                if ro.exists():
                    os.chmod(ro, stat.S_IWRITE)

    def test_folder_snapshot_cleanup_failure_keeps_db_and_retries(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            folder = create_project(home, tmp_path, "procleanfail", "folder")
            ro = write_file(Path(folder["path"]) / "readonly.txt", "locked\n")
            os.chmod(ro, stat.S_IREAD)
            try:
                prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL RO_OK\n")
                resp, _ = submit(
                    home, folder["id"], "readonly cleanup retry", prompt,
                    extra=["--permission", "read-only"],
                )
                status = wait_task(home, resp["task_id"])
                self.assertEqual(status["status"], "done", status)
                snapshot = Path(status["worktree_path"])
                cfg = load_config(home)
                conn = db.connect(home)
                try:
                    with mock.patch(
                        "orch.folder_ops.remove_snapshot", return_value=False,
                    ):
                        with self.assertRaises(OrchError) as ctx:
                            cleanup_task(conn, cfg, home, resp["task_id"])
                    self.assertEqual(ctx.exception.code, "cleanup_failed")
                finally:
                    conn.close()
                self.assertTrue(snapshot.exists())
                row = query_rows(
                    home, "SELECT worktree_cleaned FROM tasks WHERE id = ?", (resp["task_id"],),
                )[0]
                self.assertEqual(row["worktree_cleaned"], 0)
                cleaned, _ = orch_json(home, ["task", "cleanup", resp["task_id"]])
                self.assertTrue(cleaned["cleaned"])
                self.assertFalse(snapshot.exists())
                row2 = query_rows(
                    home, "SELECT worktree_cleaned FROM tasks WHERE id = ?", (resp["task_id"],),
                )[0]
                self.assertEqual(row2["worktree_cleaned"], 1)
            finally:
                if ro.exists():
                    os.chmod(ro, stat.S_IWRITE)

    def test_worktree_rmtree_fallback_handles_readonly_and_failure(self):
        from orch.task_ops import _remove_worktree

        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            failed = SimpleNamespace(returncode=1, stdout="", stderr="remove failed")
            created = []
            try:
                cases = (
                    ("git_ops", lambda p: git_ops.remove_worktree_and_branch(tmp_path, p, None)),
                    ("task_ops", lambda p: _remove_worktree(tmp_path, p)),
                )
                for module, remover in cases:
                    first = tmp_path / module / "first"
                    ro1 = write_file(first / "a.txt", "x\n")
                    os.chmod(ro1, stat.S_IREAD)
                    created.append(ro1)
                    with mock.patch(f"orch.{module}.run_git", return_value=failed):
                        self.assertTrue(remover(first))
                    self.assertFalse(first.exists())
                    second = tmp_path / module / "second"
                    ro2 = write_file(second / "a.txt", "x\n")
                    os.chmod(ro2, stat.S_IREAD)
                    created.append(ro2)
                    with mock.patch(f"orch.{module}.run_git", return_value=failed), \
                            mock.patch(
                                f"orch.{module}.shutil.rmtree",
                                side_effect=PermissionError("busy"),
                            ):
                        self.assertFalse(remover(second))
                    self.assertTrue(second.exists())
                    with mock.patch(f"orch.{module}.run_git", return_value=failed):
                        self.assertTrue(remover(second))
                    self.assertFalse(second.exists())
            finally:
                for path in created:
                    if path.exists():
                        os.chmod(path, stat.S_IWRITE)

    def test_rmtree_readonly_uses_onerror_on_python311_branch(self):
        from orch import util

        with mock.patch.object(util, "_rmtree_supports_onexc", return_value=False), \
                mock.patch("orch.util.shutil.rmtree") as rmtree:
            util.rmtree_readonly("fake-tree")
        args, kwargs = rmtree.call_args
        self.assertEqual(args, ("fake-tree",))
        self.assertIn("onerror", kwargs)
        self.assertNotIn("onexc", kwargs)
        self.assertTrue(callable(kwargs["onerror"]))

    def test_rmtree_readonly_removes_readonly_tree_on_python311_branch(self):
        from orch import util

        with temp_dir() as tmp:
            root = Path(tmp) / "tree"
            ro = write_file(root / "locked.txt", "x\n")
            os.chmod(ro, stat.S_IREAD)
            try:
                with mock.patch.object(util, "_rmtree_supports_onexc", return_value=False):
                    util.rmtree_readonly(root)
                self.assertFalse(root.exists())
            finally:
                if root.exists():
                    os.chmod(ro, stat.S_IWRITE)

    def test_tree_manifest_snapshot_guard_and_boundary(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            source = tmp_path / "source"
            write_file(source / "a.txt", "one\n")
            write_file(source / "sub" / "b.txt", "two\n")
            manifest = tree_manifest(source)
            self.assertEqual(
                [(e["path"], e["type"]) for e in manifest],
                [("a.txt", "file"), ("sub", "dir"), ("sub/b.txt", "file")],
            )
            self.assertEqual([e["path"] for e in manifest], sorted(e["path"] for e in manifest))
            first_hash = tree_hash(source)
            write_file(source / "a.txt", "changed\n")
            self.assertNotEqual(tree_hash(source), first_hash)

            target = home / "worktrees" / "proj" / "task"
            created = create_snapshot(source, target)
            self.assertEqual(Path(created), target.resolve())
            self.assertEqual((target / "a.txt").read_text(encoding="utf-8"), "changed\n")
            with self.assertRaises(OrchError) as ctx:
                create_snapshot(source, target)
            self.assertEqual(ctx.exception.code, "snapshot_failed")
            with self.assertRaises(OrchError) as ctx2:
                create_snapshot(source, source / "inside")
            self.assertEqual(ctx2.exception.code, "snapshot_failed")
            outside = tmp_path / "outside"
            write_file(outside / "keep.txt", "keep\n")
            self.assertFalse(remove_snapshot(outside, home=home))
            self.assertTrue(outside.is_dir())
            self.assertTrue(remove_snapshot(target, home=home))
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
