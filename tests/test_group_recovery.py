import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import (
    create_project, execute_sql, orch_json, query_rows, submit, temp_dir, wait_task,
    write_file,
)
from orch import db
from orch.config import load_config
from orch.errors import OrchError
from orch.group_lock import lock_dir_for
from orch.integration import integrate_group, update_group_fenced
from orch.integration_scene import diff_artifacts, input_fingerprint
from orch.util import GIT_IDENTITY, run_git


def _new_group(home, tmp_path, name, extra=None, kind="git"):
    project = create_project(home, tmp_path, name, kind, extra=extra)
    group, _ = orch_json(
        home, ["task", "group", "--project", project["id"], "--title", name],
    )
    return project, group["group_id"]


def _submit_child(home, tmp_path, project_id, gid, name, content, extra=None):
    prompt = write_file(tmp_path / f"{name}.txt", content)
    args = ["--parent-task", gid] + list(extra or [])
    resp, _ = submit(home, project_id, name, prompt, extra=args)
    return resp["task_id"]


def _wait_done(home, *task_ids):
    for task_id in task_ids:
        status = wait_task(home, task_id)
        assert status["status"] == "done", status


def _commit(wt, message):
    proc = run_git(
        GIT_IDENTITY + ["add", "-A"], cwd=wt, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    proc = run_git(
        GIT_IDENTITY + ["commit", "-m", message], cwd=wt, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


class GroupReadonlyIntegrationTest(unittest.TestCase):
    def test_mixed_readonly_and_writable_children(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(home, tmp_path, "pmixed")
            writable = _submit_child(
                home, tmp_path, project["id"], gid, "write",
                "MOCK_WRITE a.txt AAA\nMOCK_FINAL W\n",
            )
            readonly = _submit_child(
                home, tmp_path, project["id"], gid, "review",
                "MOCK_FINAL REVIEW\n", extra=["--task-type", "review"],
            )
            _wait_done(home, writable, readonly)
            ro_status, _ = orch_json(home, ["task", "status", readonly])
            ro_wt = Path(ro_status["worktree_path"])
            self.assertIsNone(ro_status["branch"])
            self.assertTrue(ro_wt.is_dir())

            integ, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(integ["status"], "verified", integ)
            self.assertEqual(integ["skipped_readonly"], [readonly])
            child_map = {item["id"]: item for item in integ["children"]}
            self.assertEqual(
                child_map[readonly]["integration"], "skipped_readonly",
            )
            self.assertIsNone(child_map[readonly]["branch"])
            self.assertNotIn("integration", child_map[writable])
            self.assertFalse((ro_wt / "a.txt").exists())
            self.assertFalse((Path(project["path"]) / "a.txt").exists())
            self.assertEqual(
                (Path(integ["worktree_path"]) / "a.txt").read_text(encoding="utf-8"),
                "AAA",
            )
            result_file = json.loads(
                (home / "runs" / gid / "integration_result.json").read_text(encoding="utf-8"),
            )
            self.assertEqual(result_file["skipped_readonly"], [readonly])
            self.assertTrue(result_file["input_fingerprint"])
            result, _ = orch_json(home, ["task", "result", gid])
            self.assertEqual(result["skipped_readonly"], [readonly])
            self.assertEqual(result["input_fingerprint"], result_file["input_fingerprint"])

    def test_all_readonly_group_idempotent_and_stale(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(
                home, tmp_path, "proonly", extra=["--verify-cmd", "exit /b 1"],
            )
            child = _submit_child(
                home, tmp_path, project["id"], gid, "research",
                "MOCK_FINAL RESEARCH\n", extra=["--task-type", "research"],
            )
            _wait_done(home, child)

            integ, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(integ["status"], "verified", integ)
            self.assertEqual(integ["verify_status"], "skipped")
            self.assertEqual(integ["note"], "no_integrable_changes")
            self.assertIsNone(integ["error_code"])
            self.assertIsNone(integ["branch"])
            self.assertIsNone(integ["worktree_path"])
            self.assertEqual(integ["conflict_files"], [])
            self.assertEqual(integ["changed_files"], [])
            self.assertEqual(integ["diff_stat"], "")
            self.assertEqual(integ["skipped_readonly"], [child])
            self.assertTrue(integ["input_fingerprint"])
            row = query_rows(
                home,
                "SELECT status, error_code, verify_status, conflict_files, branch,"
                " worktree_path, base_commit, integration_run_id, worktree_cleaned"
                " FROM tasks WHERE id = ?", (gid,),
            )[0]
            self.assertEqual(row, {
                "status": "verified", "error_code": None, "verify_status": "skipped",
                "conflict_files": "[]", "branch": None, "worktree_path": None,
                "base_commit": None, "integration_run_id": None, "worktree_cleaned": 0,
            })
            branch = run_git(
                ["rev-parse", "--verify", f"refs/heads/integration/{gid}"],
                cwd=project["path"],
            )
            self.assertNotEqual(branch.returncode, 0)
            self.assertFalse(
                (home / "worktrees" / project["id"] / f"integration-{gid}").exists(),
            )
            for name in ("integration_result.json", "result.md"):
                self.assertTrue((home / "runs" / gid / name).is_file())
            result, _ = orch_json(home, ["task", "result", gid])
            self.assertEqual(result["note"], "no_integrable_changes")
            self.assertEqual(result["skipped_readonly"], [child])
            self.assertEqual(result["input_fingerprint"], integ["input_fingerprint"])

            again, _ = orch_json(home, ["task", "integrate", gid])
            self.assertTrue(again["idempotent"])
            self.assertEqual(again["status"], "verified")

            execute_sql(
                home, "UPDATE tasks SET updated_at = ? WHERE id = ?",
                ("2099-01-01T00:00:00Z", child),
            )
            stale, _ = orch_json(home, ["task", "integrate", gid], expect_ok=False)
            self.assertEqual(stale["error"]["code"], "integration_stale")
            status, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status["status"], "verified")

    def test_folder_all_readonly_group_verified_idempotent_and_stale(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(home, tmp_path, "pfolderro", kind="folder")
            write_file(Path(project["path"]) / "keep.txt", "base\n")
            child = _submit_child(
                home, tmp_path, project["id"], gid, "research",
                "MOCK_FINAL FOLDER_RO\n", extra=["--task-type", "research"],
            )
            _wait_done(home, child)
            group_row = query_rows(home, "SELECT * FROM tasks WHERE id = ?", (gid,))[0]
            child_rows = query_rows(
                home, "SELECT * FROM tasks WHERE parent_task_id = ?", (gid,),
            )
            with mock.patch("orch.integration_scene.run_git") as git_runner:
                fp = input_fingerprint(None, project, group_row, child_rows)
            self.assertEqual(git_runner.call_count, 0)

            integ, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(integ["status"], "verified", integ)
            self.assertEqual(integ["verify_status"], "skipped")
            self.assertEqual(integ["note"], "no_integrable_changes")
            self.assertIsNone(integ["error_code"])
            self.assertIsNone(integ["branch"])
            self.assertIsNone(integ["worktree_path"])
            self.assertEqual(integ["skipped_readonly"], [child])
            self.assertEqual(integ["input_fingerprint"], fp)
            again, _ = orch_json(home, ["task", "integrate", gid])
            self.assertTrue(again["idempotent"])
            self.assertEqual(again["status"], "verified")
            execute_sql(
                home, "UPDATE tasks SET updated_at = ? WHERE id = ?",
                ("2099-01-01T00:00:00Z", child),
            )
            stale, _ = orch_json(home, ["task", "integrate", gid], expect_ok=False)
            self.assertEqual(stale["error"]["code"], "integration_stale")

    def test_folder_group_with_writable_is_rejected(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(home, tmp_path, "pfolderwrite", kind="folder")
            child = _submit_child(
                home, tmp_path, project["id"], gid, "research",
                "MOCK_FINAL FOLDER_RO\n", extra=["--task-type", "research"],
            )
            _wait_done(home, child)
            execute_sql(
                home, "UPDATE tasks SET permission = 'workspace-write' WHERE id = ?", (child,),
            )
            bad, _ = orch_json(home, ["task", "integrate", gid], expect_ok=False)
            self.assertEqual(bad["error"]["code"], "invalid_argument")
            self.assertIn("integration requires a git project", bad["error"]["message"])
            row = query_rows(home, "SELECT status FROM tasks WHERE id = ?", (gid,))[0]
            self.assertEqual(row["status"], "open")


class GroupRecoveryTest(unittest.TestCase):
    def test_conflict_continue_dirty_then_resolved_and_merges_later_child(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(
                home, tmp_path, "pconfcont",
                extra=["--verify-cmd", "type same.txt && type later.txt"],
            )
            c1 = _submit_child(
                home, tmp_path, project["id"], gid, "one",
                "MOCK_WRITE same.txt from-one\nMOCK_FINAL ONE\n",
            )
            c2 = _submit_child(
                home, tmp_path, project["id"], gid, "two",
                "MOCK_WRITE same.txt from-two\nMOCK_FINAL TWO\n",
            )
            c3 = _submit_child(
                home, tmp_path, project["id"], gid, "three",
                "MOCK_WRITE later.txt LATER\nMOCK_FINAL THREE\n",
            )
            _wait_done(home, c1, c2, c3)
            for index, cid in enumerate((c1, c2, c3), start=1):
                execute_sql(
                    home, "UPDATE tasks SET created_at = ? WHERE id = ?",
                    (f"2026-01-01T00:00:0{index}Z", cid),
                )

            integ, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(integ["status"], "needs_integration", integ)
            self.assertEqual(integ["error_code"], "merge_conflict")
            self.assertIn("same.txt", integ["conflict_files"])
            wt = Path(integ["worktree_path"])
            self.assertIn("<<<<<<<", (wt / "same.txt").read_text(encoding="utf-8"))
            bare, _ = orch_json(home, ["task", "integrate", gid], expect_ok=False)
            self.assertEqual(bare["error"]["code"], "integration_needs_resolution")
            self.assertTrue(wt.is_dir())

            (wt / "same.txt").write_text("RESOLVED\n", encoding="utf-8")
            add = run_git(["add", "same.txt"], cwd=wt, timeout=60)
            self.assertEqual(add.returncode, 0, add.stderr)
            (wt / "scratch.txt").write_text("untracked\n", encoding="utf-8")
            dirty, _ = orch_json(
                home, ["task", "integrate", gid, "--continue"], expect_ok=False,
            )
            self.assertEqual(dirty["error"]["code"], "worktree_dirty")
            status, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status["status"], "needs_integration")
            self.assertEqual(status["error_code"], "merge_conflict")

            (wt / "scratch.txt").unlink()
            done, _ = orch_json(
                home, ["task", "integrate", gid, "--continue"], timeout=90,
            )
            self.assertEqual(done["status"], "verified", done)
            self.assertEqual(done["verify_status"], "passed")
            self.assertIsNone(done["error_code"])
            self.assertEqual(done["conflict_files"], [])
            self.assertEqual((wt / "same.txt").read_text(encoding="utf-8"), "RESOLVED\n")
            self.assertEqual((wt / "later.txt").read_text(encoding="utf-8"), "LATER")
            patch = (home / "runs" / gid / "diff.patch").read_text(encoding="utf-8")
            self.assertIn("RESOLVED", patch)
            self.assertIn("later.txt", patch)
            self.assertFalse(lock_dir_for(home, gid).exists())

    def test_verify_failed_continue_requires_clean_commit(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(
                home, tmp_path, "pvercont", extra=["--verify-cmd", "type fix.txt"],
            )
            child = _submit_child(
                home, tmp_path, project["id"], gid, "write",
                "MOCK_WRITE base.txt BASE\nMOCK_FINAL OK\n",
            )
            _wait_done(home, child)

            first, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(first["status"], "needs_integration", first)
            self.assertEqual(first["verify_status"], "failed")
            self.assertEqual(first["error_code"], "verify_failed")
            wt = Path(first["worktree_path"])
            self.assertEqual(run_git(["status", "--porcelain"], cwd=wt).stdout.strip(), "")

            again, _ = orch_json(
                home, ["task", "integrate", gid, "--continue"], timeout=90,
            )
            self.assertEqual(again["status"], "needs_integration")
            self.assertEqual(again["error_code"], "verify_failed")

            (wt / "fix.txt").write_text("FIXED\n", encoding="utf-8")
            dirty, _ = orch_json(
                home, ["task", "integrate", gid, "--continue"], expect_ok=False,
            )
            self.assertEqual(dirty["error"]["code"], "worktree_dirty")
            status, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status["status"], "needs_integration")
            self.assertEqual(status["error_code"], "verify_failed")

            _commit(wt, "fix verify")
            done, _ = orch_json(
                home, ["task", "integrate", gid, "--continue"], timeout=90,
            )
            self.assertEqual(done["status"], "verified", done)
            self.assertEqual(done["verify_status"], "passed")
            self.assertIn("fix.txt", done["changed_files"])
            self.assertIn("fix.txt", (home / "runs" / gid / "diff.patch").read_text(
                encoding="utf-8",
            ))

    def test_reset_rebuilds_conflict_scene_without_leaving_old_worktree(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(home, tmp_path, "preset")
            c1 = _submit_child(
                home, tmp_path, project["id"], gid, "one",
                "MOCK_WRITE same.txt one\nMOCK_FINAL ONE\n",
            )
            c2 = _submit_child(
                home, tmp_path, project["id"], gid, "two",
                "MOCK_WRITE same.txt two\nMOCK_FINAL TWO\n",
            )
            _wait_done(home, c1, c2)
            first, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(first["status"], "needs_integration")
            wt = Path(first["worktree_path"])
            self.assertTrue(wt.is_dir())

            reset, _ = orch_json(
                home, ["task", "integrate", gid, "--reset"], timeout=90,
            )
            self.assertEqual(reset["status"], "needs_integration", reset)
            self.assertEqual(reset["error_code"], "merge_conflict")
            self.assertTrue(wt.is_dir())
            self.assertIn("<<<<<<<", (wt / "same.txt").read_text(encoding="utf-8"))
            worktrees = run_git(["worktree", "list", "--porcelain"], cwd=project["path"])
            matches = []
            for line in worktrees.stdout.splitlines():
                if not line.startswith("worktree "):
                    continue
                listed = Path(line.split(" ", 1)[1].strip())
                if listed.resolve() == wt.resolve():
                    matches.append(line)
            self.assertEqual(len(matches), 1, worktrees.stdout)
            branch = run_git(
                ["rev-parse", "--verify", f"refs/heads/integration/{gid}"],
                cwd=project["path"],
            )
            self.assertEqual(branch.returncode, 0, branch.stderr)

    def test_entry_states_exception_convergence_and_fencing(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project, gid = _new_group(
                home, tmp_path, "pentry", extra=["--verify-cmd", "type a.txt"],
            )
            child = _submit_child(
                home, tmp_path, project["id"], gid, "write",
                "MOCK_WRITE a.txt AAA\nMOCK_FINAL OK\n",
            )
            _wait_done(home, child)

            runs_path = home / "runs" / gid
            runs_path.parent.mkdir(parents=True, exist_ok=True)
            runs_path.write_text("blocked", encoding="utf-8")
            cfg = load_config(home)
            conn = db.connect(home)
            try:
                with self.assertRaises(OrchError) as blocked:
                    integrate_group(conn, cfg, home, gid)
                self.assertEqual(blocked.exception.code, "integration_failed")
            finally:
                conn.close()
            blocked_row = query_rows(
                home,
                "SELECT status, error_code FROM tasks WHERE id = ?", (gid,),
            )[0]
            self.assertEqual(blocked_row["status"], "failed")
            self.assertEqual(blocked_row["error_code"], "integration_failed")
            self.assertFalse(lock_dir_for(home, gid).exists())
            self.assertTrue(runs_path.is_file())
            runs_path.unlink()

            execute_sql(home, "UPDATE tasks SET status = 'integrating' WHERE id = ?", (gid,))
            progress, _ = orch_json(home, ["task", "integrate", gid], expect_ok=False)
            self.assertEqual(progress["error"]["code"], "integration_in_progress")
            execute_sql(home, "UPDATE tasks SET status = 'open' WHERE id = ?", (gid,))

            conn = db.connect(home)
            try:
                with mock.patch(
                    "orch.integration.run_process", side_effect=RuntimeError("verify boom"),
                ):
                    with self.assertRaises(OrchError) as ctx:
                        integrate_group(conn, cfg, home, gid)
                self.assertEqual(ctx.exception.code, "integration_failed")
                self.assertIn("verify boom", ctx.exception.message)
            finally:
                conn.close()
            row = query_rows(
                home,
                "SELECT status, error_code, integration_run_id FROM tasks WHERE id = ?",
                (gid,),
            )[0]
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["error_code"], "integration_failed")
            self.assertTrue(row["integration_run_id"])
            self.assertFalse(lock_dir_for(home, gid).exists())
            result_file = json.loads(
                (home / "runs" / gid / "integration_result.json").read_text(encoding="utf-8"),
            )
            self.assertEqual(result_file["status"], "failed")
            self.assertEqual(result_file["error_code"], "integration_failed")

            recovered, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(recovered["status"], "verified", recovered)
            self.assertEqual(recovered["verify_status"], "passed")

            execute_sql(
                home,
                "UPDATE tasks SET status = 'integrating', integration_run_id = ? WHERE id = ?",
                ("int_new_holder", gid),
            )
            conn = db.connect(home)
            try:
                with self.assertRaises(OrchError) as fenced:
                    update_group_fenced(
                        conn, gid, "int_old_owner",
                        {"status": "failed", "error_code": "integration_failed"},
                    )
                self.assertEqual(fenced.exception.code, "integration_fenced")
            finally:
                conn.close()
            after = query_rows(
                home,
                "SELECT status, integration_run_id, error_code FROM tasks WHERE id = ?",
                (gid,),
            )[0]
            self.assertEqual(after["status"], "integrating")
            self.assertEqual(after["integration_run_id"], "int_new_holder")
            self.assertIsNone(after["error_code"])

    def test_diff_artifacts_rejects_git_failure(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            failed = SimpleNamespace(returncode=1, stdout="", stderr="diff boom")
            with mock.patch(
                "orch.integration_scene.run_git", return_value=failed,
            ) as runner:
                with self.assertRaises(OrchError) as ctx:
                    diff_artifacts(tmp_path / "wt", "base", tmp_path / "runs")
            self.assertEqual(ctx.exception.code, "integration_failed")
            self.assertIn("diff boom", ctx.exception.message)
            self.assertEqual(runner.call_count, 1)


if __name__ == "__main__":
    unittest.main()
