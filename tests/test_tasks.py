import json
import unittest
from pathlib import Path

from helpers import (
    create_project, orch_json, query_rows, submit, temp_dir, wait_task,
    write_config, write_file,
)
from orch.util import run_git


class SingleTaskTest(unittest.TestCase):
    def test_submit_mock_write_artifacts_result_and_cleanup(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "p1", "git")
            final_text = "FIRST_DONE_LONG_TEXT_FOR_PREVIEW_TEST"
            prompt = write_file(
                tmp_path / "prompt.txt",
                f"MOCK_WRITE sub/a.txt hello world\nMOCK_FINAL {final_text}\n",
            )
            resp, proc = submit(home, project["id"], "write file", prompt)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(resp["status"], "queued")
            self.assertTrue(resp["worker_pid"])
            tid = resp["task_id"]
            token_row = query_rows(
                home, "SELECT worker_token FROM tasks WHERE id = ?", (tid,),
            )[0]
            self.assertTrue(token_row["worker_token"])
            self.assertTrue(resp["branch"].startswith(f"task/{tid}-"))
            self.assertIsNotNone(resp["advisor_decision_id"])
            status = wait_task(home, tid)
            self.assertEqual(status["status"], "done", status)
            self.assertIsNone(status["error_code"])
            self.assertEqual(status["exit_code"], 0)
            wt = Path(status["worktree_path"])
            self.assertTrue(wt.is_dir())
            self.assertEqual(status["worktree_cleaned"], 0)
            self.assertEqual(status["turn_count"], 1)
            # project root untouched
            self.assertFalse((Path(project["path"]) / "sub" / "a.txt").exists())
            clean = run_git(["status", "--porcelain"], cwd=project["path"])
            self.assertEqual(clean.stdout.strip(), "")
            # task branch contains commit
            log = run_git(["log", "--oneline", status["branch"]], cwd=project["path"])
            self.assertEqual(log.returncode, 0, log.stderr)
            self.assertIn(f"task: {tid}", log.stdout)
            # artifacts
            turn_dir = home / "runs" / tid / "turn_1"
            for name in ("prompt.md", "events.jsonl", "normalized.jsonl", "result.md",
                         "meta.json", "diff.patch"):
                self.assertTrue((turn_dir / name).is_file(), name)
            self.assertEqual((turn_dir / "result.md").read_text(encoding="utf-8").strip(), final_text)
            meta = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["changed_files"], ["sub/a.txt"])
            self.assertEqual(meta["exit_code"], 0)
            self.assertEqual(meta["status"], "done")
            self.assertTrue(meta["session_id"].startswith("mock-"))
            self.assertEqual(meta["cwd"], status["worktree_path"])
            normalized = [
                json.loads(line) for line in
                (turn_dir / "normalized.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
            ]
            self.assertTrue(any(e.get("event") == "session" for e in normalized))
            self.assertTrue(any(e.get("event") == "message" for e in normalized))
            self.assertEqual(normalized[-1], {"event": "exit", "code": 0})
            diff_text = (turn_dir / "diff.patch").read_text(encoding="utf-8")
            self.assertIn("sub/a.txt", diff_text)
            self.assertIn("hello world", diff_text)

            result, _ = orch_json(home, ["task", "result", tid])
            self.assertEqual(result["status"], "done")
            self.assertEqual(result["final_message"].strip(), final_text)
            self.assertEqual(result["changed_files"], ["sub/a.txt"])
            self.assertIn("1 file changed", result["diff_stat"])
            self.assertEqual(result["agent_session_id"], meta["session_id"])
            self.assertTrue(result["advisor_decision_id"].startswith("dec_"))
            self.assertTrue(Path(result["result_path"]).is_file())
            self.assertTrue(Path(result["diff_path"]).is_file())
            self.assertEqual(Path(result["artifacts_dir"]).resolve(), turn_dir.resolve())

            # preview truncation vs --full
            write_config(home, "[cli]\npreview_chars = 30\n")
            preview, _ = orch_json(home, ["task", "result", tid])
            self.assertTrue(preview["final_message"].endswith("...[truncated]"))
            self.assertLessEqual(len(preview["final_message"]), 30)
            full, _ = orch_json(home, ["task", "result", tid, "--full"])
            self.assertEqual(full["final_message"].strip(), final_text)
            write_config(home, "[cli]\npreview_chars = 6000\n")

            # cleanup removes worktree, keeps branch and artifacts
            cleaned, _ = orch_json(home, ["task", "cleanup", tid])
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse(wt.exists())
            self.assertTrue((home / "runs" / tid / "turn_1" / "result.md").is_file())
            branch_ref = run_git(["rev-parse", "--verify", f"refs/heads/{status['branch']}"],
                                 cwd=project["path"])
            self.assertEqual(branch_ref.returncode, 0)
            after, _ = orch_json(home, ["task", "status", tid])
            self.assertEqual(after["worktree_cleaned"], 1)

    def test_folder_permissions_and_git_readonly(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            folder = create_project(home, tmp_path, "fold", "folder")
            write_file(Path(folder["path"]) / "note.txt", "original\n")
            p_write = write_file(tmp_path / "w.txt", "MOCK_WRITE a.txt x\nMOCK_FINAL W\n")
            data, proc = submit(home, folder["id"], "write folder", p_write, expect_ok=False)
            self.assertEqual(data["error"]["code"], "folder_write_forbidden")
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((Path(folder["path"]) / ".git").exists())

            p_ro_write = write_file(tmp_path / "rw.txt", "MOCK_WRITE a.txt x\nMOCK_FINAL RO\n")
            resp, _ = submit(home, folder["id"], "folder ro write", p_ro_write,
                             extra=["--task-type", "review"])
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "readonly_violation")
            self.assertIsNotNone(status["worktree_path"])
            snapshot = Path(status["worktree_path"])
            self.assertTrue(snapshot.is_dir())
            self.assertNotEqual(snapshot.resolve(), Path(folder["path"]).resolve())
            self.assertTrue((snapshot / "a.txt").is_file())
            self.assertFalse((Path(folder["path"]) / "a.txt").exists())
            self.assertEqual(
                (Path(folder["path"]) / "note.txt").read_text(encoding="utf-8"),
                "original\n",
            )
            self.assertFalse((Path(folder["path"]) / ".git").exists())
            meta = json.loads(
                (home / "runs" / resp["task_id"] / "turn_1" / "meta.json")
                .read_text(encoding="utf-8"),
            )
            self.assertEqual(meta["isolation_mode"], "copy")
            self.assertTrue(meta["readonly_violation"])
            self.assertEqual(meta["cwd"], str(snapshot))
            iso = json.loads(
                (home / "runs" / resp["task_id"] / "isolation.json")
                .read_text(encoding="utf-8"),
            )
            self.assertEqual(iso["mode"], "copy")
            self.assertEqual(iso["guarantee"], "snapshot_copy")
            self.assertEqual(iso["source"], folder["path"])
            self.assertTrue(iso["baseline_hash"])
            result, _ = orch_json(home, ["task", "result", resp["task_id"], "--full"])
            self.assertIn("[readonly_violation]", result["final_message"])
            # continue is refused after readonly violation
            p_continue = write_file(tmp_path / "next.txt", "MOCK_FINAL NEXT\n")
            cont_data, cont_proc = orch_json(
                home,
                ["task", "continue", resp["task_id"], "--prompt-file", str(p_continue)],
                expect_ok=False,
            )
            self.assertNotEqual(cont_proc.returncode, 0)
            self.assertEqual(cont_data["error"]["code"], "readonly_violation")
            cleaned, _ = orch_json(home, ["task", "cleanup", resp["task_id"]])
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse(snapshot.exists())
            self.assertEqual(
                (Path(folder["path"]) / "note.txt").read_text(encoding="utf-8"),
                "original\n",
            )

            p_ro = write_file(tmp_path / "ro.txt", "MOCK_FINAL FOLDER_OK\n")
            resp2, _ = submit(home, folder["id"], "folder ro", p_ro, extra=["--permission", "read-only"])
            status2 = wait_task(home, resp2["task_id"])
            self.assertEqual(status2["status"], "done")
            self.assertIsNotNone(status2["worktree_path"])
            snapshot2 = Path(status2["worktree_path"])
            self.assertTrue(snapshot2.is_dir())
            self.assertNotEqual(snapshot2.resolve(), Path(folder["path"]).resolve())
            meta = json.loads((home / "runs" / resp2["task_id"] / "turn_1" / "meta.json")
                              .read_text(encoding="utf-8"))
            self.assertEqual(meta["cwd"], str(snapshot2))
            self.assertEqual(meta["isolation_mode"], "copy")
            self.assertFalse(meta["readonly_violation"])
            self.assertFalse((Path(folder["path"]) / ".git").exists())
            p_next = write_file(tmp_path / "copy_next.txt", "MOCK_FINAL COPY_TURN_2\n")
            cont, _ = orch_json(
                home,
                ["task", "continue", resp2["task_id"], "--prompt-file", str(p_next)],
            )
            self.assertEqual(cont["turn_no"], 2)
            status2b = wait_task(home, resp2["task_id"])
            self.assertEqual(status2b["status"], "done", status2b)
            self.assertEqual(status2b["worktree_path"], str(snapshot2))
            meta2 = json.loads((home / "runs" / resp2["task_id"] / "turn_2" / "meta.json")
                               .read_text(encoding="utf-8"))
            self.assertEqual(meta2["cwd"], str(snapshot2))
            self.assertEqual(meta2["isolation_mode"], "copy")
            self.assertFalse(meta2["readonly_violation"])
            cleaned2, _ = orch_json(home, ["task", "cleanup", resp2["task_id"]])
            self.assertTrue(cleaned2["cleaned"])
            self.assertFalse(snapshot2.exists())

            git_proj = create_project(home, tmp_path, "gproj", "git")
            head_before = run_git(["rev-parse", "HEAD"], cwd=git_proj["path"]).stdout.strip()
            p_git_ro = write_file(tmp_path / "gro.txt", "MOCK_FINAL GIT_RO\n")
            resp3, _ = submit(home, git_proj["id"], "git ro", p_git_ro,
                              extra=["--permission", "read-only"])
            status3 = wait_task(home, resp3["task_id"])
            self.assertEqual(status3["status"], "done")
            self.assertIsNotNone(status3["worktree_path"])
            self.assertIsNone(status3["branch"])
            wt3 = Path(status3["worktree_path"])
            self.assertTrue(wt3.is_dir())
            self.assertNotEqual(wt3.resolve(), Path(git_proj["path"]).resolve())
            self.assertEqual(
                run_git(["rev-parse", "HEAD"], cwd=git_proj["path"]).stdout.strip(),
                head_before,
            )
            self.assertEqual(
                run_git(["status", "--porcelain"], cwd=git_proj["path"]).stdout.strip(), "",
            )
            meta3 = json.loads((home / "runs" / resp3["task_id"] / "turn_1" / "meta.json")
                               .read_text(encoding="utf-8"))
            self.assertEqual(meta3["cwd"], str(wt3))
            self.assertEqual(meta3["isolation_mode"], "detached")
            self.assertFalse(meta3["readonly_violation"])
            result3, _ = orch_json(home, ["task", "result", resp3["task_id"], "--full"])
            self.assertEqual(result3["final_message"].strip(), "GIT_RO")
            cleaned3, _ = orch_json(home, ["task", "cleanup", resp3["task_id"]])
            self.assertTrue(cleaned3["cleaned"])
            self.assertFalse(wt3.exists())

    def test_mock_directives_bad_json_and_defaults(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pbad", "git")
            prompt = write_file(
                tmp_path / "prompt.txt",
                "MOCK_BAD_JSON\nMOCK_WRITE ok.txt value\nMOCK_FINAL BAD_OK\n",
            )
            resp, _ = submit(home, project["id"], "bad json", prompt)
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "done")
            self.assertEqual(status["error_code"], None)
            events = (home / "runs" / resp["task_id"] / "turn_1" / "events.jsonl").read_text(encoding="utf-8")
            self.assertIn("{not-json", events)
            norm_lines = [
                json.loads(line) for line in
                (home / "runs" / resp["task_id"] / "turn_1" / "normalized.jsonl")
                .read_text(encoding="utf-8").splitlines()
            ]
            self.assertTrue(any(e.get("event") == "raw" for e in norm_lines))
            result, _ = orch_json(home, ["task", "result", resp["task_id"]])
            self.assertEqual(result["final_message"].strip(), "BAD_OK")
            # task_type defaults: review -> read-only; edit -> workspace-write
            p_review = write_file(tmp_path / "rev.txt", "MOCK_FINAL REV\n")
            rev, _ = submit(home, project["id"], "review task", p_review, extra=["--task-type", "review"])
            self.assertEqual(rev["permission"], "read-only")
            wait_task(home, rev["task_id"])
            edit, _ = submit(home, project["id"], "edit task", p_review)
            self.assertEqual(edit["permission"], "workspace-write")
            wait_task(home, edit["task_id"])
            rows = query_rows(home, "SELECT permission FROM tasks WHERE id = ?", (edit["task_id"],))
            self.assertEqual(rows[0]["permission"], "workspace-write")
            # full-access must be requested explicitly and must be rejected by mock
            data, proc = submit(
                home, project["id"], "full", p_review,
                extra=["--permission", "full-access"], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "unsupported_permission")
            self.assertNotEqual(proc.returncode, 0)

    def test_task_list_filters_and_text_mode(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "plist", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL LIST_OK\n")
            resp, _ = submit(home, project["id"], "list me", prompt)
            wait_task(home, resp["task_id"])
            listed, _ = orch_json(home, ["task", "list", "--project", project["id"], "--status", "done"])
            self.assertEqual(len(listed["tasks"]), 1)
            self.assertEqual(listed["tasks"][0]["id"], resp["task_id"])
            empty, _ = orch_json(home, ["task", "list", "--status", "failed"])
            self.assertEqual(empty["tasks"], [])

    def test_setup_cmd_success_and_failure(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            bad_project = create_project(
                home, tmp_path, "pbadsetup", "git",
                extra=["--setup-cmd", "type definitely_missing_setup_file.txt"],
            )
            prompt = write_file(tmp_path / "p.txt", "MOCK_WRITE a.txt hi\nMOCK_FINAL NEVER\n")
            resp, _ = submit(home, bad_project["id"], "bad setup", prompt)
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "setup_failed")
            turn_dir = home / "runs" / resp["task_id"] / "turn_1"
            self.assertTrue((turn_dir / "setup.log").is_file())
            self.assertFalse((turn_dir / "events.jsonl").exists())

            good_project = create_project(
                home, tmp_path, "pgoodsetup", "git",
                extra=["--setup-cmd", "echo setup-ok> setup_marker.txt"],
            )
            resp2, _ = submit(home, good_project["id"], "good setup", prompt)
            status2 = wait_task(home, resp2["task_id"])
            self.assertEqual(status2["status"], "done", status2)
            result, _ = orch_json(home, ["task", "result", resp2["task_id"]])
            self.assertIn("setup_marker.txt", result["changed_files"])
            self.assertIn("a.txt", result["changed_files"])
            self.assertTrue((home / "runs" / resp2["task_id"] / "turn_1" / "setup.log").is_file())

    def test_submit_redacts_title_scope_and_branch(self):
        secret = "sk-test-secret-1234567890"
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "predact", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL REDACT_OK\n")
            resp, proc = submit(
                home, project["id"], secret, prompt,
                extra=["--scope", f"{secret}, src/app.py"],
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            tid = resp["task_id"]
            self.assertNotIn(secret, resp["branch"])
            self.assertIn("redacted", resp["branch"])
            rows = query_rows(
                home, "SELECT title, branch, change_scope FROM tasks WHERE id = ?", (tid,),
            )
            row = rows[0]
            self.assertNotIn(secret, row["title"])
            self.assertIn("[REDACTED]", row["title"])
            self.assertNotIn(secret, row["branch"])
            self.assertIn("redacted", row["branch"])
            self.assertNotIn(secret, row["change_scope"])
            self.assertIn("[REDACTED]", row["change_scope"])
            scope = json.loads(row["change_scope"])
            self.assertEqual(len(scope), 2)
            self.assertIn("[REDACTED]", scope[0])
            self.assertEqual(scope[1], "src/app.py")
            self.assertEqual(wait_task(home, tid)["status"], "done")


if __name__ == "__main__":
    unittest.main()
