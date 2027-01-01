import os

from . import db, process, scheduling, util
from .state_machine import transition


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
        cur = transition(
            conn, "task", task_id, "running", from_statuses=("queued",),
            fields={
                "worker_pid": os.getpid(), "worker_token": token,
                "active_turn_id": turn_id, "agent_pid": None, "agent_token": None,
                "updated_at": now,
            },
        )
        if cur != 1:
            conn.execute("ROLLBACK")
            return False
        cur = transition(
            conn, "turn", turn_id, "running", from_statuses=("queued",),
            fields={"started_at": now},
        )
        if cur != 1:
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


def fail_queued_turn(conn, task_id, turn_id, error_code):
    conn.execute("BEGIN IMMEDIATE")
    try:
        task = db.fetchone(
            conn,
            "SELECT status, active_turn_id FROM tasks WHERE id = ?",
            (task_id,),
        )
        turn = db.fetchone(
            conn,
            "SELECT status, run_dir FROM task_turns WHERE id = ?",
            (turn_id,),
        )
        if (not task or not turn or task["active_turn_id"] != turn_id
                or task["status"] != "queued" or turn["status"] != "queued"):
            conn.execute("ROLLBACK")
            return ("noop", None)
        now = util.now_iso()
        cur = transition(
            conn, "turn", turn_id, "failed", from_statuses=("queued",),
            fields={"error_code": error_code, "finished_at": now},
            extra_where="task_id = ?", extra_params=(task_id,),
        )
        if cur != 1:
            conn.execute("ROLLBACK")
            return ("noop", None)
        cur = transition(
            conn, "task", task_id, "failed", from_statuses=("queued",),
            fields={"error_code": error_code, "updated_at": now},
            extra_where="active_turn_id = ?", extra_params=(turn_id,),
        )
        if cur != 1:
            conn.execute("ROLLBACK")
            return ("noop", None)
        conn.execute("COMMIT")
        return ("applied", turn["run_dir"])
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
        turn_fields = {
            "exit_code": exit_code, "error_code": error_code, "session_id": session_id,
            "duration_ms": duration_ms, "finished_at": now,
        }
        cur = transition(
            conn, "turn", turn_id, status, from_statuses=("running",), fields=turn_fields,
        )
        if cur != 1:
            conn.execute("ROLLBACK")
            return False
        task_fields = {
            "exit_code": exit_code, "error_code": error_code,
            "duration_ms": duration_ms, "updated_at": now,
        }
        if session_id:
            task_fields["agent_session_id"] = session_id
        cur = transition(
            conn, "task", task_id, status, from_statuses=("running",), fields=task_fields,
            extra_where="active_turn_id = ?", extra_params=(turn_id,),
        )
        if cur != 1:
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
