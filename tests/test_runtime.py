import json
import sqlite3
import subprocess
import time
import unittest
from datetime import datetime
from pathlib import Path

from helpers import (
    PYTHON, create_project, execute_sql, kill_pid, orch_json, query_rows, submit, temp_dir,
    wait_dead, wait_task, wait_until, write_cmd_hang_agent, write_config, write_file,
)


def _parse_ts(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").timestamp()


def _configure_cmd_codex(home, cmd):
    write_file(
        Path(home) / "agents" / "codex.toml",
        "id = \"codex\"\nkind = \"codex\"\nenabled = true\n"
        f"command = {json.dumps(str(cmd))}\n"
        "capabilities = [\"exec_json\", \"resume\", \"read_only\", \"workspace_write\"]\n",
    )


class RuntimeTest(unittest.TestCase):
    def test_mock_exit_code_failure(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pexit", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_EXIT 5\nMOCK_FINAL FAILED\n")
            resp, _ = submit(home, project["id"], "exit five", prompt)
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "agent_exit_5")
            self.assertEqual(status["exit_code"], 5)
            result, _ = orch_json(home, ["task", "result", resp["task_id"]])
            self.assertEqual(result["error_code"], "agent_exit_5")
            self.assertEqual(result["exit_code"], 5)

    def test_concurrency_limits_from_config(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[limits]\nglobal = 2\nmock = 1\n")
            project = create_project(home, tmp_path, "pconc", "git")
            task_ids = []
            for index in range(3):
                prompt = write_file(
                    tmp_path / f"p{index}.txt",
                    f"MOCK_SLEEP 1.2\nMOCK_FINAL S{index}\n",
                )
                resp, _ = submit(home, project["id"], f"sleep {index}", prompt)
                task_ids.append(resp["task_id"])
            max_running = 0
            deadline = time.time() + 30
            while time.time() < deadline:
                sample = query_rows(
                    home,
                    "SELECT status, COUNT(*) AS c FROM tasks GROUP BY status",
                )
                counts = {row["status"]: row["c"] for row in sample}
                max_running = max(max_running, counts.get("running", 0))
                if counts.get("queued", 0) == 0 and counts.get("running", 0) == 0:
                    break
                time.sleep(0.05)
            self.assertLessEqual(max_running, 1)
            for tid in task_ids:
                self.assertEqual(wait_task(home, tid)["status"], "done")
            # Overlap from DB turn timestamps: no two mock tasks overlap.
            rows = query_rows(
                home,
                "SELECT started_at, finished_at FROM task_turns ORDER BY started_at",
            )
            self.assertTrue(all(r["started_at"] and r["finished_at"] for r in rows))
            events = []
            for row in rows:
                events.append((_parse_ts(row["started_at"]), 1))
                events.append((_parse_ts(row["finished_at"]), 0))
            events.sort(key=lambda item: (item[0], item[1]))
            active = 0
            max_overlap = 0
            for _, kind in events:
                active += 1 if kind == 1 else -1
                max_overlap = max(max_overlap, active)
            self.assertLessEqual(max_overlap, 1)

    def test_cancel_kills_worker_and_agent(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcancel", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_SLEEP 30\nMOCK_FINAL NEVER\n")
            resp, _ = submit(home, project["id"], "long sleep", prompt)
            tid = resp["task_id"]

            def running_with_pids():
                data, _ = orch_json(home, ["task", "status", tid])
                if data["status"] == "running" and data.get("agent_pid"):
                    return data
                return None

            running = wait_until(running_with_pids, timeout=15, interval=0.15, message="task running")
            worker_pid, agent_pid = running["worker_pid"], running["agent_pid"]
            cancelled, _ = orch_json(home, ["task", "cancel", tid])
            self.assertTrue(cancelled["cancelled"])
            self.assertEqual(cancelled["status"], "cancelled")
            wait_dead(worker_pid)
            wait_dead(agent_pid)
            status, _ = orch_json(home, ["task", "status", tid])
            self.assertEqual(status["status"], "cancelled")
            self.assertEqual(status["latest_turn"]["status"], "cancelled")
            again, _ = orch_json(home, ["task", "cancel", tid])
            self.assertFalse(again["cancelled"])
            self.assertTrue(again["already_terminal"])

    def test_timeout_kills_process(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "ptimeout", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_SLEEP 30\nMOCK_FINAL NEVER\n")
            resp, _ = submit(home, project["id"], "timeout task", prompt, extra=["--timeout", "1s"])
            tid = resp["task_id"]
            self.assertEqual(resp["timeout_sec"], 1)
            status = wait_task(home, tid, timeout=25)
            self.assertEqual(status["status"], "timeout")
            self.assertEqual(status["error_code"], "timeout")
            self.assertGreaterEqual(status["duration_ms"] or 0, 900)
            wait_dead(status["agent_pid"])
            wait_dead(status["worker_pid"])

    def test_cmd_agent_timeout_kills_subtree_and_keeps_artifacts(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcmdtimeout", "git")
            cmd, pid_file, marker = write_cmd_hang_agent(tmp_path, "cmdtimeout")
            _configure_cmd_codex(home, cmd)
            prompt = write_file(tmp_path / "p.txt", "IGNORED\n")
            start = time.monotonic()
            resp, _ = submit(
                home, project["id"], "cmd timeout", prompt, agent="codex",
                extra=["--timeout", "4s"],
            )
            tid = resp["task_id"]
            wait_until(pid_file.exists, timeout=6, interval=0.05, message="cmd child pid file")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            status = wait_task(home, tid, timeout=25)
            self.assertLess(time.monotonic() - start, 12)
            self.assertEqual(status["status"], "timeout", status)
            self.assertEqual(status["error_code"], "timeout")
            wait_dead(child_pid, timeout=3)
            self.assertFalse(marker.exists())
            turn_dir = home / "runs" / tid / "turn_1"
            for name in ("meta.json", "result.md", "events.jsonl", "stderr.log", "diff.patch"):
                self.assertTrue((turn_dir / name).is_file(), name)

    def test_cmd_agent_cancel_kills_subtree(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcmdcancel", "git")
            cmd, pid_file, marker = write_cmd_hang_agent(tmp_path, "cmdcancel")
            _configure_cmd_codex(home, cmd)
            prompt = write_file(tmp_path / "p.txt", "IGNORED\n")
            resp, _ = submit(home, project["id"], "cmd cancel", prompt, agent="codex")
            tid = resp["task_id"]
            wait_until(pid_file.exists, timeout=6, interval=0.05, message="cmd child pid file")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            pids = query_rows(
                home, "SELECT worker_pid, agent_pid FROM tasks WHERE id = ?", (tid,),
            )[0]
            cancelled, _ = orch_json(home, ["task", "cancel", tid])
            self.assertTrue(cancelled["cancelled"])
            wait_dead(child_pid, timeout=4)
            wait_dead(pids["agent_pid"], timeout=4)
            wait_dead(pids["worker_pid"], timeout=4)
            self.assertFalse(marker.exists())

    def test_cmd_agent_ownership_loss_kills_subtree(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcmdorphan", "git")
            cmd, pid_file, marker = write_cmd_hang_agent(tmp_path, "cmdorphan")
            _configure_cmd_codex(home, cmd)
            prompt = write_file(tmp_path / "p.txt", "IGNORED\n")
            resp, _ = submit(home, project["id"], "cmd orphan", prompt, agent="codex")
            tid = resp["task_id"]
            wait_until(pid_file.exists, timeout=6, interval=0.05, message="cmd child pid file")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            pids = query_rows(
                home, "SELECT worker_pid, agent_pid FROM tasks WHERE id = ?", (tid,),
            )[0]
            execute_sql(
                home,
                "UPDATE tasks SET status = 'failed', error_code = 'worker_lost' WHERE id = ?",
                (tid,),
            )
            wait_dead(child_pid, timeout=4)
            wait_dead(pids["agent_pid"], timeout=4)
            wait_dead(pids["worker_pid"], timeout=4)
            self.assertFalse(marker.exists())

    def test_worker_lost_reconciliation(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "plost", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_SLEEP 30\nMOCK_FINAL NEVER\n")
            resp, _ = submit(home, project["id"], "lost worker", prompt)
            tid = resp["task_id"]

            def running_with_pids():
                data, _ = orch_json(home, ["task", "status", tid])
                if data["status"] == "running" and data.get("agent_pid"):
                    return data
                return None

            running = wait_until(running_with_pids, timeout=15, interval=0.15, message="task running")
            worker_pid, agent_pid = running["worker_pid"], running["agent_pid"]
            kill_pid(worker_pid)
            wait_dead(worker_pid)
            time.sleep(0.2)
            status, _ = orch_json(home, ["task", "status", tid])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "worker_lost")
            self.assertEqual(status["latest_turn"]["status"], "failed")
            self.assertEqual(status["latest_turn"]["error_code"], "worker_lost")
            # orch must clean up the orphaned agent process itself
            wait_dead(agent_pid)

    def test_dead_worker_frees_slot_and_next_queued_task_runs(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[limits]\nglobal = 1\nmock = 1\n")
            project = create_project(home, tmp_path, "pdeadslot", "git")
            pa = write_file(tmp_path / "pa.txt", "MOCK_SLEEP 30\nMOCK_FINAL A\n")
            pb = write_file(tmp_path / "pb.txt", "MOCK_SLEEP 0.1\nMOCK_FINAL B_DONE\n")
            a, _ = submit(home, project["id"], "task a", pa)
            tid_a = a["task_id"]
            tid_b = None
            pids = set()

            def a_running():
                row = query_rows(
                    home,
                    "SELECT status, worker_pid, agent_pid FROM tasks WHERE id = ?", (tid_a,),
                )[0]
                if row["status"] == "running" and row["agent_pid"]:
                    return row
                return None

            try:
                row_a = wait_until(a_running, timeout=15, interval=0.1, message="task A running")
                worker_a, agent_a = row_a["worker_pid"], row_a["agent_pid"]
                pids.update([worker_a, agent_a])
                b, _ = submit(home, project["id"], "task b", pb)
                tid_b = b["task_id"]
                row_b = query_rows(
                    home, "SELECT status, worker_pid FROM tasks WHERE id = ?", (tid_b,),
                )[0]
                self.assertEqual(row_b["status"], "queued")
                if row_b.get("worker_pid"):
                    pids.add(row_b["worker_pid"])
                kill_pid(worker_a)
                wait_dead(worker_a)

                # Poll DB directly: only B's waiting worker can reconcile A and free the slot.
                def b_terminal():
                    try:
                        row = query_rows(
                            home, "SELECT status FROM tasks WHERE id = ?", (tid_b,),
                        )[0]
                    except sqlite3.OperationalError:
                        return None
                    if row["status"] in ("done", "failed", "timeout", "cancelled"):
                        return row["status"]
                    return None

                status_b = wait_until(b_terminal, timeout=30, interval=0.1, message="task B terminal")
                self.assertEqual(status_b, "done")
                result_b, _ = orch_json(home, ["task", "result", tid_b])
                self.assertEqual(result_b["final_message"].strip(), "B_DONE")
                row_a_after = query_rows(
                    home,
                    "SELECT status, error_code FROM tasks WHERE id = ?", (tid_a,),
                )[0]
                self.assertEqual(row_a_after["status"], "failed")
                self.assertEqual(row_a_after["error_code"], "worker_lost")
                turns_a = query_rows(
                    home, "SELECT status, error_code FROM task_turns WHERE task_id = ?", (tid_a,),
                )
                self.assertEqual(turns_a[0]["status"], "failed")
                self.assertEqual(turns_a[0]["error_code"], "worker_lost")
                wait_dead(agent_a)
            finally:
                for tid in (tid_a, tid_b):
                    if not tid:
                        continue
                    try:
                        orch_json(home, ["task", "cancel", tid], expect_ok=False)
                    except Exception:
                        pass
                try:
                    rows = query_rows(
                        home,
                        "SELECT worker_pid, agent_pid FROM tasks WHERE id IN (?, ?)",
                        (tid_a, tid_b or ""),
                    )
                    for row in rows:
                        for key in ("worker_pid", "agent_pid"):
                            if row.get(key):
                                pids.add(row[key])
                except Exception:
                    pass
                for pid in pids:
                    try:
                        wait_dead(pid)
                    except AssertionError:
                        kill_pid(pid)
                        try:
                            wait_dead(pid)
                        except AssertionError:
                            pass

    def test_queued_worker_death_is_reconciled(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[limits]\nglobal = 1\nmock = 1\n")
            project = create_project(home, tmp_path, "pqueuedlost", "git")
            pa = write_file(tmp_path / "pa.txt", "MOCK_SLEEP 30\nMOCK_FINAL A\n")
            pb = write_file(tmp_path / "pb.txt", "MOCK_FINAL B\n")
            a, _ = submit(home, project["id"], "task a", pa)
            tid_a = a["task_id"]

            def a_running():
                data, _ = orch_json(home, ["task", "status", tid_a])
                if data["status"] == "running" and data.get("agent_pid"):
                    return data
                return None

            running_a = wait_until(a_running, timeout=15, interval=0.1, message="task A running")
            b, _ = submit(home, project["id"], "task b", pb)
            tid_b = b["task_id"]
            row_b = query_rows(
                home, "SELECT status, worker_pid FROM tasks WHERE id = ?", (tid_b,),
            )[0]
            self.assertEqual(row_b["status"], "queued")
            self.assertTrue(row_b["worker_pid"])
            kill_pid(row_b["worker_pid"])
            wait_dead(row_b["worker_pid"])
            status_b, _ = orch_json(home, ["task", "status", tid_b])
            self.assertEqual(status_b["status"], "failed")
            self.assertEqual(status_b["error_code"], "worker_lost")
            self.assertEqual(status_b["latest_turn"]["status"], "failed")
            self.assertEqual(status_b["latest_turn"]["error_code"], "worker_lost")
            turns = query_rows(
                home, "SELECT status, error_code FROM task_turns WHERE task_id = ?", (tid_b,),
            )
            self.assertEqual(turns[0]["status"], "failed")
            self.assertEqual(turns[0]["error_code"], "worker_lost")
            orch_json(home, ["task", "cancel", tid_a])
            wait_dead(running_a["worker_pid"])
            wait_dead(running_a["agent_pid"])

    def test_setup_cmd_timeout_kills_process_tree(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[timeouts]\nsetup_sec = 1\n")
            script = write_file(
                tmp_path / "hang.py",
                "import subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                "with open(sys.argv[1], 'w', encoding='utf-8') as handle:\n"
                "    handle.write(str(child.pid))\n"
                "time.sleep(30)\n",
            )
            pid_file = tmp_path / "grandchild.pid"
            setup_cmd = f'"{PYTHON}" "{script}" "{pid_file}"'
            project = create_project(
                home, tmp_path, "psetupto", "git", extra=["--setup-cmd", setup_cmd],
            )
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL NEVER\n")
            start = time.monotonic()
            resp, _ = submit(home, project["id"], "setup timeout", prompt)
            status = wait_task(home, resp["task_id"], timeout=20)
            self.assertLess(time.monotonic() - start, 15)
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "setup_failed")
            setup_log = (home / "runs" / resp["task_id"] / "turn_1" / "setup.log").read_text(
                encoding="utf-8",
            )
            self.assertIn("TIMEOUT after 1.0s", setup_log)
            wait_until(pid_file.exists, timeout=5, interval=0.05, message="grandchild pid file")
            grandchild = int(pid_file.read_text(encoding="utf-8").strip())
            wait_dead(grandchild)

    def test_run_process_shell_timeout_returns_promptly(self):
        from orch.util import run_process
        start = time.monotonic()
        _code, _out, _err, timed_out = run_process(
            f'"{PYTHON}" -c "import time; time.sleep(30)"',
            shell=True, timeout=1.0, text=True,
        )
        self.assertTrue(timed_out)
        self.assertLess(time.monotonic() - start, 15)


if __name__ == "__main__":
    unittest.main()
