import json
import threading
import unittest
from pathlib import Path

from helpers import (
    PYTHON, create_project, orch_json, query_rows, run_orch, submit, temp_dir, wait_task,
    write_fake_cli, write_file, write_no_session_cli,
)


def _write_agent_config(home, agent_id, kind, script, capabilities):
    write_file(
        home / "agents" / f"{agent_id}.toml",
        f'id = "{agent_id}"\nkind = "{kind}"\nenabled = true\n'
        f'command = [{json.dumps(str(PYTHON))}, {json.dumps(str(script))}]\n'
        f"capabilities = {json.dumps(capabilities)}\n",
    )


class ContinueTest(unittest.TestCase):
    def test_continue_new_turn_same_session_and_diff(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcont", "git")
            p1 = write_file(tmp_path / "p1.txt", "MOCK_WRITE a.txt first\nMOCK_FINAL TURN_ONE\n")
            resp1, _ = submit(home, project["id"], "continue task", p1)
            tid = resp1["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            first = orch_json(home, ["task", "result", tid])[0]
            session_id = first["agent_session_id"]
            self.assertTrue(session_id.startswith("mock-"))

            p2 = write_file(tmp_path / "p2.txt", "MOCK_WRITE b.txt second\nMOCK_FINAL TURN_TWO\n")
            cont, proc = orch_json(home, ["task", "continue", tid, "--prompt-file", str(p2)])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(cont["turn_no"], 2)
            self.assertEqual(cont["status"], "queued")
            self.assertNotEqual(cont["turn_id"], resp1["turn_id"])
            token_row = query_rows(
                home, "SELECT worker_token FROM tasks WHERE id = ?", (tid,),
            )[0]
            self.assertTrue(token_row["worker_token"])
            status = wait_task(home, tid)
            self.assertEqual(status["status"], "done", status)
            self.assertEqual(status["turn_count"], 2)
            self.assertEqual(status["agent_session_id"], session_id)
            second = orch_json(home, ["task", "result", tid])[0]
            self.assertEqual(second["turn_no"], 2)
            self.assertEqual(second["final_message"].strip(), "TURN_TWO")
            self.assertEqual(second["agent_session_id"], session_id)
            self.assertIn("turn_2", second["artifacts_dir"])
            self.assertEqual(sorted(second["changed_files"]), ["a.txt", "b.txt"])
            diff_text = (home / "runs" / tid / "turn_2" / "diff.patch").read_text(encoding="utf-8")
            self.assertIn("a.txt", diff_text)
            self.assertIn("b.txt", diff_text)
            turns = query_rows(home, "SELECT * FROM task_turns WHERE task_id = ? ORDER BY turn_no", (tid,))
            self.assertEqual([t["turn_no"] for t in turns], [1, 2])
            self.assertEqual(turns[0]["session_id"], session_id)
            self.assertEqual(turns[1]["session_id"], session_id)
            for key in ("prompt.md", "result.md", "meta.json", "normalized.jsonl", "diff.patch"):
                self.assertTrue((home / "runs" / tid / "turn_2" / key).is_file(), key)
            decisions = query_rows(
                home, "SELECT id, attempt FROM advisor_decisions WHERE task_id = ? ORDER BY attempt", (tid,),
            )
            self.assertEqual([d["attempt"] for d in decisions], [1, 2])
            self.assertEqual(second["advisor_decision_id"], decisions[1]["id"])
            # continue after cleanup must fail without creating a turn
            orch_json(home, ["task", "cleanup", tid])
            data, proc = orch_json(
                home, ["task", "continue", tid, "--prompt-file", str(p2)], expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "worktree_cleaned")
            turns_after = query_rows(home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?", (tid,))
            self.assertEqual(turns_after[0]["c"], 2)

    def test_unsupported_resume_and_session_missing(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pres", "git")
            fake = write_fake_cli(tmp_path)
            nosession = write_no_session_cli(tmp_path)
            orch_json(home, ["agent", "list"])
            write_file(
                home / "agents" / "noresume.toml",
                "id = \"noresume\"\nkind = \"codex\"\nenabled = true\n"
                f"command = [{json.dumps(str(PYTHON))}, {json.dumps(str(fake))}]\n"
                "capabilities = [\"exec_json\", \"read_only\", \"workspace_write\"]\n",
            )
            write_file(
                home / "agents" / "nosession.toml",
                "id = \"nosession\"\nkind = \"codex\"\nenabled = true\n"
                f"command = [{json.dumps(str(PYTHON))}, {json.dumps(str(nosession))}]\n"
                "capabilities = [\"exec_json\", \"resume\", \"read_only\", \"workspace_write\"]\n",
            )
            prompt = write_file(tmp_path / "p.txt", "do nothing")
            resp, _ = submit(home, project["id"], "no resume agent", prompt,
                             agent="noresume", extra=["--permission", "read-only"])
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "done", status)
            self.assertEqual(status["agent_session_id"], "sess-fake-123")
            data, proc = orch_json(
                home, ["task", "continue", resp["task_id"], "--prompt-file", str(prompt)],
                expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "unsupported_resume")
            turns = query_rows(home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?",
                               (resp["task_id"],))
            self.assertEqual(turns[0]["c"], 1)

            resp2, _ = submit(home, project["id"], "no session agent", prompt,
                              agent="nosession", extra=["--permission", "read-only"])
            status2 = wait_task(home, resp2["task_id"])
            self.assertEqual(status2["status"], "done", status2)
            self.assertIsNone(status2["agent_session_id"])
            data2, proc2 = orch_json(
                home, ["task", "continue", resp2["task_id"], "--prompt-file", str(prompt)],
                expect_ok=False,
            )
            self.assertNotEqual(proc2.returncode, 0)
            self.assertEqual(data2["error"]["code"], "session_missing")
            turns2 = query_rows(home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?",
                                (resp2["task_id"],))
            self.assertEqual(turns2[0]["c"], 1)

    def test_trae_readonly_resume_rejected_before_turn(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "ptraecont", "git")
            fake = write_fake_cli(tmp_path)
            orch_json(home, ["agent", "list"])
            _write_agent_config(
                home, "traefake", "trae", fake,
                ["exec_json", "resume", "read_only", "workspace_write"],
            )
            prompt = write_file(tmp_path / "p.txt", "hello\n")
            ro, _ = submit(
                home, project["id"], "trae ro", prompt, agent="traefake",
                extra=["--permission", "read-only"],
            )
            self.assertEqual(wait_task(home, ro["task_id"])["status"], "done")
            before = query_rows(
                home, "SELECT turn_count, worker_pid, active_turn_id FROM tasks WHERE id = ?",
                (ro["task_id"],),
            )[0]
            data, proc = orch_json(
                home, ["task", "continue", ro["task_id"], "--prompt-file", str(prompt)],
                expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "unsupported_resume")
            turns = query_rows(
                home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?", (ro["task_id"],),
            )
            self.assertEqual(turns[0]["c"], 1)
            after = query_rows(
                home, "SELECT turn_count, worker_pid, active_turn_id FROM tasks WHERE id = ?",
                (ro["task_id"],),
            )[0]
            self.assertEqual(after, before)

            ws, _ = submit(
                home, project["id"], "trae ws", prompt, agent="traefake",
                extra=["--permission", "workspace-write"],
            )
            self.assertEqual(wait_task(home, ws["task_id"])["status"], "done")
            cont, _ = orch_json(
                home, ["task", "continue", ws["task_id"], "--prompt-file", str(prompt)],
            )
            self.assertEqual(cont["turn_no"], 2)
            final = wait_task(home, ws["task_id"])
            self.assertEqual(final["status"], "done", final)
            self.assertEqual(final["turn_count"], 2)

    def test_worker_preserves_orch_error_code_from_build_exec(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pworkererr", "git")
            fake = write_fake_cli(tmp_path)
            orch_json(home, ["agent", "list"])
            _write_agent_config(
                home, "flaky", "codex", fake,
                ["exec_json", "resume", "read_only", "workspace_write"],
            )
            prompt = write_file(tmp_path / "p.txt", "hello\n")
            first, _ = submit(home, project["id"], "worker error", prompt, agent="flaky")
            self.assertEqual(wait_task(home, first["task_id"])["status"], "done")
            _write_agent_config(
                home, "flaky", "codex", fake, ["exec_json", "resume", "read_only"],
            )
            cont, _ = orch_json(
                home, ["task", "continue", first["task_id"], "--prompt-file", str(prompt)],
            )
            self.assertEqual(cont["turn_no"], 2)
            final = wait_task(home, first["task_id"])
            self.assertEqual(final["status"], "failed")
            self.assertEqual(final["error_code"], "unsupported_permission")
            turn = query_rows(
                home,
                "SELECT status, error_code FROM task_turns WHERE task_id = ? AND turn_no = 2",
                (first["task_id"],),
            )[0]
            self.assertEqual(
                turn, {"status": "failed", "error_code": "unsupported_permission"},
            )

    def test_continue_keeps_same_subprocess_cwd(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcwdc", "git")
            log_path = tmp_path / "cwd.log"
            script = write_file(
                tmp_path / "cwd_agent.py",
                "import json, os, sys\n"
                "if '--version' in sys.argv[1:]:\n"
                "    print('cwd-agent 1.0.0')\n"
                "    sys.exit(0)\n"
                "sys.stdin.read()\n"
                "with open(sys.argv[1], 'a', encoding='utf-8') as handle:\n"
                "    handle.write(os.getcwd() + '\\n')\n"
                "print(json.dumps({'type': 'session', 'session_id': 'sess-cwd-1'}))\n"
                "print(json.dumps({'type': 'assistant', 'message': {'content': "
                "[{'type': 'text', 'text': 'CWD_OK'}]}}))\n",
            )
            orch_json(home, ["agent", "list"])
            write_file(
                home / "agents" / "cwdagent.toml",
                "id = \"cwdagent\"\nkind = \"codex\"\nenabled = true\n"
                f"command = [{json.dumps(str(PYTHON))}, {json.dumps(str(script))}, "
                f"{json.dumps(str(log_path))}]\n"
                "env_allowlist = []\n"
                "capabilities = [\"exec_json\", \"resume\", \"read_only\", "
                "\"workspace_write\"]\n",
            )
            p1 = write_file(tmp_path / "p1.txt", "turn one\n")
            first, _ = submit(
                home, project["id"], "cwd task", p1, agent="cwdagent",
            )
            tid = first["task_id"]
            status1 = wait_task(home, tid)
            self.assertEqual(status1["status"], "done", status1)
            p2 = write_file(tmp_path / "p2.txt", "turn two\n")
            orch_json(home, ["task", "continue", tid, "--prompt-file", str(p2)])
            status2 = wait_task(home, tid)
            self.assertEqual(status2["status"], "done", status2)
            lines = [
                line.strip()
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(lines), 2)
            worktree = Path(status2["worktree_path"]).resolve()
            self.assertEqual(Path(lines[0]).resolve(), worktree)
            self.assertEqual(Path(lines[1]).resolve(), worktree)
            metas = [
                json.loads(
                    (home / "runs" / tid / f"turn_{index}" / "meta.json")
                    .read_text(encoding="utf-8"),
                )
                for index in (1, 2)
            ]
            self.assertEqual(metas[0]["cwd"], metas[1]["cwd"])

    def test_concurrent_continue_only_one_creates_turn(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pccont", "git")
            p1 = write_file(tmp_path / "p1.txt", "MOCK_FINAL ONE\n")
            resp1, _ = submit(home, project["id"], "concurrent continue", p1)
            tid = resp1["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            p2 = write_file(tmp_path / "p2.txt", "MOCK_SLEEP 2.5\nMOCK_FINAL TWO\n")
            results = []
            barrier = threading.Barrier(2)

            def worker():
                barrier.wait()
                proc = run_orch(
                    home,
                    ["task", "continue", tid, "--prompt-file", str(p2), "--json"],
                    timeout=60,
                )
                results.append(proc)

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=70)
            self.assertEqual(len(results), 2)
            ok = [p for p in results if p.returncode == 0]
            bad = [p for p in results if p.returncode != 0]
            detail = [(p.returncode, p.stdout, p.stderr) for p in results]
            self.assertEqual(len(ok), 1, detail)
            self.assertEqual(len(bad), 1, detail)
            for proc in bad:
                self.assertNotIn("Traceback", proc.stderr)
                self.assertNotIn("UNIQUE constraint", proc.stdout + proc.stderr)
                data = json.loads(proc.stdout.strip())
                self.assertEqual(data["error"]["code"], "already_running")
            status = wait_task(home, tid, timeout=30)
            self.assertEqual(status["status"], "done", status)
            self.assertEqual(status["turn_count"], 2)
            turns = query_rows(
                home, "SELECT turn_no, status FROM task_turns WHERE task_id = ? ORDER BY turn_no",
                (tid,),
            )
            self.assertEqual([t["turn_no"] for t in turns], [1, 2])
            self.assertEqual([t["status"] for t in turns], ["done", "done"])


if __name__ == "__main__":
    unittest.main()
