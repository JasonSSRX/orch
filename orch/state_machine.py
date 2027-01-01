"""Centralized status vocabulary, transitions and guarded status UPDATEs."""

import re

TASK_STATUSES = ("queued", "running", "done", "failed", "cancelled", "timeout")
TURN_STATUSES = ("queued", "running", "done", "failed", "cancelled", "timeout")
GROUP_STATUSES = ("open", "integrating", "verified", "needs_integration", "failed")

TERMINAL_TASK_STATUSES = ("done", "failed", "cancelled", "timeout")
CLOSED_GROUP_STATUSES = ("verified", "integrating", "needs_integration")
FENCED_GROUP_STATUS_TARGETS = frozenset({"verified", "needs_integration", "failed"})

TASK_TRANSITIONS = {
    "queued": frozenset({"running", "failed", "cancelled"}),
    "running": frozenset({"done", "failed", "timeout", "cancelled"}),
    "done": frozenset({"queued"}),
    "failed": frozenset({"queued"}),
    "cancelled": frozenset({"queued"}),
    "timeout": frozenset({"queued"}),
}
TURN_TRANSITIONS = {
    "queued": frozenset({"running", "failed", "cancelled"}),
    "running": frozenset({"done", "failed", "timeout", "cancelled"}),
    "done": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
    "timeout": frozenset(),
}
GROUP_TRANSITIONS = {
    "open": frozenset({"integrating"}),
    "failed": frozenset({"integrating"}),
    "needs_integration": frozenset({"integrating"}),
    "verified": frozenset({"integrating"}),
    "integrating": frozenset({"verified", "needs_integration", "failed", "integrating"}),
}
TRANSITIONS = {
    "task": TASK_TRANSITIONS,
    "turn": TURN_TRANSITIONS,
    "group": GROUP_TRANSITIONS,
}

STATUSES = {
    "task": TASK_STATUSES,
    "turn": TURN_STATUSES,
    "group": GROUP_STATUSES,
}
TABLES = {
    "task": "tasks",
    "turn": "task_turns",
    "group": "tasks",
}
FIELDS = {
    "task": frozenset({
        "error_code", "exit_code", "duration_ms", "worker_pid", "worker_token",
        "agent_pid", "agent_token", "active_turn_id", "prompt_path", "turn_count",
        "timeout_sec", "verify_status", "conflict_files", "agent_session_id",
        "updated_at", "retry_count",
    }),
    "turn": frozenset({
        "exit_code", "error_code", "session_id", "duration_ms", "finished_at", "started_at",
    }),
    "group": frozenset({
        "integration_run_id", "error_code", "verify_status", "conflict_files",
        "updated_at", "worktree_path", "branch", "base_commit", "worktree_cleaned",
    }),
}
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _validate(kind, to_status, from_statuses, fields):
    if kind not in TABLES:
        raise ValueError(f"unknown state kind: {kind!r}")
    valid_statuses = STATUSES[kind]
    if not isinstance(to_status, str) or to_status not in valid_statuses:
        raise ValueError(f"unknown target status for {kind}: {to_status!r}")
    if isinstance(from_statuses, (str, bytes)):
        raise ValueError("from_statuses must be an iterable of statuses, not a string")
    try:
        raw_sources = list(from_statuses)
    except TypeError:
        raise ValueError("from_statuses must be an iterable of statuses") from None
    if not raw_sources:
        raise ValueError("from_statuses must not be empty")
    sources = []
    for source in raw_sources:
        if not isinstance(source, str) or source not in valid_statuses:
            raise ValueError(f"unknown source status for {kind}: {source!r}")
        if source not in sources:
            sources.append(source)
        if to_status not in TRANSITIONS[kind][source]:
            raise ValueError(f"illegal transition for {kind}: {source} -> {to_status}")
    if fields is None:
        fields = {}
    elif not isinstance(fields, dict):
        raise ValueError("fields must be a dict or None")
    for key in fields:
        if (not isinstance(key, str) or not _IDENTIFIER.fullmatch(key)
                or key == "status" or key not in FIELDS[kind]):
            raise ValueError(f"unsupported field for {kind}: {key!r}")
    return sources, fields


def _assignments(to_status, fields):
    names = ["status = ?"] + [f"{key} = ?" for key in fields]
    return ", ".join(names), [to_status] + list(fields.values())


def transition(conn, kind, row_id, to_status, *, from_statuses, fields=None,
               extra_where="", extra_params=()):
    sources, fields = _validate(kind, to_status, from_statuses, fields)
    if not isinstance(extra_where, str) or not isinstance(extra_params, (tuple, list)):
        raise ValueError("extra_where must be str and extra_params a sequence")
    params = list(extra_params)
    if not extra_where and params:
        raise ValueError("extra_params requires extra_where")
    assignments, values = _assignments(to_status, fields)
    placeholders = ", ".join("?" for _ in sources)
    sql = (
        f"UPDATE {TABLES[kind]} SET {assignments}"
        f" WHERE id = ? AND status IN ({placeholders})"
    )
    if extra_where:
        sql += f" AND ({extra_where})"
    return conn.execute(sql, values + [row_id] + sources + params).rowcount


def transition_where(conn, kind, to_status, *, from_statuses, fields=None,
                     where_sql, params=()):
    sources, fields = _validate(kind, to_status, from_statuses, fields)
    if not isinstance(where_sql, str) or not where_sql.strip():
        raise ValueError("where_sql must be a non-empty string")
    if not isinstance(params, (tuple, list)):
        raise ValueError("params must be a sequence")
    assignments, values = _assignments(to_status, fields)
    placeholders = ", ".join("?" for _ in sources)
    sql = (
        f"UPDATE {TABLES[kind]} SET {assignments}"
        f" WHERE status IN ({placeholders}) AND ({where_sql})"
    )
    return conn.execute(sql, values + sources + list(params)).rowcount
