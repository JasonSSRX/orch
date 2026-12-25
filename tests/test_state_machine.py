import hashlib
import json
import os
import sqlite3
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import (
    PYTHON, create_project, execute_sql, make_env, orch_json, query_rows, submit,
    temp_dir, wait_task, write_file,
)
from orch import db
from orch.config import load_config
from orch.errors import OrchError
from orch.tasks import continue_task, submit_task
from orch.util import run_git

ROOT = Path(__file__).resolve().parents[1]


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _submit_args(project_id, prompt_path, title="comp task", **overrides):
    values = {
        "project": project_id,
        "title": title,
        "agent": "mock",
        "prompt_file": str(prompt_path),
        "task_type": None,
        "permission": None,
        "parent_task": None,
        "priority": None,
        "base_ref": None,
        "timeout": None,
        "scope": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class RegistrationCompensationTest(unittest.TestCase):
    def _assert_no_submit_leftovers(self, home, project):
        counts = query_rows(
            home,
            "SELECT (SELECT COUNT(*) FROM tasks) AS tasks,"
            " (SELECT COUNT(*) FROM task_turns) AS turns,"
            " (SELECT COUNT(*) FROM advisor_decisions) AS decisions",
        )[0]
        self.assertEqual(counts, {"tasks": 0, "turns": 0, "decisions": 0})
        branches = run_git(["branch", "--list", "task/*"], cwd=project["path"])
        self.assertEqual(branches.stdout.strip(), "")
        self.assertFalse((home / "worktrees" / project["id"]).exists())
        self.assertEqual([p for p in (home / "runs").iterdir()], [])

    def test_submit_advisor_and_spawn_failure_rollback_and_cleanup(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcomp", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL X\n")
            cfg = load_config(home)
            conn = db.connect(home)
            try:
                args = _submit_args(project["id"], prompt, title="advisor fail")
                with mock.patch(
                    "orch.tasks._advisor_evaluate", side_effect=RuntimeError("advisor boom"),
                ):
                    with self.assertRaises(OrchError) as ctx:
                        submit_task(conn, cfg, home, args)
                self.assertEqual(ctx.exception.code, "advisor_failed")
                self.assertIn("advisor boom", ctx.exception.message)
                self._assert_no_submit_leftovers(home, project)

                args = _submit_args(project["id"], prompt, title="spawn fail")
                with mock.patch("orch.tasks.spawn_worker", side_effect=OSError("spawn boom")):
                    with self.assertRaises(OrchError) as ctx2:
                        submit_task(conn, cfg, home, args)
                self.assertEqual(ctx2.exception.code, "worker_spawn_failed")
                self.assertIn("spawn boom", ctx2.exception.message)
                self._assert_no_submit_leftovers(home, project)
            finally:
                conn.close()

    def test_continue_failure_preserves_task_and_cleans_turn(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pcontfail", "git")
            p1 = write_file(tmp_path / "p1.txt", "MOCK_FINAL ONE\n")
            resp, _ = submit(home, project["id"], "continue base", p1)
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            fields = (
                "status, error_code, exit_code, worker_pid, agent_pid, worker_token,"
                " agent_token, turn_count, retry_count, timeout_sec, active_turn_id, prompt_path"
            )
            before = query_rows(home, f"SELECT {fields} FROM tasks WHERE id = ?", (tid,))[0]
            advisor_before = query_rows(
                home, "SELECT COUNT(*) AS c FROM advisor_decisions WHERE task_id = ?", (tid,),
            )[0]["c"]
            p2 = write_file(tmp_path / "p2.txt", "MOCK_FINAL TWO\n")
            args = SimpleNamespace(task_id=tid, prompt_file=str(p2), timeout=None)
            cfg = load_config(home)
            conn = db.connect(home)
            try:
                with mock.patch(
                    "orch.tasks._advisor_evaluate", side_effect=RuntimeError("advisor cont"),
                ):
                    with self.assertRaises(OrchError) as ctx:
                        continue_task(conn, cfg, home, args)
                self.assertEqual(ctx.exception.code, "advisor_failed")
                with mock.patch("orch.tasks.spawn_worker", side_effect=OSError("spawn cont")):
                    with self.assertRaises(OrchError) as ctx2:
                        continue_task(conn, cfg, home, args)
                self.assertEqual(ctx2.exception.code, "worker_spawn_failed")
            finally:
                conn.close()
            after = query_rows(home, f"SELECT {fields} FROM tasks WHERE id = ?", (tid,))[0]
            self.assertEqual(after, before)
            turns = query_rows(home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?", (tid,))
            self.assertEqual(turns[0]["c"], 1)
            decisions = query_rows(
                home, "SELECT COUNT(*) AS c FROM advisor_decisions WHERE task_id = ?", (tid,),
            )[0]["c"]
            self.assertEqual(decisions, advisor_before)
            run_dirs = sorted(p.name for p in (home / "runs" / tid).iterdir())
            self.assertEqual(run_dirs, ["turn_1"])

    def test_closed_group_rejects_child_continue(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pclosed", "git")
            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "grp"],
            )
            gid = group["group_id"]
            p1 = write_file(tmp_path / "p1.txt", "MOCK_FINAL CHILD\n")
            child, _ = submit(
                home, project["id"], "child", p1, extra=["--parent-task", gid],
            )
            tid = child["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            p2 = write_file(tmp_path / "p2.txt", "MOCK_FINAL NEXT\n")
            for status in ("verified", "integrating", "needs_integration"):
                execute_sql(home, "UPDATE tasks SET status = ? WHERE id = ?", (status, gid))
                data, proc = orch_json(
                    home, ["task", "continue", tid, "--prompt-file", str(p2)],
                    expect_ok=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(data["error"]["code"], "group_closed")
                turns = query_rows(
                    home, "SELECT COUNT(*) AS c FROM task_turns WHERE task_id = ?", (tid,),
                )
                self.assertEqual(turns[0]["c"], 1)
                self.assertFalse((home / "runs" / tid / "turn_2").exists())


class PromptStorageTest(unittest.TestCase):
    def test_prompt_not_persisted_and_delivered_via_stdin(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pprompt", "git")
            capture = write_file(
                tmp_path / "capture_cli.py",
                "import hashlib, json, sys\n"
                "if '--version' in sys.argv[1:]:\n"
                "    print('capture-cli 1.0.0')\n"
                "    sys.exit(0)\n"
                "prompt = sys.stdin.read()\n"
                "print(json.dumps({'type': 'session', 'session_id': 'capture-sess'}))\n"
                "digest = hashlib.sha256(prompt.encode('utf-8')).hexdigest()\n"
                "msg = f'RECEIVED:{len(prompt)}:{digest}'\n"
                "print(json.dumps({'type': 'assistant', 'message': {'content':"
                " [{'type': 'text', 'text': msg}]}}))\n",
            )
            write_file(
                home / "agents" / "codex.toml",
                "id = \"codex\"\nkind = \"codex\"\nenabled = true\n"
                f"command = [{json.dumps(str(PYTHON))}, {json.dumps(str(capture))}]\n"
                "capabilities = [\"exec_json\", \"resume\", \"read_only\","
                " \"workspace_write\", \"full_access\"]\n",
            )
            marker = "MARKER_SECRET_BODY"
            original = f"{marker}\nsecond line\n"
            prompt_file = write_file(tmp_path / "prompt.txt", original)
            resp, _ = submit(
                home, project["id"], "prompt storage", prompt_file,
                agent="codex", extra=["--permission", "read-only"],
            )
            tid = resp["task_id"]
            write_file(prompt_file, "CHANGED_AFTER_SUBMIT\n")
            status = wait_task(home, tid)
            self.assertEqual(status["status"], "done", status)
            result, _ = orch_json(home, ["task", "result", tid, "--full"])
            expected_sha = hashlib.sha256(original.encode("utf-8")).hexdigest()
            self.assertEqual(
                result["final_message"].strip(),
                f"RECEIVED:{len(original)}:{expected_sha}",
            )
            turn_dir = home / "runs" / tid / "turn_1"
            prompt_meta = (turn_dir / "prompt.md").read_text(encoding="utf-8")
            self.assertNotIn(marker, prompt_meta)
            self.assertIn(f"prompt_chars: {len(original)}", prompt_meta)
            self.assertIn(f"prompt_sha256: {expected_sha}", prompt_meta)
            self.assertIn("storage: delivered_via_worker_stdin", prompt_meta)
            for path in home.rglob("*"):
                if path.is_file():
                    self.assertNotIn(marker.encode("utf-8"), path.read_bytes(), str(path))
            conn = sqlite3.connect(str(home / "state.db"))
            conn.row_factory = sqlite3.Row
            try:
                tables = [
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                ]
                for table in tables:
                    for row in conn.execute(f'SELECT * FROM "{table}"'):
                        for value in tuple(row):
                            self.assertNotIn(marker, str(value), f"{table}: {value}")
            finally:
                conn.close()

    def test_empty_worker_stdin_marks_prompt_missing(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pempty", "git")
            task_id = "task_noprompt"
            turn_id = "turn_noprompt"
            now = _now()
            run_dir = home / "runs" / task_id / "turn_1"
            execute_sql(
                home,
                "INSERT INTO tasks (id, project_id, kind, title, agent_id, task_type, permission,"
                " status, turn_count, timeout_sec, priority, active_turn_id, conflict_files,"
                " created_at, updated_at) VALUES (?, ?, 'task', 'no prompt', 'mock', 'review',"
                " 'read-only', 'queued', 1, 30, 'normal', ?, '[]', ?, ?)",
                (task_id, project["id"], turn_id, now, now),
            )
            execute_sql(
                home,
                "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, created_at)"
                " VALUES (?, ?, 1, ?, 'queued', ?)",
                (turn_id, task_id, str(run_dir), now),
            )
            env = make_env(home)
            env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            proc = subprocess.run(
                [str(PYTHON), "-B", "-m", "orch", "_worker", task_id, turn_id],
                cwd=str(ROOT), env=env, input="", capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            status = query_rows(
                home, "SELECT status, error_code FROM tasks WHERE id = ?", (task_id,),
            )[0]
            self.assertEqual(status, {"status": "failed", "error_code": "prompt_missing"})
            turn = query_rows(
                home, "SELECT status, error_code FROM task_turns WHERE id = ?", (turn_id,),
            )[0]
            self.assertEqual(turn, {"status": "failed", "error_code": "prompt_missing"})
            meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["status"], "failed")
            self.assertEqual(meta["error_code"], "prompt_missing")
            self.assertIn("prompt_missing", (run_dir / "result.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
