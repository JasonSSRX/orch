from . import db

PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}


def _priority_rank(priority):
    return PRIORITY_RANK.get(priority, PRIORITY_RANK["normal"])


def _candidate_sort_key(row):
    return (
        _priority_rank(row.get("priority")),
        row.get("created_at") or "",
        row.get("task_id") or "",
        int(row.get("turn_no") or 0),
    )


def pick_claim_candidate(conn, cfg):
    rows = db.fetchall(
        conn,
        "SELECT t.id AS task_id, t.agent_id AS agent_id, t.priority AS priority,"
        " t.created_at AS created_at, tt.id AS turn_id, tt.turn_no AS turn_no"
        " FROM task_turns tt JOIN tasks t ON t.id = tt.task_id"
        " WHERE tt.status = 'queued' AND t.status = 'queued'",
    )
    rows.sort(key=_candidate_sort_key)
    limits = cfg.get("limits", {}) or {}
    global_limit = int(limits.get("global", 3))
    default_agent_limit = int(limits.get("default_agent_concurrency", 1))
    running_rows = db.fetchall(
        conn,
        "SELECT agent_id, COUNT(*) AS c FROM tasks WHERE status = 'running' GROUP BY agent_id",
    )
    running_global = sum(int(row["c"]) for row in running_rows)
    if running_global >= global_limit:
        return None
    running_agent = {row["agent_id"]: int(row["c"]) for row in running_rows}
    for row in rows:
        agent_id = row.get("agent_id")
        agent_limit = int(limits.get(agent_id, default_agent_limit))
        if running_agent.get(agent_id, 0) >= agent_limit:
            continue
        return row
    return None
