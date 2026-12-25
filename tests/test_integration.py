import json
import unittest
from pathlib import Path

from helpers import (
    create_project, orch_json, query_rows, submit, temp_dir, wait_task, write_file,
)
from orch.util import run_git


class IntegrationTest(unittest.TestCase):
    def test_group_integrate_verified_and_cleanup(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(
                home, tmp_path, "pint", "git",
                extra=["--verify-cmd", "type a.txt && type b.txt"],
            )
            main_before = run_git(["rev-parse", "main"], cwd=project["path"])
            head_before = run_git(["rev-parse", "HEAD"], cwd=project["path"])
            self.assertEqual(main_before.returncode, 0)
            self.assertEqual(head_before.returncode, 0)
            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "parallel work"],
            )
            gid = group["group_id"]
            self.assertEqual(group["status"], "open")
            self.assertEqual(group["base_ref"], "main")
            p1 = write_file(tmp_path / "p1.txt", "MOCK_WRITE a.txt AAA\nMOCK_FINAL A\n")
            p2 = write_file(tmp_path / "p2.txt", "MOCK_WRITE b.txt BBB\nMOCK_FINAL B\n")
            c1, _ = submit(home, project["id"], "child a", p1, extra=["--parent-task", gid])
            c2, _ = submit(home, project["id"], "child b", p2, extra=["--parent-task", gid])
            self.assertEqual(wait_task(home, c1["task_id"])["status"], "done")
            self.assertEqual(wait_task(home, c2["task_id"])["status"], "done")
            s1, _ = orch_json(home, ["task", "status", c1["task_id"]])
            s2, _ = orch_json(home, ["task", "status", c2["task_id"]])
            self.assertEqual(s1["base_ref"], "main")
            self.assertEqual(s2["base_ref"], "main")
            self.assertNotEqual(s1["branch"], s2["branch"])
            self.assertNotEqual(s1["worktree_path"], s2["worktree_path"])

            integ, proc = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(integ["ok"])
            self.assertEqual(integ["status"], "verified", integ)
            # 集成只发生在 integration 分支/worktree，不改动项目 main 与当前 HEAD
            main_after = run_git(["rev-parse", "main"], cwd=project["path"])
            head_after = run_git(["rev-parse", "HEAD"], cwd=project["path"])
            self.assertEqual(main_after.stdout.strip(), main_before.stdout.strip())
            self.assertEqual(head_after.stdout.strip(), head_before.stdout.strip())
            self.assertEqual(integ["verify_status"], "passed")
            self.assertEqual(integ["conflict_files"], [])
            self.assertIsNone(integ["error_code"])
            ic = Path(integ["worktree_path"])
            self.assertTrue(ic.is_dir())
            self.assertEqual((ic / "a.txt").read_text(encoding="utf-8"), "AAA")
            self.assertEqual((ic / "b.txt").read_text(encoding="utf-8"), "BBB")
            runs = home / "runs" / gid
            for name in ("verify.log", "diff.patch", "result.md", "integration_result.json"):
                self.assertTrue((runs / name).is_file(), name)
            self.assertIn("a.txt", (runs / "diff.patch").read_text(encoding="utf-8"))
            self.assertIn("b.txt", (runs / "diff.patch").read_text(encoding="utf-8"))
            self.assertEqual(integ["branch"], f"integration/{gid}")
            status, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status["status"], "verified")
            self.assertEqual(status["verify_status"], "passed")
            self.assertEqual(len(status["children"]), 2)
            result, _ = orch_json(home, ["task", "result", gid])
            self.assertEqual(result["status"], "verified")
            self.assertEqual(sorted(result["changed_files"]), ["a.txt", "b.txt"])
            # idempotent re-integrate after verified
            again, _ = orch_json(home, ["task", "integrate", gid])
            self.assertTrue(again["idempotent"])
            self.assertEqual(again["status"], "verified")
            # verified group must reject new child tasks
            p3 = write_file(tmp_path / "p3.txt", "MOCK_WRITE c.txt CCC\nMOCK_FINAL C\n")
            late, late_proc = submit(
                home, project["id"], "late child", p3,
                extra=["--parent-task", gid], expect_ok=False,
            )
            self.assertNotEqual(late_proc.returncode, 0)
            self.assertEqual(late["error"]["code"], "group_closed")
            status_after, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status_after["status"], "verified")
            self.assertEqual(len(status_after["children"]), 2)
            # cleanup removes integration worktree, keeps branch
            cleaned, _ = orch_json(home, ["task", "cleanup", gid])
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse(ic.exists())
            branch = run_git(["rev-parse", "--verify", f"refs/heads/integration/{gid}"],
                             cwd=project["path"])
            self.assertEqual(branch.returncode, 0)

    def test_group_conflict_keeps_conflict_scene(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pconf", "git")
            group, _ = orch_json(home, ["task", "group", "--project", project["id"], "--title", "conflict"])
            gid = group["group_id"]
            p1 = write_file(tmp_path / "p1.txt", "MOCK_WRITE same.txt from-one\nMOCK_FINAL A\n")
            p2 = write_file(tmp_path / "p2.txt", "MOCK_WRITE same.txt from-two\nMOCK_FINAL B\n")
            c1, _ = submit(home, project["id"], "child one", p1, extra=["--parent-task", gid])
            c2, _ = submit(home, project["id"], "child two", p2, extra=["--parent-task", gid])
            self.assertEqual(wait_task(home, c1["task_id"])["status"], "done")
            self.assertEqual(wait_task(home, c2["task_id"])["status"], "done")
            integ, proc = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(integ["status"], "needs_integration", integ)
            self.assertEqual(integ["error_code"], "merge_conflict")
            self.assertIn("same.txt", integ["conflict_files"])
            ic = Path(integ["worktree_path"])
            merged = (ic / "same.txt").read_text(encoding="utf-8")
            self.assertIn("<<<<<<<", merged)
            self.assertIn("=======", merged)
            self.assertIn(">>>>>>>", merged)
            status, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status["status"], "needs_integration")
            self.assertEqual(status["conflict_files"], ["same.txt"])
            self.assertEqual(status["error_code"], "merge_conflict")
            result, _ = orch_json(home, ["task", "result", gid])
            self.assertIn("same.txt", result["conflict_files"])
            cleaned, _ = orch_json(home, ["task", "cleanup", gid])
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse(ic.exists())

    def test_conflict_files_are_redacted_before_db_write(self):
        secret = "sk-test-secret-1234567890"
        filename = f"{secret}.txt"
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pconfred", "git")
            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "conflict redact"],
            )
            gid = group["group_id"]
            p1 = write_file(tmp_path / "p1.txt", f"MOCK_WRITE {filename} one\nMOCK_FINAL A\n")
            p2 = write_file(tmp_path / "p2.txt", f"MOCK_WRITE {filename} two\nMOCK_FINAL B\n")
            c1, _ = submit(home, project["id"], "child one", p1, extra=["--parent-task", gid])
            c2, _ = submit(home, project["id"], "child two", p2, extra=["--parent-task", gid])
            self.assertEqual(wait_task(home, c1["task_id"])["status"], "done")
            self.assertEqual(wait_task(home, c2["task_id"])["status"], "done")
            integ, proc = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(integ["status"], "needs_integration", integ)
            self.assertEqual(integ["error_code"], "merge_conflict")
            self.assertEqual(integ["conflict_files"], ["[REDACTED].txt"])
            rows = query_rows(home, "SELECT conflict_files FROM tasks WHERE id = ?", (gid,))
            self.assertNotIn(secret, rows[0]["conflict_files"])
            self.assertIn("[REDACTED]", rows[0]["conflict_files"])
            status, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status["conflict_files"], ["[REDACTED].txt"])
            self.assertNotIn(secret, json.dumps(status))
            orch_json(home, ["task", "cleanup", gid])

    def test_children_not_done_blocks_integrate(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pnd", "git")
            group, _ = orch_json(home, ["task", "group", "--project", project["id"], "--title", "pending"])
            gid = group["group_id"]
            prompt = write_file(tmp_path / "p.txt", "MOCK_SLEEP 5\nMOCK_FINAL SLOW\n")
            child, _ = submit(home, project["id"], "slow child", prompt,
                              extra=["--parent-task", gid])
            data, proc = orch_json(home, ["task", "integrate", gid], expect_ok=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "children_not_done")
            status, _ = orch_json(home, ["task", "status", gid])
            self.assertEqual(status["status"], "open")
            before, _ = orch_json(home, ["task", "status", child["task_id"]])
            orch_json(home, ["task", "cancel", child["task_id"]])
            from helpers import wait_dead
            st = orch_json(home, ["task", "status", child["task_id"]])[0]
            self.assertEqual(st["status"], "cancelled")
            for pid in (before.get("worker_pid"), before.get("agent_pid"), st.get("agent_pid")):
                if pid:
                    wait_dead(pid)


if __name__ == "__main__":
    unittest.main()
