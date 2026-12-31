import os

from . import db, process, scheduling, util


def _try_claim(conn, cfg, task_id, turn_id):
    conn.execute("BEGIN IMMEDIATE")
    try:
        turn = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,))
        task = db.fetchone(conn, "SELECT status FROM tasks WHERE id = ?", (task_id,))
        if not turn or not task or turn["status"] != "queued" or task["status"] != "queued":
            conn.execute("ROLLBACK")
            return False
        selected = scheduling.pick_claim_candidate(conn, cfg)
        if not selected or selected["task_id"] != task_id or selected["turn_id"] != turn_id:
            conn.execute("ROLLBACK")
            return False
        now = util.now_iso()
        token = process.process_start_token(os.getpid())
        cur = conn.execute(
            "UPDATE tasks SET status = 'running', worker_pid = ?, worker_token = ?,"
            " active_turn_id = ?, agent_pid = NULL, agent_token = NULL, updated_at = ?"
            " WHERE id = ? AND status = 'queued'",
            (os.getpid(), token, turn_id, now, task_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        cur = conn.execute(
            "UPDATE task_turns SET status = 'running', started_at = ?"
            " WHERE id = ? AND status = 'queued'",
            (now, turn_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def _finish_db(conn, task_id, turn_id, status, exit_code, error_code, session_id, duration_ms):
    now = util.now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "UPDATE task_turns SET status = ?, exit_code = ?, error_code = ?, session_id = ?,"
            " duration_ms = ?, finished_at = ? WHERE id = ? AND status = 'running'",
            (status, exit_code, error_code, session_id, duration_ms, now, turn_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        if session_id:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, exit_code = ?, error_code = ?, agent_session_id = ?,"
                " duration_ms = ?, updated_at = ?"
                " WHERE id = ? AND active_turn_id = ? AND status = 'running'",
                (status, exit_code, error_code, session_id, duration_ms, now, task_id, turn_id),
            )
        else:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, exit_code = ?, error_code = ?, duration_ms = ?,"
                " updated_at = ? WHERE id = ? AND active_turn_id = ? AND status = 'running'",
                (status, exit_code, error_code, duration_ms, now, task_id, turn_id),
            )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def resolve_kill_protection(os_name, worker_ok, worker_required, agent_ok):
    if os_name != "nt":
        return "token"
    return "job" if ((not worker_required or worker_ok) and agent_ok) else "degraded"
