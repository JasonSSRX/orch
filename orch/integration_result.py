from pathlib import Path

from .errors import OrchError
from .integration_scene import input_fingerprint
from .security import redact
from .util import load_json, now_iso

def _summary(exc):
    return redact(f"{type(exc).__name__}: {exc}")[:500]


def _child_items(children, readonly_ids):
    items = []
    for child in children:
        item = {
            "id": child["id"],
            "title": child["title"],
            "branch": child["branch"],
            "status": child["status"],
        }
        if child["id"] in readonly_ids:
            item["integration"] = "skipped_readonly"
        items.append(item)
    return items


def _result_payload(
    group_id, project_id, children, skipped, fingerprint, run_id,
    status, verify_status, verify_exit, error_code, conflict_files,
    branch, wt, base_commit, changed, diff_stat, note=None, error_detail=None,
):
    result = {
        "ok": True,
        "idempotent": False,
        "group_id": group_id,
        "project_id": project_id,
        "status": status,
        "verify_status": verify_status,
        "verify_exit_code": verify_exit,
        "error_code": error_code,
        "conflict_files": conflict_files,
        "branch": branch,
        "worktree_path": str(wt) if wt else None,
        "base_commit": base_commit,
        "changed_files": changed,
        "diff_stat": diff_stat,
        "note": note,
        "skipped_readonly": list(skipped),
        "input_fingerprint": fingerprint,
        "run_id": run_id,
        "children": _child_items(children, set(skipped)),
        "created_at": now_iso(),
    }
    if error_detail is not None:
        result["error"] = redact(str(error_detail))[:1000]
    return result


def _saved_result(home, group_id):
    return load_json(Path(home) / "runs" / group_id / "integration_result.json", {}) or {}


def _verified_idempotent(conn, home, project, group, children):
    saved = _saved_result(home, group["id"])
    current = input_fingerprint(conn, project, group, children)
    if saved.get("input_fingerprint") != current:
        raise OrchError(
            "integration_stale", "group inputs changed since verified; use --reset",
        )
    payload = dict(saved)
    payload["ok"] = True
    payload["idempotent"] = True
    return payload


