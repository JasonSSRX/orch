import json
import shutil
from contextlib import nullcontext
from pathlib import Path

from . import db, folder_ops
from .adapters import (
    adapter_source, create_adapter, source_needs_command_preflight,
)
from .config import load_agent
from .errors import OrchError
from .git_ops import remove_worktree_and_branch
from .group_lock import acquire_group_lock
from .process import process_start_token, terminate_worker
from .prompt_ops import (
    prepare_turn_files as _prepare_turn_files, read_prompt_file, spawn_worker,
    turn_run_dir as _turn_run_dir,
)
from .readonly_ops import prepare_folder_isolation, prepare_isolation
from .orphan_ops import cleanup_prepare_failure, clear_prepare_marker, write_prepare_marker
from .security import redact
from .util import (
    cleanup_run_dir, load_json, new_id, now_iso, parse_duration, rmtree_readonly, run_git,
)
from .projects import get_project

TERMINAL_STATUSES = ("done", "failed", "cancelled", "timeout")
CLOSED_GROUP_STATUSES = ("verified", "integrating", "needs_integration")
CAPABILITY_FOR = {
    "read-only": "read_only",
    "workspace-write": "workspace_write",
    "full-access": "full_access",
}


def parse_json_list(raw):
    try:
        value = json.loads(raw) if raw else []
        return value if isinstance(value, list) else []
    except ValueError:
        return []


def get_task(conn, task_id):
    row = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", (task_id,))
    if not row:
        raise OrchError("not_found", f"task not found: {task_id}")
    return row


def get_turn(conn, turn_id):
    row = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", (turn_id,))
    if not row:
        raise OrchError("not_found", f"turn not found: {turn_id}")
    return row


def latest_turn(conn, task_id):
    return db.fetchone(
        conn, "SELECT * FROM task_turns WHERE task_id = ? ORDER BY turn_no DESC LIMIT 1", (task_id,),
    )


def list_children(conn, group_id):
    return db.fetchall(
        conn,
        "SELECT * FROM tasks WHERE parent_task_id = ? AND kind = 'task' ORDER BY created_at, id",
        (group_id,),
    )


def _exc_summary(exc):
    return redact(f"{type(exc).__name__}: {exc}")[:500]


def _validate_agent_permission(agent_cfg, permission, home):
    if not agent_cfg.get("enabled", True):
        raise OrchError("agent_disabled", f"agent is disabled: {agent_cfg.get('id')}")
    caps = agent_cfg.get("capabilities") or []
    if "exec_json" not in caps:
        raise OrchError("adapter_error", f"agent {agent_cfg.get('id')} lacks exec_json capability")
    capability = CAPABILITY_FOR.get(permission)
    if capability not in caps:
        raise OrchError(
            "unsupported_permission",
            f"agent {agent_cfg.get('id')} does not support permission {permission}",
        )
    adapter = create_adapter(agent_cfg, home=home)
    if not adapter.supports_permission(permission):
        raise OrchError(
            "unsupported_permission",
            f"agent {agent_cfg.get('id')} does not support permission {permission}",
        )


def _ensure_agent_command(agent_cfg, home):
    if not source_needs_command_preflight(adapter_source(agent_cfg, home)):
        return
    command = agent_cfg.get("command")
    if command is None:
        return
    if isinstance(command, list):
        exe = str(command[0]) if command else ""
    elif isinstance(command, str):
        exe = command
    else:
        exe = ""
    if not exe.strip():
        raise OrchError(
            "command_not_found",
            f"agent {agent_cfg.get('id')} command not found: {exe!r}",
        )
    if "/" in exe or "\\" in exe:
        exists = Path(exe).is_file()
    else:
        exists = shutil.which(exe) is not None
    if not exists:
        raise OrchError(
            "command_not_found",
            f"agent {agent_cfg.get('id')} command not found: {exe}",
        )


def _resolve_base_commit(project, base_ref):
    if project["kind"] != "git":
        return None
    if not base_ref:
        raise OrchError("invalid_argument", "base ref is required for git project")
    proc = run_git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], cwd=project["path"], timeout=30)
    if proc.returncode != 0:
        raise OrchError("base_ref_not_found", f"base ref not found: {base_ref}")
    return proc.stdout.strip()


def _advisor_evaluate(conn, cfg, home, task, turn, project, prompt_text, explicit_timeout):
    from .advisor import evaluate_decision
    return evaluate_decision(conn, cfg, home, task, turn, project, prompt_text, explicit_timeout)


def submit_task(conn, cfg, home, args):
    project = get_project(conn, args.project)
    agent_cfg = load_agent(args.agent, home)
    original_prompt_path, prompt_text = read_prompt_file(args.prompt_file)
    task_type = args.task_type or "edit"
    if task_type not in ("edit", "review", "research", "test"):
        raise OrchError("invalid_argument", f"invalid task type: {task_type}")
    permission = args.permission
    if permission:
        if permission not in ("read-only", "workspace-write", "full-access"):
            raise OrchError("invalid_argument", f"invalid permission: {permission}")
    else:
        permission = "read-only" if task_type in ("review", "research") else "workspace-write"
    _validate_agent_permission(agent_cfg, permission, home)
    _ensure_agent_command(agent_cfg, home)
    if project["kind"] == "folder" and permission != "read-only":
        raise OrchError("folder_write_forbidden", "folder projects only allow read-only tasks")
    parent = None
    if getattr(args, "parent_task", None):
        parent = get_task(conn, args.parent_task)
        if parent["kind"] != "group" or parent["project_id"] != project["id"]:
            raise OrchError("invalid_argument", "parent task must be a group in the same project")
    lock = acquire_group_lock(home, parent["id"], new_id("lock")) if parent else nullcontext()
    with lock:
        if parent:
            parent = get_task(conn, parent["id"])
            if parent["status"] in CLOSED_GROUP_STATUSES:
                raise OrchError(
                    "group_closed", f"group is not open for new child tasks: {parent['status']}",
                )
        priority = args.priority or "normal"
        if priority not in ("normal", "high", "low"):
            raise OrchError("invalid_argument", f"invalid priority: {priority}")
        title = redact((args.title or "").strip())
        if not title:
            raise OrchError("invalid_argument", "title must not be empty")
        if project["kind"] == "folder":
            base_ref = None
        else:
            base_ref = (
                getattr(args, "base_ref", None)
                or (parent["base_ref"] if parent else None)
                or project["base_ref"]
            )
        base_commit = _resolve_base_commit(project, base_ref) if project["kind"] == "git" else None
        explicit_timeout = getattr(args, "timeout", None) is not None
        if explicit_timeout:
            try:
                timeout_sec = parse_duration(args.timeout)
            except ValueError as exc:
                raise OrchError("invalid_argument", str(exc))
        else:
            timeout_sec = int(cfg["timeouts"].get("task_sec", 1800))
        scope = [
            redact(s.strip())
            for s in (getattr(args, "scope", None) or "").split(",") if s.strip()
        ]
        task_id = new_id("task")
        write_prepare_marker(home, task_id)
        turn_id = new_id("turn")
        branch = None
        worktree_path = None
        worktree_created = False
        snapshot_created = False
        folder_readonly = project["kind"] == "folder" and permission == "read-only"
        try:
            if project["kind"] == "git":
                prepared = prepare_isolation(
                    project, cfg, home, task_id, title, permission, base_commit,
                )
            else:
                prepared = prepare_folder_isolation(project, cfg, home, task_id, permission)
        except Exception as exc:
            cleanup_errors = cleanup_prepare_failure(home, task_id)
            if cleanup_errors:
                detail = "; ".join(cleanup_errors)[:800]
                if isinstance(exc, OrchError):
                    raise OrchError(exc.code, f"{exc.message}; cleanup failed: {detail}") from exc
                raise RuntimeError(f"{exc}; cleanup failed: {detail}") from exc
            raise
        branch = prepared.get("branch")
        worktree_path = prepared.get("worktree_path")
        worktree_created = bool(prepared.get("worktree_created"))
        snapshot_created = bool(prepared.get("snapshot_created"))
        run_dir = None
        worker_pid = None
        worker_token = None
        stage = "prepare"
        try:
            run_dir = _turn_run_dir(home, task_id, 1)
            run_dir, turn_prompt_path = _prepare_turn_files(home, task_id, 1, prompt_text)
            stage = "register"
            conn.execute("BEGIN IMMEDIATE")
            if parent:
                parent = get_task(conn, parent["id"])
                if parent["status"] in CLOSED_GROUP_STATUSES:
                    raise OrchError(
                        "group_closed",
                        f"group is not open for new child tasks: {parent['status']}",
                    )
            now = now_iso()
            conn.execute(
                "INSERT INTO tasks (id, project_id, parent_task_id, kind, title, agent_id, task_type,"
                " change_scope, permission, prompt_path, status, base_ref, base_commit, branch,"
                " worktree_path, worktree_cleaned, turn_count, timeout_sec, priority, active_turn_id,"
                " conflict_files, created_at, updated_at)"
                " VALUES (?, ?, ?, 'task', ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, 0, 1, ?, ?, ?,"
                " '[]', ?, ?)",
                (
                    task_id, project["id"], parent["id"] if parent else None, title, agent_cfg["id"],
                    task_type, json.dumps(scope, ensure_ascii=False), permission, original_prompt_path,
                    base_ref, base_commit, branch, str(worktree_path) if worktree_path else None,
                    timeout_sec, priority, turn_id, now, now,
                ),
            )
            conn.execute(
                "INSERT INTO task_turns (id, task_id, turn_no, prompt_path, run_dir, status, created_at)"
                " VALUES (?, ?, 1, ?, ?, 'queued', ?)",
                (turn_id, task_id, str(turn_prompt_path), str(run_dir), now),
            )
            stage = "advisor"
            task = get_task(conn, task_id)
            turn = get_turn(conn, turn_id)
            decision = _advisor_evaluate(
                conn, cfg, home, task, turn, project, prompt_text, explicit_timeout,
            )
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
                "UPDATE tasks SET worker_pid = ?, worker_token = ?, updated_at = ? WHERE id = ?",
                (worker_pid, worker_token, now_iso(), task_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError("task row disappeared during registration")
            conn.execute("COMMIT")
        except Exception as exc:
            clear_prepare_marker(home, task_id)
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            terminate_worker(task_id, turn_id, worker_pid, worker_token)
            cleanup_run_dir(run_dir)
            if folder_readonly:
                if snapshot_created:
                    try:
                        folder_ops.remove_snapshot(worktree_path, home=home)
                    except Exception:
                        pass
                try:
                    rmtree_readonly(Path(home) / "runs" / task_id)
                except OSError:
                    pass
            if worktree_created and project["kind"] == "git":
                remove_worktree_and_branch(project["path"], worktree_path, branch)
            if stage == "advisor":
                raise OrchError("advisor_failed", _exc_summary(exc)) from exc
            if stage in ("spawn", "commit"):
                raise OrchError("worker_spawn_failed", _exc_summary(exc)) from exc
            if isinstance(exc, OrchError):
                raise
            raise OrchError("worker_spawn_failed", _exc_summary(exc)) from exc
        clear_prepare_marker(home, task_id)
        task = get_task(conn, task_id)
        return {
            "task_id": task_id,
            "turn_id": turn_id,
            "status": "queued",
            "permission": permission,
            "agent_id": agent_cfg["id"],
            "branch": branch,
            "worktree_path": str(worktree_path) if worktree_path else None,
            "timeout_sec": task["timeout_sec"],
            "worker_pid": worker_pid,
            "advisor_decision_id": decision.get("decision_id"),
        }


def create_group(conn, cfg, home, args):
    project = get_project(conn, args.project)
    title = (args.title or "").strip()
    if not title:
        raise OrchError("invalid_argument", "title must not be empty")
    base_ref = getattr(args, "base_ref", None) or project["base_ref"]
    group_id = new_id("task")
    now = now_iso()
    conn.execute(
        "INSERT INTO tasks (id, project_id, kind, title, task_type, change_scope, status, base_ref,"
        " conflict_files, created_at, updated_at)"
        " VALUES (?, ?, 'group', ?, 'integration', '[]', 'open', ?, '[]', ?, ?)",
        (group_id, project["id"], redact(title), base_ref, now, now),
    )
    return {
        "task_id": group_id,
        "group_id": group_id,
        "project_id": project["id"],
        "kind": "group",
        "status": "open",
        "base_ref": base_ref,
    }


def _assert_not_readonly_violation(conn, task):
    last = latest_turn(conn, task["id"])
    if not last:
        return
    meta_path = Path(last["run_dir"]) / "meta.json"
    meta = load_json(meta_path, {}) or {}
    if meta.get("readonly_violation") is True:
        raise OrchError(
            "readonly_violation", "readonly snapshot was modified; start a new task",
        )


def continue_task(conn, cfg, home, args):
    task = get_task(conn, args.task_id)
    if task["kind"] != "task":
        raise OrchError("invalid_argument", "only normal tasks can be continued")
    if task["status"] in ("queued", "running"):
        raise OrchError("already_running", "task is still running")
    parent_id = task["parent_task_id"]
    lock = (
        acquire_group_lock(home, parent_id, new_id("lock"))
        if parent_id else nullcontext()
    )
    with lock:
        return _continue_locked(conn, cfg, home, args, task)


def _continue_locked(conn, cfg, home, args, task):
    if task["parent_task_id"]:
        parent = get_task(conn, task["parent_task_id"])
        if parent["status"] in CLOSED_GROUP_STATUSES:
            raise OrchError(
                "group_closed", f"group is not open for continue: {parent['status']}",
            )
    agent_cfg = load_agent(task["agent_id"], home)
    if "resume" not in (agent_cfg.get("capabilities") or []):
        raise OrchError("unsupported_resume", f"agent {task['agent_id']} does not support resume")
    if not task["agent_session_id"]:
        raise OrchError("session_missing", "task has no agent session id to resume")
    create_adapter(agent_cfg, cfg, home=home).validate_resume(task)
    if task["worktree_path"]:
        if task["worktree_cleaned"] or not Path(task["worktree_path"]).exists():
            raise OrchError("worktree_cleaned", "worktree has been cleaned; cannot continue")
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
        if task["status"] in ("queued", "running"):
            raise OrchError("already_running", "task is still running")
        if task["parent_task_id"]:
            parent = get_task(conn, task["parent_task_id"])
            if parent["status"] in CLOSED_GROUP_STATUSES:
                raise OrchError(
                    "group_closed", f"group is not open for continue: {parent['status']}",
                )
        if task["worktree_path"]:
            if task["worktree_cleaned"] or not Path(task["worktree_path"]).exists():
                raise OrchError("worktree_cleaned", "worktree has been cleaned; cannot continue")
        _assert_not_readonly_violation(conn, task)
        max_turn = db.fetchone(
            conn, "SELECT MAX(turn_no) AS m FROM task_turns WHERE task_id = ?", (task["id"],),
        )["m"] or 0
        turn_no = int(max_turn) + 1
        stage = "prepare"
        run_dir = _turn_run_dir(home, task["id"], turn_no)
        run_dir, turn_prompt_path = _prepare_turn_files(home, task["id"], turn_no, prompt_text)
        stage = "register"
        now = now_iso()
        cur = conn.execute(
            "UPDATE tasks SET status = 'queued', error_code = NULL, exit_code = NULL, duration_ms = NULL,"
            " worker_pid = NULL, worker_token = NULL, agent_pid = NULL, agent_token = NULL,"
            " active_turn_id = ?, prompt_path = ?, turn_count = ?,"
            " timeout_sec = ?, verify_status = NULL, updated_at = ? WHERE id = ?",
            (turn_id, original_prompt_path, turn_no, timeout_sec, now, task["id"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("task row disappeared during continue")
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
            raise RuntimeError("task row disappeared during continue registration")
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
    }


