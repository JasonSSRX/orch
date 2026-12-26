import json
import os
from pathlib import Path

from .security import redact_obj
from .util import now_iso, write_text


def write_meta(run_dir, meta):
    write_text(
        Path(run_dir) / "meta.json",
        json.dumps(redact_obj(meta), ensure_ascii=False, indent=2, sort_keys=True),
    )


def early_failure_meta(task, turn, project, mode, started_at, duration_ms,
                       error_code, message, kill_protection, agent_kind=None):
    return {
        "task_id": task["id"], "turn_id": turn["id"], "turn_no": turn["turn_no"],
        "agent_id": task["agent_id"], "agent_kind": agent_kind,
        "permission": task["permission"],
        "cwd": task.get("worktree_path") or project["path"],
        "branch": task.get("branch"), "base_commit": task.get("base_commit"),
        "worker_pid": os.getpid(), "status": "failed", "error_code": error_code,
        "exit_code": None, "duration_ms": duration_ms, "started_at": started_at,
        "ended_at": now_iso(),
        "session_id": task.get("agent_session_id"), "message": message,
        "isolation_mode": mode, "readonly_violation": False,
        "kill_protection": kill_protection, "output_truncated": False,
    }


def ownership_lost_meta(task, turn, adapter, cwd, proc, started_at, duration_ms,
                        mode, kill_protection, output_truncated):
    return {
        "task_id": task["id"], "turn_id": turn["id"], "turn_no": turn["turn_no"],
        "agent_id": task["agent_id"], "agent_kind": adapter.kind,
        "permission": task["permission"], "cwd": cwd,
        "branch": task.get("branch"), "base_commit": task.get("base_commit"),
        "worker_pid": os.getpid(), "agent_pid": proc.pid if proc else None,
        "session_id": None, "exit_code": proc.returncode if proc else None,
        "duration_ms": duration_ms, "started_at": started_at,
        "ended_at": now_iso(),
        "error_code": "ownership_lost", "status": "ownership_lost",
        "changed_files": [], "diff_stat": "", "final_message_chars": 0,
        "isolation_mode": mode, "readonly_violation": False,
        "kill_protection": kill_protection, "output_truncated": output_truncated,
        "note": "ownership_lost",
    }
