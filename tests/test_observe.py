import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from helpers import (
    create_project, execute_sql, orch_json, run_orch, submit, temp_dir,
    wait_task, write_file,
)
from orch import db
from orch.task_ops import task_status


def _utc(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _setup_conn(home, tmp_path):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    db.init_db(home)
    conn = db.connect(home)
    conn.execute(
        "INSERT INTO projects (id, name, path, kind, created_at) VALUES (?, ?, ?, ?, ?)",
        ("proj_obs", "proj_obs", str(tmp_path), "folder", _utc(datetime.now(timezone.utc))),
    )
    return conn


class TaskStatusObserveTest(unittest.TestCase):
    def test_status_elapsed_and_heartbeat_fields_finished_and_running(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            conn = _setup_conn(tmp_path / "home", tmp_path)
            try:
                conn.execute(
                    "INSERT INTO tasks (id, project_id, kind, title, task_type, status,"
                    " created_at, updated_at) VALUES (?, ?, 'task', 'done', 'edit', 'done', ?, ?)",
                    ("task_done", "proj_obs", "2026-01-01T00:00:00Z", "2026-01-01T00:00:15Z"),
                )
                conn.execute(
                    "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status,"
                    " created_at, started_at, finished_at) VALUES (?, ?, 1, ?, 'done', ?, ?, ?)",
                    ("turn_done", "task_done", str(tmp_path / "runs" / "task_done" / "turn_1"),
                     "2026-01-01T00:00:00Z", "2026-01-01T00:00:03Z", "2026-01-01T00:00:15Z"),
                )
                payload = task_status(conn, {}, tmp_path / "home", "task_done")
                self.assertEqual(payload["elapsed_sec"], 12)
                self.assertEqual(payload["heartbeat_at"], "2026-01-01T00:00:15Z")
                self.assertIsNone(payload["heartbeat_age_sec"])

                now = datetime.now(timezone.utc)
                started = _utc(now - timedelta(seconds=20))
                heartbeat = _utc(now - timedelta(seconds=7))
                conn.execute(
                    "INSERT INTO tasks (id, project_id, kind, title, task_type, status,"
                    " created_at, updated_at) VALUES (?, ?, 'task', 'run', 'edit', 'running', ?, ?)",
                    ("task_run", "proj_obs", started, heartbeat),
                )
                conn.execute(
                    "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status,"
                    " created_at, started_at) VALUES (?, ?, 1, ?, 'running', ?, ?)",
                    ("turn_run", "task_run", str(tmp_path / "runs" / "task_run" / "turn_1"),
                     started, started),
                )
                payload = task_status(conn, {}, tmp_path / "home", "task_run")
                self.assertGreaterEqual(payload["elapsed_sec"], 20)
                self.assertEqual(payload["heartbeat_at"], heartbeat)
                self.assertGreaterEqual(payload["heartbeat_age_sec"], 7)

                conn.execute(
                    "INSERT INTO tasks (id, project_id, kind, title, task_type, status,"
                    " created_at, updated_at) VALUES (?, ?, 'task', 'queued', 'edit', 'queued',"
                    " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    ("task_queued", "proj_obs"),
                )
                payload = task_status(conn, {}, tmp_path / "home", "task_queued")
                self.assertIsNone(payload["elapsed_sec"])
                self.assertEqual(payload["heartbeat_at"], "2026-01-01T00:00:00Z")
                self.assertIsNone(payload["heartbeat_age_sec"])
            finally:
                conn.close()

    def test_worker_heartbeat_refreshes_running_task(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pbeat", "git")
            prompt = write_file(tmp_path / "beat.md", "MOCK_SLEEP 12\nMOCK_FINAL BEAT\n")
            resp, _ = submit(home, project["id"], "heartbeat task", prompt)
            tid = resp["task_id"]
            deadline = time.time() + 15
            running = None
            while time.time() < deadline:
                status, _ = orch_json(home, ["task", "status", tid])
                # agent_pid 与启动时 updated_at 在同一次 SQL 更新中写入
                if status["status"] == "running" and status.get("agent_pid"):
                    running = status
                    break
                time.sleep(0.1)
            self.assertIsNotNone(running, "task never reached running")
            initial_updated = running["heartbeat_at"]
            self.assertIsInstance(running["heartbeat_age_sec"], int)
            self.assertIsInstance(running["elapsed_sec"], int)
            refreshed = None
            deadline = time.time() + 15
            while time.time() < deadline:
                status, _ = orch_json(home, ["task", "status", tid])
                if status["heartbeat_at"] != initial_updated:
                    refreshed = status
                    break
                time.sleep(0.15)
            self.assertIsNotNone(refreshed, "heartbeat_at was not refreshed")
            self.assertGreaterEqual(refreshed["elapsed_sec"], 5)
            self.assertIsInstance(refreshed["heartbeat_age_sec"], int)
            self.assertLess(refreshed["heartbeat_age_sec"], 5)
            self.assertEqual(wait_task(home, tid, timeout=40)["status"], "done")


class TaskWaitTest(unittest.TestCase):
    def test_wait_already_done_and_wait_for_completion(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pwait", "git")
            p1 = write_file(tmp_path / "w1.md", "MOCK_WRITE w1.txt x\nMOCK_FINAL WAIT_DONE\n")
            r1, _ = submit(home, project["id"], "wait done", p1)
            self.assertEqual(wait_task(home, r1["task_id"])["status"], "done")
            waited, _ = orch_json(
                home, ["task", "wait", r1["task_id"], "--timeout", "30s"],
            )
            self.assertTrue(waited["ok"])
            self.assertEqual(waited["status"], "done")
            self.assertEqual(waited["final_message"].strip(), "WAIT_DONE")
            self.assertEqual(waited["task_id"], r1["task_id"])
            result, _ = orch_json(home, ["task", "result", r1["task_id"]])
            self.assertEqual(set(result.keys()) - {"ok"}, set(waited.keys()) - {"ok"})

            p2 = write_file(tmp_path / "w2.md", "MOCK_SLEEP 1.2\nMOCK_FINAL WAIT_COMPLETE\n")
            r2, _ = submit(home, project["id"], "wait completion", p2)
            waited2, _ = orch_json(
                home, ["task", "wait", r2["task_id"], "--timeout", "20s"], timeout=40,
            )
            self.assertEqual(waited2["status"], "done")
            self.assertEqual(waited2["final_message"].strip(), "WAIT_COMPLETE")

    def test_wait_timeout_group_and_invalid_arguments(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pwait2", "git")
            slow = write_file(tmp_path / "slow.md", "MOCK_SLEEP 4\nMOCK_FINAL SLOW\n")
            resp, _ = submit(home, project["id"], "slow task", slow)
            tid = resp["task_id"]
            data, proc = orch_json(
                home, ["task", "wait", tid, "--timeout", "1s"],
                expect_ok=False, timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"]["code"], "wait_timeout")
            self.assertEqual(data["error"]["data"]["task_id"], tid)
            self.assertIn(data["error"]["data"]["status"], ("queued", "running"))
            self.assertEqual(data["error"]["data"]["timeout_sec"], 1)
            orch_json(home, ["task", "cancel", tid])

            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "g"],
            )
            data, _ = orch_json(
                home, ["task", "wait", group["group_id"], "--timeout", "5s"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            self.assertIn("task list", data["error"]["message"])

            data, _ = orch_json(
                home, ["task", "wait", tid, "--timeout", "not-a-duration"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["task", "wait", "task_missing", "--timeout", "2s"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")


class TaskLogsTest(unittest.TestCase):
    def test_logs_tail_redaction_turn_selection_and_missing_files(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "plogs", "git")
            p1 = write_file(tmp_path / "l1.md", "MOCK_WRITE l.txt x\nMOCK_FINAL TURN_ONE\n")
            r1, _ = submit(home, project["id"], "logs task", p1)
            tid = r1["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            p2 = write_file(tmp_path / "l2.md", "MOCK_FINAL TURN_TWO\n")
            orch_json(home, ["task", "continue", tid, "--prompt-file", str(p2)])
            self.assertEqual(wait_task(home, tid)["status"], "done")

            latest, _ = orch_json(home, ["task", "logs", tid])
            self.assertEqual(latest["turn_no"], 2)
            self.assertEqual(latest["status"], "done")
            self.assertIn("TURN_TWO", latest["result"])
            self.assertTrue(latest["ok"])

            turn1_dir = home / "runs" / tid / "turn_1"
            write_file(turn1_dir / "events.jsonl", "e1\ne2\ne3\ne4\ne5\n")
            write_file(turn1_dir / "stderr.log", "s1\ns2\ns3 sk-logsfake123456\n")
            write_file(turn1_dir / "result.md", "r1\nr2\nr3\nr4\n")
            logs, _ = orch_json(home, ["task", "logs", tid, "--turn", "1", "--tail", "2"])
            self.assertEqual(logs["turn_no"], 1)
            self.assertEqual(logs["events"], "e4\ne5")
            self.assertTrue(logs["events_truncated"])
            self.assertEqual(logs["stderr"], "s2\ns3 [REDACTED]")
            self.assertNotIn("sk-logsfake123456", logs["stderr"])
            self.assertTrue(logs["stderr_truncated"])
            self.assertEqual(logs["result"], "r3\nr4")
            self.assertTrue(logs["result_truncated"])

            turn2_dir = home / "runs" / tid / "turn_2"
            for name in ("events.jsonl", "stderr.log", "result.md"):
                path = turn2_dir / name
                if path.exists():
                    path.unlink()
            missing, _ = orch_json(home, ["task", "logs", tid, "--turn", "2", "--tail", "5"])
            self.assertEqual(missing["events"], "")
            self.assertEqual(missing["stderr"], "")
            self.assertEqual(missing["result"], "")
            self.assertFalse(missing["events_truncated"])
            self.assertFalse(missing["stderr_truncated"])
            self.assertFalse(missing["result_truncated"])

            text = run_orch(home, ["task", "logs", tid, "--turn", "1"])
            self.assertEqual(text.returncode, 0, text.stderr)
            for section in ("[events]", "[stderr]", "[result]"):
                self.assertIn(section, text.stdout)
            status_text = run_orch(home, ["task", "status", tid])
            self.assertEqual(status_text.returncode, 0, status_text.stderr)
            self.assertIn("elapsed_sec=", status_text.stdout)
            self.assertIn("heartbeat_at=", status_text.stdout)

            data, _ = orch_json(
                home, ["task", "logs", tid, "--turn", "99"], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")
            data, _ = orch_json(
                home, ["task", "logs", tid, "--tail", "0"], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["task", "logs", tid, "--tail", "abc"], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")

            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "gl"],
            )
            data, _ = orch_json(
                home, ["task", "logs", group["group_id"]], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["task", "logs", "task_missing"], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")

            execute_sql(
                home,
                "INSERT INTO tasks (id, project_id, kind, title, task_type, status,"
                " created_at, updated_at) VALUES ('task_noturn', ?, 'task', 'no turn',"
                " 'edit', 'queued', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (project["id"],),
            )
            data, _ = orch_json(
                home, ["task", "logs", "task_noturn"], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")


class TailFileTest(unittest.TestCase):
    def test_tail_file_missing_empty_and_no_trailing_newline(self):
        from orch.observe_ops import _tail_file

        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            self.assertEqual(_tail_file(tmp_path / "missing.log", 3), ("", False))
            empty = tmp_path / "empty.log"
            empty.write_bytes(b"")
            self.assertEqual(_tail_file(empty, 3), ("", False))
            no_nl = tmp_path / "no_nl.log"
            no_nl.write_text("first\nsecond\nthird", encoding="utf-8", newline="\n")
            self.assertEqual(_tail_file(no_nl, 2), ("second\nthird", True))
            self.assertEqual(_tail_file(no_nl, 3), ("first\nsecond\nthird", False))
            self.assertEqual(_tail_file(no_nl, 5), ("first\nsecond\nthird", False))
            with_nl = tmp_path / "with_nl.log"
            with_nl.write_text("a\nb\n", encoding="utf-8", newline="\n")
            self.assertEqual(_tail_file(with_nl, 2), ("a\nb", False))
            self.assertEqual(_tail_file(with_nl, 1), ("b", True))

    def test_tail_file_large_file_seeks_without_read_text(self):
        from orch.observe_ops import _tail_file

        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            path = tmp_path / "big.log"
            lines = [f"line-{i:05d}-" + ("x" * 70) for i in range(2000)]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            self.assertGreater(path.stat().st_size, 64 * 1024)
            with mock.patch.object(
                Path, "read_text", side_effect=AssertionError("read_text called"),
            ):
                text, truncated = _tail_file(path, 4)
                full, full_truncated = _tail_file(path, len(lines))
            self.assertTrue(truncated)
            self.assertEqual(text, "\n".join(lines[-4:]))
            self.assertFalse(full_truncated)
            self.assertEqual(full, "\n".join(lines))

            no_nl_big = tmp_path / "no_nl_big.log"
            no_nl_big.write_text("\n".join(lines), encoding="utf-8", newline="\n")
            self.assertGreater(no_nl_big.stat().st_size, 64 * 1024)
            with mock.patch.object(
                Path, "read_text", side_effect=AssertionError("read_text called"),
            ):
                no_nl_text, no_nl_truncated = _tail_file(no_nl_big, 3)
            self.assertEqual(no_nl_text, "\n".join(lines[-3:]))
            self.assertTrue(no_nl_truncated)

            long_line = "z" * (70 * 1024)
            long_tail = tmp_path / "long_tail.log"
            long_tail.write_text("short\n" + long_line + "\n", encoding="utf-8", newline="\n")
            with mock.patch.object(
                Path, "read_text", side_effect=AssertionError("read_text called"),
            ):
                text, truncated = _tail_file(long_tail, 1)
            self.assertEqual(text, long_line)
            self.assertTrue(truncated)

    def test_tail_file_handles_utf8_multibyte_chunk_boundary(self):
        from orch.observe_ops import _tail_file

        with temp_dir() as tmp:
            path = Path(tmp) / "utf8.log"
            tail_lines = ["尾部一：你好世界", "尾部二：🚀完成"]
            tail_section = "\n" + "\n".join(tail_lines) + "\n"
            prefix_len = 64 * 1024 - len(tail_section.encode("utf-8")) + 1
            prefix = "中" * (prefix_len // 3) + "a" * (prefix_len % 3)
            raw = (prefix + tail_section).encode("utf-8")
            self.assertGreater(len(raw), 64 * 1024)
            self.assertEqual(raw[len(raw) - 64 * 1024] & 0xC0, 0x80)
            path.write_bytes(raw)
            with mock.patch.object(
                Path, "read_text", side_effect=AssertionError("read_text called"),
            ):
                text, truncated = _tail_file(path, 2)
            self.assertEqual(text, "\n".join(tail_lines))
            self.assertTrue(truncated)


if __name__ == "__main__":
    unittest.main()
