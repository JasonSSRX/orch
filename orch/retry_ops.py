from contextlib import nullcontext
from pathlib import Path

from . import db, tasks
from .config import load_agent
from .errors import OrchError
from .group_lock import acquire_group_lock
from .process import terminate_worker
from .projects import get_project
from .prompt_ops import prepare_turn_files, read_prompt_file
from .tasks import (
    CLOSED_GROUP_STATUSES, _assert_not_readonly_violation,
    _exc_summary, get_task, get_turn,
)
from .util import cleanup_run_dir, new_id, now_iso, parse_duration


def _advisor_evaluate(*args, **kwargs):
    return tasks._advisor_evaluate(*args, **kwargs)


def spawn_worker(*args, **kwargs):
    return tasks.spawn_worker(*args, **kwargs)


def process_start_token(*args, **kwargs):
    return tasks.process_start_token(*args, **kwargs)


def _check_retryable(task):
    if task["status"] in ("queued", "running"):
        raise OrchError("already_running", "task is still running")
    if task["status"] not in ("failed", "timeout"):
        raise OrchError(
            "task_not_retryable",
            f"task status is not retryable: {task['status']}",
        )


def retry_task(conn, cfg, home, args):
    task = get_task(conn, args.task_id)
    if task["kind"] != "task":
        raise OrchError("invalid_argument", "only normal tasks can be retried")
    _check_retryable(task)
    load_agent(task["agent_id"], home)
    parent_id = task["parent_task_id"]
    lock = (
        acquire_group_lock(home, parent_id, new_id("lock"))
        if parent_id else nullcontext()
    )
    with lock:
        return _retry_locked(conn, cfg, home, args, task)


def _check_parent_open(conn, task, action):
    if not task["parent_task_id"]:
        return
    parent = get_task(conn, task["parent_task_id"])
    if parent["status"] in CLOSED_GROUP_STATUSES:
        raise OrchError(
            "group_closed", f"group is not open for {action}: {parent['status']}",
        )


def _check_worktree(task):
    if task["worktree_path"]:
        if task["worktree_cleaned"] or not Path(task["worktree_path"]).exists():
            raise OrchError("worktree_cleaned", "worktree has been cleaned; cannot retry")


def _retry_locked(conn, cfg, home, args, task):
    _check_parent_open(conn, task, "retry")
    _check_retryable(task)
    _check_worktree(task)
    _assert_not_readonly_violation(conn, task)
    project = get_project(conn, task["project_id"])
    original_prompt_path, prompt_text = read_prompt_file(args.prompt_file)
    explicit_timeout = getattr(args, "timeout", None) is not None
    if explicit_timeout:
        try:
            timeout_sec = parse_duration(args.timeout)
        except ValueError as exc:
            raise OrchError("invalid_argument", str(exc))
    else:
        timeout_sec = int(task["timeout_sec"] or cfg["timeouts"].get("task_sec", 1800))
    turn_id = new_id("turn")
    run_dir = None
    worker_pid = None
    worker_token = None
    turn_no = None
    stage = "register"
    try:
        conn.execute("BEGIN IMMEDIATE")
        task = get_task(conn, task["id"])
        _check_parent_open(conn, task, "retry")
        _check_retryable(task)
        _check_worktree(task)
        _assert_not_readonly_violation(conn, task)
        max_turn = db.fetchone(
            conn, "SELECT MAX(turn_no) AS m FROM task_turns WHERE task_id = ?", (task["id"],),
        )["m"] or 0
        turn_no = int(max_turn) + 1
        stage = "prepare"
        run_dir = Path(home) / "runs" / task["id"] / f"turn_{turn_no}"
        run_dir, turn_prompt_path = prepare_turn_files(home, task["id"], turn_no, prompt_text)
        stage = "register"
        now = now_iso()
        cur = conn.execute(
            "UPDATE tasks SET status = 'queued', error_code = NULL, exit_code = NULL,"
            " duration_ms = NULL, worker_pid = NULL, worker_token = NULL,"
            " agent_pid = NULL, agent_token = NULL, verify_status = NULL,"
            " conflict_files = '[]', agent_session_id = NULL, active_turn_id = ?,"
            " prompt_path = ?, turn_count = ?, timeout_sec = ?,"
            " retry_count = retry_count + 1, updated_at = ? WHERE id = ?",
            (turn_id, original_prompt_path, turn_no, timeout_sec, now, task["id"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("task row disappeared during retry")
        conn.execute(
            "INSERT INTO task_turns (id, task_id, turn_no, prompt_path, run_dir, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'queued', ?)",
            (turn_id, task["id"], turn_no, str(turn_prompt_path), str(run_dir), now),
        )
        stage = "advisor"
        task = get_task(conn, task["id"])
        turn = get_turn(conn, turn_id)
        decision = _advisor_evaluate(
            conn, cfg, home, task, turn, project, prompt_text, explicit_timeout,
        )
        if decision.get("applied_timeout"):
            conn.execute(
                "UPDATE tasks SET timeout_sec = ?, updated_at = ? WHERE id = ?",
                (int(decision["applied_timeout"]), now_iso(), task["id"]),
            )
        stage = "spawn"
        worker_pid = spawn_worker(home, task["id"], turn_id, prompt_text)
        worker_token = process_start_token(worker_pid)
        stage = "commit"
        cur = conn.execute(
            "UPDATE tasks SET worker_pid = ?, worker_token = ?, updated_at = ?"
            " WHERE id = ? AND active_turn_id = ?",
            (worker_pid, worker_token, now_iso(), task["id"], turn_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError("task row disappeared during retry registration")
        conn.execute("COMMIT")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        terminate_worker(task["id"], turn_id, worker_pid, worker_token)
        cleanup_run_dir(run_dir)
        if stage == "advisor":
            raise OrchError("advisor_failed", _exc_summary(exc)) from exc
        if stage in ("spawn", "commit"):
            raise OrchError("worker_spawn_failed", _exc_summary(exc)) from exc
        if isinstance(exc, OrchError):
            raise
        raise OrchError("worker_spawn_failed", _exc_summary(exc)) from exc
    task = get_task(conn, task["id"])
    return {
        "task_id": task["id"],
        "turn_id": turn_id,
        "turn_no": turn_no,
        "status": "queued",
        "timeout_sec": task["timeout_sec"],
        "worker_pid": worker_pid,
        "advisor_decision_id": decision.get("decision_id"),
        "ok": True,
    }
