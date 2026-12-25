import sqlite3
import time
from pathlib import Path

from .errors import OrchError

SCHEMA_VERSION = 2
TASK_NEW_COLUMNS = (
    ("active_turn_id", "TEXT"),
    ("worker_token", "TEXT"),
    ("agent_token", "TEXT"),
    ("integration_run_id", "TEXT"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    base_ref TEXT,
    setup_cmd TEXT,
    verify_cmd TEXT,
    default_agent TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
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
    worker_token TEXT,
    agent_pid INTEGER,
    agent_token TEXT,
    active_turn_id TEXT,
    integration_run_id TEXT,
    verify_status TEXT,
    conflict_files TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id)
);
CREATE TABLE IF NOT EXISTS task_turns (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL,
    prompt_path TEXT,
    run_dir TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    error_code TEXT,
    session_id TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE (task_id, turn_no),
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);
CREATE TABLE IF NOT EXISTS advisor_decisions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    decision_type TEXT NOT NULL DEFAULT 'task_submit',
    provider_id TEXT NOT NULL,
    effective_provider_id TEXT NOT NULL,
    model_version TEXT,
    mode TEXT NOT NULL,
    input_json TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    advice_json TEXT NOT NULL,
    advice_status TEXT NOT NULL,
    fallback_used INTEGER NOT NULL DEFAULT 0,
    fallback_reason TEXT,
    applied_fields_json TEXT NOT NULL DEFAULT '[]',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    created_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);
CREATE INDEX IF NOT EXISTS idx_turns_task ON task_turns(task_id);
CREATE INDEX IF NOT EXISTS idx_decisions_task ON advisor_decisions(task_id);
"""


def db_path(home):
    return Path(home) / "state.db"


def connect(home):
    conn = sqlite3.connect(str(db_path(home)), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(home):
    conn = connect(home)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise OrchError(
                "db_version_unsupported",
                f"database version {version} is newer than supported {SCHEMA_VERSION}",
            )
        if version == SCHEMA_VERSION:
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        error = None
        for _ in range(50):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                error = exc
                text = str(exc).lower()
                if "locked" not in text and "busy" not in text:
                    raise
                time.sleep(0.05)
        else:
            raise error
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise OrchError(
                    "db_version_unsupported",
                    f"database version {version} is newer than supported {SCHEMA_VERSION}",
                )
            if version < SCHEMA_VERSION:
                has_tasks = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
                ).fetchone() is not None
                statements = [s.strip() for s in SCHEMA.split(";") if s.strip()]
                table_statements = [
                    s for s in statements if s.upper().startswith("CREATE TABLE")
                ]
                index_statements = [
                    s for s in statements if not s.upper().startswith("CREATE TABLE")
                ]
                for statement in table_statements:
                    conn.execute(statement)
                if has_tasks:
                    existing = {
                        row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
                    }
                    for name, decl in TASK_NEW_COLUMNS:
                        if name not in existing:
                            conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")
                for statement in index_statements:
                    try:
                        conn.execute(statement)
                    except sqlite3.OperationalError:
                        pass
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
    finally:
        conn.close()


def row_to_dict(row):
    return dict(row) if row is not None else None


def fetchone(conn, sql, params=()):
    return row_to_dict(conn.execute(sql, params).fetchone())


def fetchall(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
