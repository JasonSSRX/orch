import os
import shutil
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from . import db, folder_ops
from .errors import OrchError
from .group_lock import acquire_group_lock
from .process import (
    job_exists, process_alive_verified, terminate_job, terminate_process_tree_token,
    worker_job_name,
)
from .projects import get_project
from .security import redact
from .state_machine import transition, transition_where
from .tasks import get_task, latest_turn, list_children, parse_json_list
from .util import (
    append_text, load_json, new_id, now_iso, read_text, rmtree_readonly, run_git, truncate,
)


@contextmanager
def _tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    else:
        conn.execute("COMMIT")


def _log_orphan_unverified(conn, turn_id, pid, label="agent_orphan_unverified"):
    try:
        turn = db.fetchone(conn, "SELECT run_dir FROM task_turns WHERE id = ?", (turn_id,))
        if not turn or not turn.get("run_dir"):
            return
        append_text(
            Path(turn["run_dir"]) / "worker.log",
            f"{label} pid={pid} reason=missing_token",
        )
    except Exception:
        pass


def _worker_alive(task, turn_id=None):
    pid = task.get("worker_pid")
    if not pid:
        return False
    token = task.get("worker_token")
    if token:
        return process_alive_verified(pid, token)
    effective_turn_id = task.get("active_turn_id") or turn_id
    job_name = worker_job_name(task["id"], effective_turn_id)
    return bool(job_name and job_exists(job_name))


def reconcile_dead_workers(conn):
    cleaned = []
    to_terminate = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = db.fetchall(
            conn,
            "SELECT * FROM tasks WHERE status IN ('running', 'queued') AND worker_pid IS NOT NULL",
        )
        now = now_iso()
        for task in rows:
            if task.get("worker_pid") == os.getpid():
                continue
            turn = db.fetchone(
                conn,
                "SELECT id FROM task_turns WHERE task_id = ? AND status IN ('queued', 'running')"
                " ORDER BY turn_no DESC LIMIT 1",
                (task["id"],),
            )
            turn_id = task.get("active_turn_id") or (turn["id"] if turn else None)
            if _worker_alive(task, turn_id):
                continue
            cur = transition(
                conn, "task", task["id"], "failed", from_statuses=(task["status"],),
                fields={"error_code": "worker_lost", "updated_at": now},
            )
            if cur <= 0:
                continue
            turn_fields = {"error_code": "worker_lost", "finished_at": now}
            if task.get("active_turn_id"):
                transition(
                    conn, "turn", task["active_turn_id"], "failed",
                    from_statuses=("queued", "running"), fields=turn_fields,
                    extra_where="task_id = ?", extra_params=(task["id"],),
                )
            else:
                transition_where(
                    conn, "turn", "failed", from_statuses=("queued", "running"),
                    fields=turn_fields, where_sql="task_id = ?", params=(task["id"],),
                )
            cleaned.append(task["id"])
            to_terminate.append((task, turn_id))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    for task, turn_id in to_terminate:
        job_name = worker_job_name(task["id"], turn_id) if turn_id else None
        if job_name and terminate_job(job_name):
            continue
        if task.get("agent_pid") and task.get("agent_token"):
            terminate_process_tree_token(task["agent_pid"], task["agent_token"])
        elif task.get("agent_pid"):
            _log_orphan_unverified(conn, turn_id, task["agent_pid"])
    return cleaned


def owns_turn(conn, task_id, turn_id):
    task = db.fetchone(conn, "SELECT status, active_turn_id FROM tasks WHERE id = ?", (task_id,))
    turn = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,))
    return bool(
        task and turn and task["status"] == "running"
        and task["active_turn_id"] == turn_id and turn["status"] == "running"
    )


def _turn_summary(turn):
    if not turn:
        return None
    return {
        "id": turn["id"],
        "turn_no": turn["turn_no"],
        "status": turn["status"],
        "exit_code": turn["exit_code"],
        "error_code": turn["error_code"],
        "session_id": turn["session_id"],
        "duration_ms": turn["duration_ms"],
        "run_dir": turn["run_dir"],
        "started_at": turn["started_at"],
        "finished_at": turn["finished_at"],
    }


def _parse_utc(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _elapsed_sec(status, turn, now_dt):
    if not turn or not turn.get("started_at"):
        return None
    started = _parse_utc(turn.get("started_at"))
    if started is None:
        return None
    if status == "running":
        ended = now_dt
    else:
        ended = _parse_utc(turn.get("finished_at")) or now_dt
    return max(0, int((ended - started).total_seconds()))


def task_status(conn, cfg, home, task_id):
    reconcile_dead_workers(conn)
    task = get_task(conn, task_id)
    turn = latest_turn(conn, task_id)
    now_dt = datetime.now(timezone.utc)
    payload = dict(task)
    payload["change_scope"] = parse_json_list(task["change_scope"])
    payload["conflict_files"] = parse_json_list(task["conflict_files"])
    payload["worker_alive"] = _worker_alive(
        task, turn["id"] if turn else task.get("active_turn_id"),
    )
    payload["children"] = list_children(conn, task_id) if task["kind"] == "group" else []
    payload["latest_turn"] = _turn_summary(turn)
    payload["elapsed_sec"] = _elapsed_sec(task["status"], turn, now_dt)
    payload["heartbeat_at"] = task["updated_at"]
    heartbeat_age_sec = None
    if task["status"] == "running":
        heartbeat_at = _parse_utc(task["updated_at"])
        if heartbeat_at is not None:
            heartbeat_age_sec = max(0, int((now_dt - heartbeat_at).total_seconds()))
    payload["heartbeat_age_sec"] = heartbeat_age_sec
    return payload


def task_result(conn, cfg, home, task_id, full=False):
    reconcile_dead_workers(conn)
    task = get_task(conn, task_id)
    preview_chars = int(cfg.get("cli", {}).get("preview_chars", 6000))
    if task["kind"] == "group":
        runs = Path(home) / "runs" / task_id
        integration = load_json(runs / "integration_result.json", {}) or {}
        result_path = runs / "result.md"
        diff_path = runs / "diff.patch"
        text = read_text(result_path, "") or ""
        final_message = text if full else truncate(text, preview_chars)
        return {
            "task_id": task_id,
            "kind": "group",
            "status": task["status"],
            "verify_status": task["verify_status"],
            "conflict_files": parse_json_list(task["conflict_files"]),
            "error_code": task["error_code"],
            "exit_code": task["exit_code"],
            "final_message": redact(final_message),
            "changed_files": integration.get("changed_files", []),
            "diff_stat": integration.get("diff_stat", ""),
            "note": integration.get("note"),
            "skipped_readonly": integration.get("skipped_readonly") or [],
            "input_fingerprint": integration.get("input_fingerprint"),
            "result_path": str(result_path),
            "diff_path": str(diff_path),
            "artifacts_dir": str(runs),
            "advisor_decision_id": None,
            "duration_ms": task["duration_ms"],
        }
    turn = latest_turn(conn, task_id)
    run_dir = Path(turn["run_dir"]) if turn else Path(home) / "runs" / task_id
    meta = load_json(run_dir / "meta.json", {}) or {}
    result_path = run_dir / "result.md"
    diff_path = run_dir / "diff.patch"
    text = read_text(result_path, "") or ""
    final_message = text if full else truncate(text, preview_chars)
    decision = None
    if turn:
        decision = db.fetchone(
            conn,
            "SELECT id FROM advisor_decisions WHERE turn_id = ? ORDER BY created_ms DESC, id DESC LIMIT 1",
            (turn["id"],),
        )
    return {
        "task_id": task_id,
        "turn_id": turn["id"] if turn else None,
        "turn_no": turn["turn_no"] if turn else None,
        "kind": "task",
        "status": task["status"],
        "exit_code": turn["exit_code"] if turn else task["exit_code"],
        "error_code": task["error_code"],
        "final_message": redact(final_message),
        "final_message_chars": len(text),
        "agent_session_id": task["agent_session_id"],
        "changed_files": meta.get("changed_files", []),
        "diff_stat": meta.get("diff_stat", ""),
        "result_path": str(result_path),
        "diff_path": str(diff_path),
        "artifacts_dir": str(run_dir),
        "advisor_decision_id": decision["id"] if decision else None,
        "duration_ms": turn["duration_ms"] if turn else task["duration_ms"],
    }


def task_list(conn, project_id=None, status=None):
    reconcile_dead_workers(conn)
    sql = "SELECT * FROM tasks"
    params = []
    clauses = []
    if project_id:
        clauses.append("project_id = ?")
        params.append(project_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at, id"
    rows = db.fetchall(conn, sql, tuple(params))
    summaries = []
    for row in rows:
        summaries.append({
            "id": row["id"],
            "project_id": row["project_id"],
            "parent_task_id": row["parent_task_id"],
            "kind": row["kind"],
            "title": row["title"],
            "agent_id": row["agent_id"],
            "task_type": row["task_type"],
            "permission": row["permission"],
            "status": row["status"],
            "error_code": row["error_code"],
            "verify_status": row["verify_status"],
            "branch": row["branch"],
            "worktree_path": row["worktree_path"],
            "worktree_cleaned": row["worktree_cleaned"],
            "turn_count": row["turn_count"],
            "timeout_sec": row["timeout_sec"],
            "exit_code": row["exit_code"],
            "duration_ms": row["duration_ms"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    return {"tasks": summaries}


def cancel_task(conn, cfg, home, task_id):
    conn.execute("BEGIN IMMEDIATE")
    try:
        task = get_task(conn, task_id)
        if task["kind"] == "group":
            raise OrchError("cannot_cancel", "group tasks cannot be cancelled")
        if task["status"] not in ("queued", "running"):
            conn.execute("ROLLBACK")
            return {
                "task_id": task_id,
                "status": task["status"],
                "cancelled": False,
                "already_terminal": True,
            }
        turn = latest_turn(conn, task_id)
        now = now_iso()
        cur = transition(
            conn, "task", task_id, "cancelled", from_statuses=("queued", "running"),
            fields={"error_code": "cancelled", "updated_at": now},
        )
        if cur == 0:
            conn.execute("ROLLBACK")
            current = get_task(conn, task_id)
            return {
                "task_id": task_id,
                "status": current["status"],
                "cancelled": False,
                "already_terminal": True,
            }
        if turn and turn["status"] in ("queued", "running"):
            transition(
                conn, "turn", turn["id"], "cancelled", from_statuses=("queued", "running"),
                fields={"error_code": "cancelled", "finished_at": now},
            )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    turn_id = task.get("active_turn_id") or (turn["id"] if turn else None)
    job_name = worker_job_name(task["id"], turn_id) if turn_id else None
    warnings = []
    if not (job_name and terminate_job(job_name)):
        worker_pid = task.get("worker_pid")
        if worker_pid and task.get("worker_token"):
            terminate_process_tree_token(worker_pid, task["worker_token"])
        elif worker_pid:
            if "worker_kill_unverified" not in warnings:
                warnings.append("worker_kill_unverified")
            _log_orphan_unverified(
                conn, turn_id, worker_pid, label="worker_terminate_unverified",
            )
        agent_pid = task.get("agent_pid")
        if agent_pid and task.get("agent_token"):
            terminate_process_tree_token(agent_pid, task["agent_token"])
        elif agent_pid:
            if "agent_kill_unverified" not in warnings:
                warnings.append("agent_kill_unverified")
            _log_orphan_unverified(
                conn, turn_id, agent_pid, label="agent_terminate_unverified",
            )
    result = {"task_id": task_id, "status": "cancelled", "cancelled": True, "already_terminal": False}
    if warnings:
        result["warnings"] = warnings
    return result


def _remove_worktree(project_path, worktree_path):
    wt = Path(worktree_path)
    if wt.exists():
        try:
            run_git(["worktree", "remove", "--force", str(wt)], cwd=project_path, timeout=120)
        except Exception:
            pass
        if wt.exists():
            try:
                rmtree_readonly(wt)
            except OSError:
                pass
        try:
            run_git(["worktree", "prune"], cwd=project_path, timeout=60)
        except Exception:
            pass
    return not wt.exists()


def cleanup_task(conn, cfg, home, task_id):
    initial = get_task(conn, task_id)
    lock_group_id = (
        task_id if initial["kind"] == "group" else initial.get("parent_task_id")
    )
    lock = (
        acquire_group_lock(home, lock_group_id, new_id("lock"))
        if lock_group_id else nullcontext()
    )
    with lock:
        return _cleanup_task_locked(conn, cfg, home, task_id)


def _cleanup_task_locked(conn, cfg, home, task_id):
    with _tx(conn):
        task = get_task(conn, task_id)
        if task["kind"] == "task" and task["status"] in ("queued", "running"):
            raise OrchError("cannot_cleanup", "cannot cleanup a running task")
        if task["kind"] == "group" and task["status"] == "integrating":
            raise OrchError("cannot_cleanup", "cannot cleanup a group while integrating")
        if task["kind"] == "task" and task.get("parent_task_id"):
            parent = get_task(conn, task["parent_task_id"])
            if parent["kind"] == "group" and parent["status"] == "integrating":
                raise OrchError(
                    "cannot_cleanup",
                    "cannot cleanup a child while its group is integrating",
                )
    project = get_project(conn, task["project_id"])
    if task["kind"] == "group":
        wt = Path(home) / "worktrees" / project["id"] / f"integration-{task_id}"
        removed = True
        if wt.exists():
            removed = _remove_worktree(project["path"], wt)
        if not removed:
            raise OrchError("cleanup_failed", f"failed to remove worktree: {wt}")
        with _tx(conn):
            conn.execute(
                "UPDATE tasks SET worktree_cleaned = 1, updated_at = ? WHERE id = ?",
                (now_iso(), task_id),
            )
        return {
            "task_id": task_id, "cleaned": removed,
            "worktree_path": str(wt), "branch": task["branch"], "kind": "group",
        }
    wt_path = task["worktree_path"]
    if not wt_path:
        if project["kind"] == "folder":
            return {
                "task_id": task_id, "cleaned": False, "worktree_path": None,
                "branch": task["branch"], "message": "isolation=hash",
            }
        return {
            "task_id": task_id, "cleaned": False, "worktree_path": None,
            "branch": task["branch"], "message": "no worktree",
        }
    if project["kind"] == "folder":
        removed = folder_ops.remove_snapshot(wt_path, home=home)
    else:
        removed = _remove_worktree(project["path"], wt_path)
    if not removed:
        raise OrchError("cleanup_failed", f"failed to remove worktree: {wt_path}")
    with _tx(conn):
        conn.execute(
            "UPDATE tasks SET worktree_cleaned = 1, updated_at = ? WHERE id = ?",
            (now_iso(), task_id),
        )
    return {
        "task_id": task_id, "cleaned": removed, "worktree_path": wt_path,
        "branch": task["branch"], "artifacts_dir": str(Path(home) / "runs" / task_id),
    }
