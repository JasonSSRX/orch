import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from .folder_ops import remove_snapshot
from .git_ops import remove_worktree_and_branch
from .process import pid_alive, process_alive_token, process_start_token
from .security import redact
from .util import now_iso, rmtree_readonly, run_git

ORPHAN_GRACE_SEC = 3600
TASK_ID_RE = re.compile(r"^task_[0-9a-f]{8}$")


def _marker_path(home, task_id):
    return Path(home) / "runs" / task_id / ".preparing.json"


def write_prepare_marker(home, task_id):
    path = _marker_path(home, task_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "token": process_start_token(os.getpid()),
            "created_at": now_iso(),
        }
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        return True
    except OSError:
        return False


def clear_prepare_marker(home, task_id):
    try:
        _marker_path(home, task_id).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def cleanup_prepare_failure(home, task_id):
    errors = []
    if not clear_prepare_marker(home, task_id):
        marker = _marker_path(home, task_id)
        if marker.exists():
            errors.append("prepare marker remains after cleanup")
    run_dir = Path(home) / "runs" / task_id
    try:
        run_dir.rmdir()
    except OSError as exc:
        if run_dir.exists():
            errors.append(f"prepare directory cleanup: {exc}")
    return errors


def _marker_alive(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return False
        pid = int(payload.get("pid"))
        token = payload.get("token")
        if token:
            return process_alive_token(pid, token)
        return pid_alive(pid)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return False


def _old(path, cutoff):
    try:
        return os.path.getmtime(path) <= cutoff
    except OSError:
        return False


def _remove_run(path, result):
    try:
        rmtree_readonly(path)
        if path.exists():
            raise OSError("run directory remains after cleanup")
        result["runs"].append(str(path))
    except Exception as exc:
        result["errors"].append(f"{path}: {exc}")


def _normalized_path(path):
    return os.path.normcase(str(Path(path).resolve()))


def _registered_worktrees(project_path):
    listed = run_git(["worktree", "list", "--porcelain"], cwd=project_path, timeout=60)
    if listed.returncode != 0:
        raise RuntimeError((listed.stderr or listed.stdout or "git worktree list failed").strip())
    return {
        _normalized_path(line[9:])
        for line in (listed.stdout or "").splitlines()
        if line.startswith("worktree ")
    }


def _remove_worktree(path, project, task_id, result, home):
    try:
        if project and project["kind"] == "git":
            branch = None
            try:
                head = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path, timeout=30)
                candidate = (head.stdout or "").strip()
                if candidate.startswith(f"task/{task_id}-"):
                    branch = candidate
            except Exception:
                pass
            remove_worktree_and_branch(project["path"], path, branch)
            if path.exists():
                rmtree_readonly(path)
            if path.exists():
                raise RuntimeError("worktree directory remains after cleanup")
            prune = run_git(["worktree", "prune"], cwd=project["path"], timeout=60)
            if prune.returncode != 0:
                raise RuntimeError((prune.stderr or prune.stdout or "git worktree prune failed").strip())
            if _normalized_path(path) in _registered_worktrees(project["path"]):
                raise RuntimeError("worktree remains registered")
            if branch:
                branch_check = run_git(["branch", "--list", branch], cwd=project["path"], timeout=60)
                if branch_check.returncode != 0:
                    raise RuntimeError((branch_check.stderr or "git branch --list failed").strip())
                if (branch_check.stdout or "").strip():
                    raise RuntimeError("task branch remains after cleanup")
        elif project and project["kind"] == "folder":
            remove_snapshot(path, home=home)
            if path.exists():
                rmtree_readonly(path)
            if path.exists():
                raise RuntimeError("snapshot directory remains after cleanup")
        elif path.exists():
            rmtree_readonly(path)
            if path.exists():
                raise RuntimeError("worktree directory remains after cleanup")
        try:
            path.parent.rmdir()
        except OSError:
            pass
        run_dir = home / "runs" / task_id
        if run_dir.exists():
            rmtree_readonly(run_dir)
            if run_dir.exists():
                raise RuntimeError("orphan run directory remains after cleanup")
        result["worktrees"].append(str(path))
    except Exception as exc:
        result["errors"].append(f"{path}: {exc}")


def reconcile_orphans(conn, home, grace_sec=ORPHAN_GRACE_SEC, now=None):
    home = Path(home)
    now_value = time.time() if now is None else (
        now.timestamp() if isinstance(now, datetime) else float(now)
    )
    cutoff = now_value - float(grace_sec)
    existing = {row["id"] for row in conn.execute("SELECT id FROM tasks")}
    result = {"runs": [], "worktrees": [], "errors": []}
    runs = home / "runs"
    if runs.is_dir():
        for path in runs.iterdir():
            if not path.is_dir() or not TASK_ID_RE.fullmatch(path.name):
                continue
            marker = path / ".preparing.json"
            if path.name in existing or not _old(path, cutoff) or (marker.exists() and _marker_alive(marker)):
                continue
            _remove_run(path, result)
    projects = {row["id"]: row for row in conn.execute("SELECT * FROM projects")}
    root = home / "worktrees"
    if root.is_dir():
        for project_dir in root.iterdir():
            if not project_dir.is_dir():
                continue
            for path in project_dir.iterdir():
                if not path.is_dir() or not TASK_ID_RE.fullmatch(path.name):
                    continue
                marker = runs / path.name / ".preparing.json"
                if path.name in existing or not _old(path, cutoff) or (marker.exists() and _marker_alive(marker)):
                    continue
                _remove_worktree(path, projects.get(project_dir.name), path.name, result, home)
    return result


def startup_reconcile_warnings(conn, home):
    """Collect redacted warnings from startup reconciliation without failing the command."""
    try:
        try:
            result = reconcile_orphans(conn, home)
        except Exception as exc:
            try:
                detail = redact(f"{type(exc).__name__}: {exc}")
            except Exception:
                detail = type(exc).__name__
            return [f"reconcile_orphans failed: {detail}"]
        if not isinstance(result, dict):
            return []
        errors = result.get("errors")
        if not errors:
            return []
        try:
            items = list(errors)
            count = len(items)
            parts = [redact(str(item)) for item in items[:3]]
            extra = f" (+{count - 3} more)" if count > 3 else ""
            return [
                f"reconcile_orphans partial: {count} cleanup error(s): "
                f"{', '.join(parts)}{extra}"
            ]
        except Exception:
            return ["reconcile_orphans partial: warning formatting failed"]
    except Exception:
        return ["reconcile_orphans partial: warning formatting failed"]
