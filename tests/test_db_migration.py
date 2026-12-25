import os
import sqlite3
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path

from helpers import PYTHON, temp_dir
from orch.db import SCHEMA_VERSION, TASK_NEW_COLUMNS, init_db
from orch.errors import OrchError

ROOT = Path(__file__).resolve().parents[1]
OLD_TASKS_SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    parent_task_id TEXT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    agent_id TEXT,
    task_type TEXT NOT NULL,
    change_scope TEXT NOT NULL DEFAULT '[]',
    permission TEXT,
    prompt_path TEXT,
    status TEXT NOT NULL,
    error_code TEXT,
    base_ref TEXT,
    base_commit TEXT,
    branch TEXT,
    worktree_path TEXT,
    worktree_cleaned INTEGER NOT NULL DEFAULT 0,
    agent_session_id TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    exit_code INTEGER,
    duration_ms INTEGER,
    retry_count INTEGER NOT NULL DEFAULT 0,
    timeout_sec INTEGER,
    priority TEXT NOT NULL DEFAULT 'normal',
    worker_pid INTEGER,
    agent_pid INTEGER,
    verify_status TEXT,
    conflict_files TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _columns(db_file):
    conn = sqlite3.connect(str(db_file))
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    finally:
        conn.close()


def _version(db_file):
    conn = sqlite3.connect(str(db_file))
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


class DbMigrationTest(unittest.TestCase):
    def test_new_db_has_current_schema(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            init_db(home)
            self.assertEqual(_version(home / "state.db"), SCHEMA_VERSION)
            columns = _columns(home / "state.db")
            for name, _decl in TASK_NEW_COLUMNS:
                self.assertIn(name, columns)

    def test_old_db_migrates_and_preserves_rows(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            db_file = home / "state.db"
            conn = sqlite3.connect(str(db_file))
            try:
                conn.executescript(OLD_TASKS_SCHEMA)
                now = _now()
                conn.execute(
                    "INSERT INTO tasks (id, project_id, kind, title, task_type, status,"
                    " created_at, updated_at) VALUES ('task_old', 'proj_old', 'task',"
                    " 'old', 'edit', 'done', ?, ?)",
                    (now, now),
                )
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
            finally:
                conn.close()
            init_db(home)
            self.assertEqual(_version(db_file), SCHEMA_VERSION)
            columns = _columns(db_file)
            for name, _decl in TASK_NEW_COLUMNS:
                self.assertIn(name, columns)
            conn = sqlite3.connect(str(db_file))
            try:
                row = conn.execute("SELECT id, status FROM tasks WHERE id = 'task_old'").fetchone()
            finally:
                conn.close()
            self.assertEqual(row, ("task_old", "done"))

    def test_newer_db_version_is_rejected(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            init_db(home)
            db_file = home / "state.db"
            conn = sqlite3.connect(str(db_file))
            try:
                conn.execute("PRAGMA user_version = 99")
                conn.commit()
            finally:
                conn.close()
            with self.assertRaises(OrchError) as ctx:
                init_db(home)
            self.assertEqual(ctx.exception.code, "db_version_unsupported")
            self.assertEqual(_version(db_file), 99)

    def test_concurrent_first_open_is_safe(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            code = (
                "from orch.db import init_db\n"
                f"init_db(r'{home}')\n"
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            procs = [
                subprocess.Popen(
                    [str(PYTHON), "-B", "-c", code],
                    cwd=str(ROOT),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                for _ in range(4)
            ]
            results = []
            for proc in procs:
                out, err = proc.communicate(timeout=30)
                results.append((proc.returncode, out, err))
            for returncode, out, err in results:
                self.assertEqual(returncode, 0, f"stdout={out!r} stderr={err!r}")
            db_file = home / "state.db"
            self.assertEqual(_version(db_file), SCHEMA_VERSION)
            columns = _columns(db_file)
            for name, _decl in TASK_NEW_COLUMNS:
                self.assertIn(name, columns)


if __name__ == "__main__":
    unittest.main()
