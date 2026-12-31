import json
import shutil
from pathlib import Path

from . import adapters, db, util
from .errors import OrchError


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
    adapter = adapters.create_adapter(agent_cfg, home=home)
    if not adapter.supports_permission(permission):
        raise OrchError(
            "unsupported_permission",
            f"agent {agent_cfg.get('id')} does not support permission {permission}",
        )


def _ensure_agent_command(agent_cfg, home):
    if not adapters.source_needs_command_preflight(adapters.adapter_source(agent_cfg, home)):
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
    proc = util.run_git(
        ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        cwd=project["path"], timeout=30,
    )
    if proc.returncode != 0:
        raise OrchError("base_ref_not_found", f"base ref not found: {base_ref}")
    return proc.stdout.strip()
