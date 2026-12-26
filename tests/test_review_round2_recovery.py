import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from helpers import create_project, execute_sql, orch_json, query_rows, submit, temp_dir, wait_dead, wait_task, write_file
from orch import db, integration_scene, process, worker
from orch.config import load_config
from orch.errors import OrchError
from orch.orphan_ops import _remove_run, _remove_worktree, reconcile_orphans
from orch.tasks import submit_task
from orch.util import run_process
from orch.util import run_git


class ProcessFallbackRound2Test(unittest.TestCase):
    def test_run_process_kills_after_tree_fails_on_both_timeout_passes(self):
        class FakeProcess:
            pid = 123
            returncode = None

            def __init__(self):
                self.stdout = io.BytesIO(b"")
                self.stderr = io.BytesIO(b"")
                self.stdin = None
                self.kills = 0
                self.waits = 0

            def poll(self):
                return self.returncode

            def kill(self):
                self.kills += 1
                if self.kills >= 2:
                    self.returncode = 9

            def wait(self, timeout=None):
                self.waits += 1
                if self.waits == 1:
                    raise subprocess.TimeoutExpired("fake", timeout)
                return self.returncode

        proc = FakeProcess()
        with mock.patch("orch.util.subprocess.Popen", return_value=proc), \
             mock.patch("orch.process.process_start_token", return_value="tok"), \
             mock.patch("orch.process.terminate_process_tree_token", return_value=False):
            code, _out, _err, timed_out = run_process(["fake"], timeout=0.001)
        self.assertTrue(timed_out)
        self.assertEqual(code, 9)
        self.assertEqual(proc.kills, 2)

    def test_terminate_owned_uses_tree_when_job_missing_or_fails(self):
        proc = types.SimpleNamespace(pid=5, poll=lambda: None, kill=mock.Mock())
        with mock.patch("orch.process.terminate_process_tree_token", return_value=True) as tree:
            self.assertTrue(process.terminate_owned(proc, "tok", job_handle=None))
            tree.assert_called_once_with(5, "tok")
        with mock.patch("orch.process.terminate_job_handle", return_value=False), \
             mock.patch("orch.process.terminate_process_tree_token", return_value=True) as tree:
            self.assertTrue(process.terminate_owned(proc, "tok", job_handle=1))
            tree.assert_called_once_with(5, "tok")

    def test_taskkill_failure_falls_back_to_verified_token(self):
        completed = mock.Mock(returncode=1, stdout=b"", stderr=b"failed")
        with mock.patch.object(process.os, "name", "nt"), \
             mock.patch.object(process, "process_alive_token", return_value=True), \
             mock.patch.object(process.os.path, "isfile", return_value=True), \
             mock.patch.object(process.subprocess, "run", return_value=completed), \
             mock.patch.object(process, "terminate_process_token", return_value=True) as fallback:
            self.assertTrue(process.terminate_process_tree_token(123, "token"))
            fallback.assert_called_once_with(123, "token")

    @unittest.skipUnless(os.name == "nt", "Windows process tree only")
    def test_windows_real_process_tree_terminates_parent_and_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            child_file = Path(tmp) / "child.pid"
            script = f"import subprocess,sys,time; child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); open({str(child_file)!r},'w').write(str(child.pid)); time.sleep(60)"
            proc = subprocess.Popen([sys.executable, "-c", script])
            child_pid = None
            token = process.process_start_token(proc.pid)
            try:
                deadline = time.time() + 10
                while not child_file.exists() and time.time() < deadline: time.sleep(0.05)
                self.assertTrue(child_file.exists()); child_pid = int(child_file.read_text(encoding="utf-8"))
                self.assertTrue(token)
                self.assertTrue(process.terminate_process_tree_token(proc.pid, token))
                proc.wait(timeout=10)
                wait_dead(child_pid, timeout=10)
                self.assertFalse(process.pid_alive(child_pid))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
                if child_pid and process.pid_alive(child_pid):
                    process.terminate_process_token(child_pid, process.process_start_token(child_pid)); wait_dead(child_pid, timeout=10)


class OrphanRecoveryRound2Test(unittest.TestCase):
    def test_one_cleanup_failure_does_not_stop_next_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db.init_db(home)
            conn = db.connect(home)
            old = 4000
            paths = [home / "runs" / "task_deadbeef", home / "runs" / "task_feedface"]
            for path in paths:
                path.mkdir(parents=True)
                (path / "x").write_text("x", encoding="utf-8")
                os.utime(path, (os.path.getmtime(path) - old, os.path.getmtime(path) - old))
            calls = [0]
            def remove(path):
                calls[0] += 1
                if calls[0] == 1:
                    raise RuntimeError("boom")
                shutil.rmtree(path)
            with mock.patch("orch.orphan_ops.rmtree_readonly", side_effect=remove):
                result = reconcile_orphans(conn, home, grace_sec=1)
            self.assertTrue(result["errors"])
            self.assertIn(str(paths[0]), result["errors"][0])
            self.assertIn(str(paths[1]), result["runs"])
            self.assertFalse(paths[1].exists())
            conn.close()

    def test_git_cleanup_verifies_branch_and_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wt"
            path.mkdir()
            project = {"kind": "git", "path": str(Path(tmp) / "project")}
            result = {"runs": [], "worktrees": [], "errors": []}
            def remove(_project, target, _branch):
                shutil.rmtree(target)
                return True
            def git(args, **_kwargs):
                if args[:2] == ["rev-parse", "--abbrev-ref"]:
                    return types.SimpleNamespace(returncode=0, stdout="task/task_deadbeef-x\n", stderr="")
                if args[:2] == ["branch", "--list"]:
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            with mock.patch("orch.orphan_ops.remove_worktree_and_branch", side_effect=remove), \
                 mock.patch("orch.orphan_ops.run_git", side_effect=git):
                _remove_worktree(path, project, "task_deadbeef", result, Path(tmp))
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["worktrees"], [str(path)])

    def test_git_branch_failure_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wt"
            path.mkdir()
            project = {"kind": "git", "path": str(Path(tmp) / "project")}
            result = {"runs": [], "worktrees": [], "errors": []}
            def git(args, **_kwargs):
                if args[:2] == ["rev-parse", "--abbrev-ref"]:
                    return types.SimpleNamespace(returncode=0, stdout="task/task_deadbeef-x\n", stderr="")
                if args[:2] == ["branch", "--list"]:
                    return types.SimpleNamespace(returncode=0, stdout="  task/task_deadbeef-x\n", stderr="")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            with mock.patch("orch.orphan_ops.remove_worktree_and_branch", return_value=True), \
                 mock.patch("orch.orphan_ops.run_git", side_effect=git):
                _remove_worktree(path, project, "task_deadbeef", result, Path(tmp))
            self.assertFalse(result["worktrees"])
            self.assertTrue(result["errors"])

    def test_grace_marker_and_non_task_directories_are_preserved_then_cleaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db.init_db(home)
            conn = db.connect(home)
            try:
                preparing = home / "runs" / "task_deadbeef"
                preparing.mkdir(parents=True)
                marker = preparing / ".preparing.json"
                marker.write_text(json.dumps({"pid": os.getpid(), "token": process.process_start_token(os.getpid())}), encoding="utf-8")
                old = time.time() - 5000
                os.utime(preparing, (old, old))
                recent = home / "runs" / "task_feedface"
                recent.mkdir(parents=True)
                other = home / "runs" / "keep_me"
                other.mkdir(parents=True)
                kept = reconcile_orphans(conn, home, grace_sec=1)
                self.assertFalse(kept["errors"])
                self.assertTrue(preparing.exists())
                self.assertTrue(recent.exists())
                self.assertTrue(other.exists())
                marker.write_text('{"pid": 999999, "token": "stale"}', encoding="utf-8")
                os.utime(preparing, (old, old))
                cleaned = reconcile_orphans(conn, home, grace_sec=1)
                self.assertIn(str(preparing), cleaned["runs"])
                self.assertFalse(preparing.exists())
            finally:
                conn.close()

    def test_bad_json_markers_are_cleaned_and_other_runs_continue(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db.init_db(home)
            conn = db.connect(home)
            try:
                old = time.time() - 5000
                paths = []
                for index, payload in enumerate(([], None, "x", 123, {"pid": float("inf")})):
                    path = home / "runs" / f"task_{index + 1:08x}"
                    path.mkdir(parents=True)
                    (path / ".preparing.json").write_text(json.dumps(payload), encoding="utf-8")
                    os.utime(path, (old, old))
                    paths.append(path)
                result = reconcile_orphans(conn, home, grace_sec=1)
                self.assertFalse(result["errors"], result)
                self.assertEqual(set(result["runs"]), {str(path) for path in paths})
                self.assertTrue(all(not path.exists() for path in paths))
            finally:
                conn.close()

    def test_db_referenced_old_run_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db.init_db(home)
            conn = db.connect(home)
            try:
                project_id = "proj_reference"
                conn.execute(
                    "INSERT INTO projects (id,name,path,kind,base_ref,created_at) VALUES (?,?,?,?,?,?)",
                    (project_id, "p", str(home), "folder", None, "now"),
                )
                task_id = "task_deadbeef"
                conn.execute(
                    "INSERT INTO tasks (id,project_id,kind,title,task_type,status,created_at,updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (task_id, project_id, "task", "keep", "edit", "done", "now", "now"),
                )
                path = home / "runs" / task_id
                path.mkdir(parents=True)
                os.utime(path, (time.time() - 5000,) * 2)
                result = reconcile_orphans(conn, home, grace_sec=1)
                self.assertNotIn(str(path), result["runs"])
                self.assertTrue(path.exists())
            finally:
                conn.close()

    def test_task_list_triggers_old_run_cleanup(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(parents=True)
            db.init_db(home)
            path = home / "runs" / "task_deadbeef"
            path.mkdir(parents=True)
            os.utime(path, (time.time() - 5000,) * 2)
            data, proc = orch_json(home, ["task", "list"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(data["ok"])
            self.assertFalse(path.exists())

    def test_real_git_orphan_worktree_and_task_branch_are_removed(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "orphan-git", "git")
            conn = db.connect(home)
            try:
                task_id = "task_cafebabe"
                branch = f"task/{task_id}-orphan"
                wt = home / "worktrees" / project["id"] / task_id
                added = run_git(["worktree", "add", "-b", branch, str(wt), "HEAD"], cwd=project["path"])
                self.assertEqual(added.returncode, 0, added.stderr)
                old = time.time() - 5000
                os.utime(wt, (old, old))
                result = reconcile_orphans(conn, home, grace_sec=1)
                self.assertIn(str(wt), result["worktrees"], result)
                self.assertFalse(result["errors"], result)
                self.assertFalse(wt.exists())
                listed = run_git(["worktree", "list", "--porcelain"], cwd=project["path"])
                self.assertNotIn(str(wt.resolve()), listed.stdout)
                branches = run_git(["branch", "--list", branch], cwd=project["path"])
                self.assertEqual(branches.stdout.strip(), "")
            finally:
                conn.close()

    def test_folder_snapshot_orphan_also_removes_run_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "orphan-folder", "folder")
            conn = db.connect(home)
            try:
                task_id = "task_facefeed"
                snapshot = home / "worktrees" / project["id"] / task_id
                snapshot.mkdir(parents=True)
                (snapshot / "x.txt").write_text("x", encoding="utf-8")
                run_dir = home / "runs" / task_id
                run_dir.mkdir(parents=True)
                (run_dir / "isolation.json").write_text("{}", encoding="utf-8")
                old = time.time() - 5000
                os.utime(snapshot, (old, old))
                result = reconcile_orphans(conn, home, grace_sec=1)
                self.assertIn(str(snapshot), result["worktrees"], result)
                self.assertFalse(result["errors"], result)
                self.assertFalse(snapshot.exists())
                self.assertFalse(run_dir.exists())
            finally:
                conn.close()

    def test_continue_keeps_retry_count_at_zero(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "continue-retry", "git")
            first = write_file(root / "first.txt", "MOCK_FINAL FIRST\n")
            response, _ = submit(home, project["id"], "continue", first)
            task_id = response["task_id"]
            self.assertEqual(wait_task(home, task_id)["status"], "done")
            self.assertEqual(query_rows(home, "SELECT retry_count FROM tasks WHERE id = ?", (task_id,))[0]["retry_count"], 0)
            second = write_file(root / "second.txt", "MOCK_FINAL SECOND\n")
            continued, _ = orch_json(home, ["task", "continue", task_id, "--prompt-file", str(second)])
            self.assertEqual(wait_task(home, task_id)["status"], "done")
            self.assertEqual(continued["turn_no"], 2)
            self.assertEqual(query_rows(home, "SELECT retry_count FROM tasks WHERE id = ?", (task_id,))[0]["retry_count"], 0)

    def test_retry_increments_retry_count_once(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "retry-count", "git")
            first = write_file(root / "first.txt", "MOCK_EXIT 3\nMOCK_FINAL FAILED\n")
            response, _ = submit(home, project["id"], "retry", first)
            task_id = response["task_id"]
            self.assertEqual(wait_task(home, task_id)["status"], "failed")
            second = write_file(root / "second.txt", "MOCK_FINAL RETRIED\n")
            retried, _ = orch_json(home, ["task", "retry", task_id, "--prompt-file", str(second)])
            self.assertEqual(wait_task(home, task_id)["status"], "done")
            self.assertEqual(retried["task_id"], task_id)
            self.assertEqual(query_rows(home, "SELECT retry_count FROM tasks WHERE id = ?", (task_id,))[0]["retry_count"], 1)

    def test_git_ignored_and_info_exclude_files_fail_readonly_task(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "ignored-readonly", "git")
            project_path = Path(project["path"])
            write_file(project_path / ".gitignore", "ignored.txt\n")
            write_file(project_path / "tracked.txt", "base\n")
            run_git(["add", ".gitignore", "tracked.txt"], cwd=project["path"])
            committed = run_git(
                ["-c", "user.name=orch", "-c", "user.email=orch@local", "commit", "-m", "fixtures"],
                cwd=project["path"],
            )
            self.assertEqual(committed.returncode, 0, committed.stderr)
            write_file(project_path / ".git" / "info" / "exclude", "local.txt\n")
            prompt = write_file(
                root / "prompt.txt",
                "MOCK_WRITE ignored.txt ignored\n"
                "MOCK_WRITE local.txt local\n"
                "MOCK_WRITE tracked.txt changed\n",
            )
            response, _ = submit(
                home, project["id"], "ignored readonly", prompt,
                extra=["--permission", "read-only"],
            )
            status = wait_task(home, response["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "readonly_violation")
            result, _ = orch_json(home, ["task", "result", response["task_id"], "--full"])
            self.assertTrue({"ignored.txt", "local.txt", "tracked.txt"}.issubset(set(result["changed_files"])))

    def test_prepare_failure_removes_marker_and_empty_run_directory(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "prepare-fail", "git")
            prompt = write_file(root / "prompt.txt", "MOCK_FINAL never\n")
            args = types.SimpleNamespace(
                project=project["id"], title="prepare fail", agent="mock",
                prompt_file=str(prompt), task_type="review", permission="read-only",
                parent_task=None, priority=None, base_ref=None, timeout=None, scope=None,
            )
            conn = db.connect(home)
            try:
                with mock.patch("orch.tasks.new_id", return_value="task_deadbeef"), \
                     mock.patch("orch.tasks.prepare_isolation", side_effect=OrchError("snapshot_failed", "bad symlink")):
                    with self.assertRaises(OrchError):
                        submit_task(conn, load_config(home), home, args)
                self.assertFalse((home / "runs" / "task_deadbeef").exists())
                self.assertFalse((home / "runs" / "task_deadbeef" / ".preparing.json").exists())
            finally:
                conn.close()


class OwnershipLostRound2Test(unittest.TestCase):
    def _task_data(self, run_dir):
        task = {
            "id": "task_deadbeef", "project_id": "project", "agent_id": "mock",
            "permission": "workspace-write", "status": "running", "active_turn_id": "turn_deadbe",
            "worktree_path": None, "branch": None, "base_commit": None,
            "agent_session_id": None, "timeout_sec": 10,
        }
        turn = {"id": "turn_deadbe", "turn_no": 1, "run_dir": str(run_dir), "status": "running"}
        return task, turn

    def test_early_ownership_loss_writes_meta_without_db_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            task, turn = self._task_data(Path(tmp) / "run")
            project = {"id": "project", "kind": "git", "path": tmp}
            adapter = types.SimpleNamespace(kind="mock")
            conn = mock.Mock()
            with mock.patch.object(worker.db, "fetchone", side_effect=[project, {"status": "running"}, {"status": "running"}]), \
                 mock.patch.object(worker, "load_agent", return_value={}), \
                 mock.patch.object(worker, "create_adapter", return_value=adapter), \
                 mock.patch.object(worker, "owns_turn", return_value=False), \
                 mock.patch.object(worker, "write_meta") as write:
                worker._execute(conn, {}, tmp, task, turn, "prompt")
            meta = write.call_args.args[1]
            self.assertEqual(meta["status"], "ownership_lost")
            self.assertEqual(meta["error_code"], "ownership_lost")
            self.assertIn(meta["kill_protection"], {"job", "degraded", "token"})
            self.assertFalse(meta["output_truncated"])
            conn.execute.assert_not_called()

    def test_setup_ownership_loss_writes_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            task, turn = self._task_data(Path(tmp) / "run")
            project = {"id": "project", "kind": "git", "path": tmp}
            adapter = types.SimpleNamespace(kind="mock")
            conn = mock.Mock()
            with mock.patch.object(worker.db, "fetchone", side_effect=[project, {"status": "running"}, {"status": "running"}]), \
                 mock.patch.object(worker, "load_agent", return_value={}), \
                 mock.patch.object(worker, "create_adapter", return_value=adapter), \
                 mock.patch.object(worker, "owns_turn", side_effect=[True, False]), \
                 mock.patch.object(worker, "_run_setup", return_value=(True, None)), \
                 mock.patch.object(worker, "write_meta") as write:
                worker._execute(conn, {}, tmp, task, turn, "prompt")
            meta = write.call_args.args[1]
            self.assertEqual(meta["error_code"], "ownership_lost")
            self.assertIn(meta["kill_protection"], {"job", "degraded", "token"})
            self.assertFalse(meta["output_truncated"])

    def test_prompt_missing_meta_contains_protection_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            task, turn = self._task_data(Path(tmp) / "run")
            project = {"id": "project", "kind": "git", "path": tmp}
            adapter = types.SimpleNamespace(kind="mock")
            conn = mock.Mock()
            with mock.patch.object(worker.db, "fetchone", return_value=project), \
                 mock.patch.object(worker, "load_agent", return_value={}), \
                 mock.patch.object(worker, "create_adapter", return_value=adapter), \
                 mock.patch.object(worker, "owns_turn", return_value=True), \
                 mock.patch.object(worker, "_finish_db"), \
                 mock.patch.object(worker, "write_meta") as write:
                worker._execute(conn, {}, tmp, task, turn, "")
            meta = write.call_args.args[1]
            self.assertIn(meta["kill_protection"], {"job", "degraded", "token"})
            self.assertFalse(meta["output_truncated"])


class IntegrationCleanupRound2Test(unittest.TestCase):
    def test_remove_failure_fallback_and_registered_path_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            (wt / "readonly.txt").write_text("x", encoding="utf-8")
            os.chmod(wt / "readonly.txt", 0o400)
            calls = []
            def runner(args, **_kwargs):
                calls.append(args)
                if args[:3] == ["worktree", "remove", "--force"]:
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="remove failed")
                if args[:3] == ["worktree", "list", "--porcelain"]:
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                if args[:2] == ["rev-parse", "--verify"]:
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            integration_scene.cleanup_integration_scene(tmp, [wt], None, git_runner=runner)
            self.assertFalse(wt.exists())
            self.assertTrue(any(args[:2] == ["worktree", "list"] for args in calls))

    def test_registered_path_after_prune_is_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            def runner(args, **_kwargs):
                if args[:3] == ["worktree", "remove", "--force"]:
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                if args[:3] == ["worktree", "list", "--porcelain"]:
                    return types.SimpleNamespace(returncode=0, stdout=f"worktree {wt}\n", stderr="")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            with self.assertRaises(OrchError) as ctx:
                integration_scene.cleanup_integration_scene(tmp, [wt], None, git_runner=runner)
            self.assertEqual(ctx.exception.code, "integration_failed")


if __name__ == "__main__":
    unittest.main()
