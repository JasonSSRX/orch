from datetime import datetime, timezone

from . import db
from .errors import OrchError
from .security import redact
from .task_ops import cleanup_task
from .util import parse_duration

TERMINAL_TASK_STATUSES = ("done", "failed", "cancelled", "timeout")
PRUNABLE_GROUP_STATUSES = ("verified", "failed")
ACTIVE_PARENT_GROUP_STATUSES = ("open", "needs_integration", "integrating")
_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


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


def _base_candidates(conn, project_id):
    task_marks = ", ".join("?" for _ in TERMINAL_TASK_STATUSES)
    group_marks = ", ".join("?" for _ in PRUNABLE_GROUP_STATUSES)
    params = list(TERMINAL_TASK_STATUSES) + list(PRUNABLE_GROUP_STATUSES)
    sql = (
        "SELECT id, project_id, parent_task_id, kind, status, updated_at, worktree_path"
        " FROM tasks WHERE worktree_cleaned = 0 AND ("
        f" (kind = 'task' AND status IN ({task_marks})"
        "  AND worktree_path IS NOT NULL AND TRIM(worktree_path) <> '')"
        f" OR (kind = 'group' AND status IN ({group_marks}))"
        ")"
    )
    if project_id is not None:
        sql += " AND project_id = ?"
        params.append(project_id)
    rows = db.fetchall(conn, sql, tuple(params))
    items = []
    for row in rows:
        if row["kind"] == "task" and row.get("parent_task_id"):
            parent = db.fetchone(
                conn,
                "SELECT kind, status FROM tasks WHERE id = ?",
                (row["parent_task_id"],),
            )
            if (
                parent and parent["kind"] == "group"
                and parent["status"] in ACTIVE_PARENT_GROUP_STATUSES
            ):
                continue
        items.append({
            "task_id": row["id"],
            "kind": row["kind"],
            "project_id": row["project_id"],
            "status": row["status"],
            "updated_at": row["updated_at"],
            "worktree_path": row["worktree_path"],
            "_updated": _parse_utc(row["updated_at"]),
        })
    return items


def _sort_and_protect(items, keep_latest):
    by_project = {}
    for item in items:
        by_project.setdefault(item["project_id"], []).append(item)
    protected = set()
    ordered = []
    for project_key in sorted(by_project):
        group = by_project[project_key]
        group.sort(
            key=lambda item: (
                item["_updated"] is not None,
                item["_updated"] or _MIN_UTC,
                item["task_id"],
            ),
            reverse=True,
        )
        for item in group[:keep_latest]:
            protected.add(item["task_id"])
        ordered.extend(group)
    return protected, ordered


def _failure_entry(task_id, error_code, message):
    return {
        "task_id": task_id,
        "error_code": error_code or "cleanup_failed",
        "message": redact(str(message)),
    }


def prune_tasks(conn, cfg, home, *, apply=False, project_id=None,
                older_than=None, keep_latest=None):
    retention = cfg.get("retention") or {}
    keep_days = retention.get("keep_days", 14)
    configured_keep_latest = retention.get("keep_latest", 10)
    auto_prune = retention.get("auto_prune", True)
    if older_than is not None:
        try:
            older_than_sec = parse_duration(older_than)
        except (TypeError, ValueError) as exc:
            raise OrchError("invalid_argument", str(exc)) from exc
    else:
        older_than_sec = int(keep_days) * 86400
    if keep_latest is not None:
        if (
            not isinstance(keep_latest, int)
            or isinstance(keep_latest, bool)
            or keep_latest < 0
        ):
            raise OrchError("invalid_argument", "keep_latest must be an integer >= 0")
        effective_keep_latest = keep_latest
    else:
        effective_keep_latest = configured_keep_latest

    now = datetime.now(timezone.utc)
    base = _base_candidates(conn, project_id)
    protected, ordered = _sort_and_protect(base, effective_keep_latest)
    candidates = []
    for item in ordered:
        if item["task_id"] in protected:
            continue
        updated = item["_updated"]
        if updated is None:
            continue
        age_sec = (now - updated).total_seconds()
        if age_sec < older_than_sec:
            continue
        candidates.append({
            "task_id": item["task_id"],
            "kind": item["kind"],
            "project_id": item["project_id"],
            "status": item["status"],
            "updated_at": item["updated_at"],
            "age_sec": int(age_sec),
            "worktree_path": item["worktree_path"],
        })

    cleaned = []
    failed = []
    if apply:
        for item in candidates:
            task_id = item["task_id"]
            try:
                result = cleanup_task(conn, cfg, home, task_id)
            except OrchError as exc:
                failed.append(_failure_entry(task_id, exc.code, str(exc)))
                continue
            except Exception as exc:
                failed.append(_failure_entry(task_id, "internal_error", str(exc)))
                continue
            if isinstance(result, dict) and result.get("cleaned"):
                cleaned.append(task_id)
            else:
                result = result if isinstance(result, dict) else {}
                message = result.get("message") or "cleanup returned cleaned=false"
                failed.append(
                    _failure_entry(task_id, result.get("error_code") or "not_cleaned", message)
                )

    return {
        "dry_run": not apply,
        "policy": {
            "keep_days": keep_days,
            "keep_latest": effective_keep_latest,
            "older_than_sec": older_than_sec,
            "auto_prune": auto_prune,
        },
        "candidates": candidates,
        "cleaned": cleaned,
        "failed": failed,
    }


def auto_prune_after_submit(conn, cfg, home):
    retention = cfg.get("retention") or {}
    if retention.get("auto_prune", True) is False:
        return None
    result = prune_tasks(conn, cfg, home, apply=True)
    if result.get("candidates"):
        return result
    return None
