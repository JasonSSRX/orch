import hashlib
import re
from contextlib import contextmanager, nullcontext
from pathlib import Path

from . import db, tasks
from .config import load_agent
from .errors import OrchError
from .group_lock import acquire_group_lock, group_lock_busy
from .process import terminate_worker
from .projects import get_project
from .prompt_ops import prepare_turn_files, read_prompt_file
from .registration import make_registration_snapshot, snapshots_match
from .state_machine import transition
from .task_support import CAPABILITY_FOR, latest_turn
from .tasks import (
    CLOSED_GROUP_STATUSES, _assert_not_readonly_violation,
    _exc_summary, get_task,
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


def _expected_prompt_hash(conn, task_id):
    turn = latest_turn(conn, task_id)
    if not turn:
        raise OrchError("prompt_hash_missing", "task has no previous turn")

    value = turn["prompt_path"]
    if value is None or value == "":
        value = Path(turn["run_dir"]) / "prompt.md"
    elif not isinstance(value, str):
        raise OrchError("prompt_hash_missing", "invalid prompt metadata path")
    path = Path(value)
    try:
        if not path.is_absolute() or not path.is_file():
            raise OrchError("prompt_hash_missing", f"missing or relative prompt metadata: {path}")
        metadata = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise OrchError("prompt_hash_missing", f"cannot read prompt metadata: {path}") from None

    matches = [
        match.group(1)
        for line in metadata.splitlines()
        if (match := re.fullmatch(r"prompt_sha256: ([0-9a-f]{64})", line))
    ]
    if len(matches) != 1:
        raise OrchError("prompt_hash_missing", f"expected one prompt hash in: {path}")
    return matches[0]


def _resolve_prompt(conn, task, args, *, report=None):
    """Keep partial diagnostics on failure, and return the text only to the caller."""
    prompt_file = getattr(args, "prompt_file", None)
    explicit = prompt_file is not None
    path = str(prompt_file) if explicit else task["prompt_path"]
    info = report if report is not None else {}
    info.update(
        source="explicit" if explicit else "stored",
        path=path if isinstance(path, str) else None,
        sha256=None, expected_sha256=None,
    )
    if explicit:
        try:
            info["path"], text = read_prompt_file(prompt_file)
        except OSError:
            raise OrchError("invalid_argument", f"cannot read prompt file: {path}") from None
    else:
        if not isinstance(path, str) or not path or not Path(path).is_absolute():
            raise OrchError("prompt_file_missing", "stored prompt path is missing or relative")
        info["expected_sha256"] = _expected_prompt_hash(conn, task["id"])
        stored = Path(path)
        try:
            if not stored.is_file():
                raise OrchError("prompt_file_missing", f"stored prompt file missing: {path}")
            text = stored.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise OrchError("prompt_invalid", f"cannot read stored prompt: {path}") from None
        if not text.strip():
            raise OrchError("prompt_invalid", f"stored prompt is empty: {path}")

    info["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if not explicit and info["sha256"] != info["expected_sha256"]:
        raise OrchError("prompt_changed", f"stored prompt has changed: {path}")
    return {**info, "text": text}


def _resolve_timeout(args, task, cfg):
    try:
        if getattr(args, "timeout", None) is not None:
            return parse_duration(args.timeout)
        return int(task["timeout_sec"] or cfg["timeouts"].get("task_sec", 1800))
    except (ValueError, TypeError, OverflowError):
        raise OrchError("invalid_argument", "invalid task timeout") from None


@contextmanager
def _collect_blocker(blockers, report=None):
    try:
        yield
    except OrchError as exc:
        blockers.append({"code": exc.code, "message": exc.message})
        if report is not None:
            report["error_code"] = exc.code


def _retry_dry_run(conn, cfg, home, args, task):
    blockers = []
    with _collect_blocker(blockers):
        _check_retryable(task)
    with _collect_blocker(blockers):
        _check_parent_open(conn, task, "retry")
    with _collect_blocker(blockers):
        parent_id = task["parent_task_id"]
        if parent_id and group_lock_busy(home, parent_id):
            raise OrchError("group_busy", f"group is busy: {parent_id}")
    with _collect_blocker(blockers):
        _check_worktree(task)
    with _collect_blocker(blockers):
        _assert_not_readonly_violation(conn, task)

    warnings = []
    agent = {
        "agent_id": task["agent_id"], "config_ok": False,
        "error_code": None, "warnings": warnings,
    }
    with _collect_blocker(blockers, agent):
        agent_cfg = load_agent(task["agent_id"], home)
        agent["config_ok"] = True
        if not agent_cfg.get("enabled", True):
            warnings.append("agent_disabled")
        capabilities = agent_cfg.get("capabilities") or []
        if "exec_json" not in capabilities:
            warnings.append("exec_json_missing")
        if CAPABILITY_FOR.get(task["permission"]) not in capabilities:
            warnings.append("unsupported_permission")
    with _collect_blocker(blockers):
        get_project(conn, task["project_id"])

    prompt = {"reused": False, "error_code": None}
    with _collect_blocker(blockers, prompt):
        _resolve_prompt(conn, task, args, report=prompt)
        prompt["reused"] = prompt["source"] == "stored"
    timeout_sec = None
    with _collect_blocker(blockers):
        timeout_sec = _resolve_timeout(args, task, cfg)

    return {
        "ok": True, "dry_run": True, "task_id": task["id"],
        "status": task["status"], "retryable": not blockers,
        "blockers": blockers, "agent": agent, "prompt": prompt,
        "timeout_sec": timeout_sec,
    }


def retry_task(conn, cfg, home, args):
    task = get_task(conn, args.task_id)
    if task["kind"] != "task":
        raise OrchError("invalid_argument", "only normal tasks can be retried")
    if getattr(args, "dry_run", False):
        return _retry_dry_run(conn, cfg, home, args, task)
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
    explicit_timeout = getattr(args, "timeout", None) is not None
    task_id = task["id"]
    turn_id = None
    run_dir = None
    worker_pid = None
    worker_token = None
    turn_no = None
    stage = "register"
    prompt_info = None
    decision = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        task = get_task(conn, task_id)
        _check_parent_open(conn, task, "retry")
        _check_retryable(task)
        _check_worktree(task)
        _assert_not_readonly_violation(conn, task)
        prompt_info = _resolve_prompt(conn, task, args)
        timeout_sec = _resolve_timeout(args, task, cfg)
        max_turn = db.fetchone(
            conn, "SELECT MAX(turn_no) AS m FROM task_turns WHERE task_id = ?", (task_id,),
        )["m"] or 0
        turn_no = int(max_turn) + 1
        conn.execute("ROLLBACK")

        stage = "advisor"
        turn_id = new_id("turn")
        prompt_text = prompt_info["text"]
        prompt_sha = prompt_info["sha256"]
        original_prompt_path = prompt_info["path"]
        draft = dict(task)
        draft["timeout_sec"] = timeout_sec
        turn = {
            "id": turn_id, "turn_no": turn_no,
            "run_dir": str(Path(home) / "runs" / task_id / f"turn_{turn_no}"),
        }
        decision = _advisor_evaluate(
            conn, cfg, home, draft, turn, project, prompt_text, explicit_timeout,
        )

        for attempt in range(2):
            stage = "register"
            conn.execute("BEGIN IMMEDIATE")
            current_task = get_task(conn, task_id)
            _check_parent_open(conn, current_task, "retry")
            _check_retryable(current_task)
            _check_worktree(current_task)
            _assert_not_readonly_violation(conn, current_task)
            current_project = get_project(conn, current_task["project_id"])
            current_prompt = _resolve_prompt(conn, current_task, args)
            current_timeout = _resolve_timeout(args, current_task, cfg)
            current_max = db.fetchone(
                conn, "SELECT MAX(turn_no) AS m FROM task_turns WHERE task_id = ?",
                (task_id,),
            )["m"] or 0
            current_no = int(current_max) + 1
            current_draft = dict(current_task)
            current_draft["timeout_sec"] = current_timeout
            current_turn = {
                "id": turn_id, "turn_no": current_no,
                "run_dir": str(Path(home) / "runs" / task_id / f"turn_{current_no}"),
            }
            current_snapshot = make_registration_snapshot(
                current_draft, current_turn, current_project,
                current_prompt["text"], decision["snapshot"]["decision_type"],
            )
            drifted = not snapshots_match(decision.get("snapshot"), current_snapshot)
            if prompt_info["source"] == "explicit" and current_prompt["sha256"] != prompt_sha:
                drifted = True
            if drifted:
                conn.execute("ROLLBACK")
                if attempt:
                    task = get_task(conn, task_id)
                    _check_parent_open(conn, task, "retry")
                    _check_retryable(task)
                    _check_worktree(task)
                    _assert_not_readonly_violation(conn, task)
                    raise RuntimeError("registration snapshot changed twice")
                turn_no = current_no
                timeout_sec = current_timeout
                prompt_info = current_prompt
                prompt_text = current_prompt["text"]
                prompt_sha = current_prompt["sha256"]
                original_prompt_path = current_prompt["path"]
                draft = current_draft
                turn = current_turn
                project = current_project
                stage = "advisor"
                decision = _advisor_evaluate(
                    conn, cfg, home, draft, turn, current_project,
                    prompt_text, explicit_timeout,
                )
                continue

            prompt_info = current_prompt
            original_prompt_path = current_prompt["path"]
            prompt_text = current_prompt["text"]
            prompt_sha = current_prompt["sha256"]
            turn_no = current_no
            timeout_sec = current_timeout
            task = current_task
            stage = "prepare"
            run_dir = Path(home) / "runs" / task_id / f"turn_{turn_no}"
            run_dir, turn_prompt_path = prepare_turn_files(home, task_id, turn_no, prompt_text)
            stage = "register"
            now = now_iso()
            cur = transition(
                conn, "task", task_id, "queued", from_statuses=(current_task["status"],),
                fields={
                    "error_code": None, "exit_code": None, "duration_ms": None,
                    "worker_pid": None, "worker_token": None, "agent_pid": None,
                    "agent_token": None, "verify_status": None, "conflict_files": "[]",
                    "agent_session_id": None, "active_turn_id": turn_id,
                    "prompt_path": original_prompt_path, "turn_count": turn_no,
                    "timeout_sec": timeout_sec,
                    "retry_count": int(current_task["retry_count"] or 0) + 1,
                    "updated_at": now,
                },
            )
            if cur != 1:
                raise RuntimeError("task row disappeared during retry")
            conn.execute(
                "INSERT INTO task_turns (id, task_id, turn_no, prompt_path, run_dir, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'queued', ?)",
                (turn_id, task_id, turn_no, str(turn_prompt_path), str(run_dir), now),
            )
            tasks._persist_decision(conn, home, decision)
            if decision.get("applied_timeout"):
                conn.execute(
                    "UPDATE tasks SET timeout_sec = ?, updated_at = ? WHERE id = ?",
                    (int(decision["applied_timeout"]), now_iso(), task_id),
                )
            stage = "spawn"
            worker_pid = spawn_worker(home, task_id, turn_id, prompt_text)
            worker_token = process_start_token(worker_pid)
            stage = "commit"
            cur = conn.execute(
                "UPDATE tasks SET worker_pid = ?, worker_token = ?, updated_at = ?"
                " WHERE id = ? AND active_turn_id = ?",
                (worker_pid, worker_token, now_iso(), task_id, turn_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError("task row disappeared during retry registration")
            conn.execute("COMMIT")
            break
        else:
            raise RuntimeError("registration snapshot changed twice")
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
        "prompt_source": "explicit" if prompt_info["source"] == "explicit" else "reused",
        "prompt_sha256": prompt_info["sha256"],
        "ok": True,
    }
