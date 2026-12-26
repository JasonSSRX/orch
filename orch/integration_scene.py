import hashlib
import json
import os
from pathlib import Path

from .errors import OrchError
from .git_ops import split_stat_patch
from .security import redact
from .util import rmtree_readonly, run_git, write_text


def write_result_files(home, group_id, result):
    runs = Path(home) / "runs" / group_id
    runs.mkdir(parents=True, exist_ok=True)
    safe = {
        key: (redact(value) if isinstance(value, str) else value)
        for key, value in result.items()
    }
    write_text(
        runs / "integration_result.json",
        redact(json.dumps(safe, ensure_ascii=False, indent=2, sort_keys=True)) + "\n",
    )
    lines = [
        f"group: {group_id}",
        f"status: {result['status']}",
        f"verify_status: {result.get('verify_status')}",
        f"error_code: {result.get('error_code')}",
        f"conflict_files: {', '.join(result.get('conflict_files') or []) or 'none'}",
        f"branch: {result.get('branch')}",
        f"worktree_path: {result.get('worktree_path')}",
        f"changed_files: {', '.join(result.get('changed_files') or []) or 'none'}",
        f"note: {result.get('note')}",
        f"skipped_readonly: {', '.join(result.get('skipped_readonly') or []) or 'none'}",
        f"input_fingerprint: {result.get('input_fingerprint')}",
        "",
        result.get("diff_stat") or "",
    ]
    write_text(runs / "result.md", redact("\n".join(lines)) + "\n")
    return runs


def diff_artifacts(wt, base_commit, runs):
    diff = run_git(
        ["diff", "--no-color", "--stat", "--patch", f"{base_commit}..HEAD"],
        cwd=wt, timeout=60,
    )
    if diff.returncode != 0:
        raise OrchError(
            "integration_failed",
            redact((diff.stderr or diff.stdout or "git diff failed").strip()[:500]),
        )
    names = run_git(["diff", "--name-only", f"{base_commit}..HEAD"], cwd=wt, timeout=60)
    if names.returncode != 0:
        raise OrchError(
            "integration_failed",
            redact((names.stderr or names.stdout or "git diff --name-only failed").strip()[:500]),
        )
    stat_text, patch_text = split_stat_patch(diff.stdout or "")
    changed = [line.strip() for line in names.stdout.splitlines() if line.strip()]
    write_text(runs / "diff.patch", redact(patch_text))
    return changed, stat_text


def _resolve_commit(project_path, ref):
    try:
        proc = run_git(
            ["rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=project_path, timeout=30,
        )
        return proc.stdout.strip() if proc.returncode == 0 else None
    except Exception:
        return None


def _branch_commit(project_path, branch):
    try:
        proc = run_git(
            ["rev-parse", "--verify", f"refs/heads/{branch}"],
            cwd=project_path, timeout=30,
        )
        return proc.stdout.strip() if proc.returncode == 0 else None
    except Exception:
        return None


def input_fingerprint(conn, project, group, children):
    del conn
    is_git = project.get("kind") == "git"
    base_ref = group.get("base_ref") or project.get("base_ref")
    base_commit = None
    if is_git and base_ref:
        base_commit = _resolve_commit(project.get("path"), base_ref)
    items = []
    for child in sorted(children, key=lambda item: str(item.get("id") or "")):
        branch = child.get("branch")
        branch_commit = None
        if is_git and branch:
            branch_commit = _branch_commit(project.get("path"), branch)
        items.append({
            "id": child.get("id"),
            "status": child.get("status"),
            "permission": child.get("permission"),
            "branch": branch,
            "base_commit": child.get("base_commit"),
            "updated_at": child.get("updated_at"),
            "branch_commit": branch_commit,
        })
    payload = {
        "group_id": group.get("id"),
        "project_id": project.get("id"),
        "project_path": project.get("path"),
        "base_ref": base_ref,
        "base_commit": base_commit,
        "verify_cmd": project.get("verify_cmd"),
        "children": items,
    }
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def cleanup_integration_scene(project_path, worktree_paths, branch, git_runner=None):
    runner = git_runner or run_git
    warnings = []
    paths = []
    seen = set()
    for raw in worktree_paths or []:
        if not raw:
            continue
        key = os.path.normcase(str(Path(raw).resolve()))
        if key not in seen:
            seen.add(key)
            paths.append(Path(raw))
    for wt in paths:
        if not wt.exists():
            continue
        remove = runner(
            ["worktree", "remove", "--force", str(wt)],
            cwd=project_path, timeout=120,
        )
        if remove.returncode != 0:
            warnings.append((remove.stderr or remove.stdout or "").strip()[:300])
        if wt.exists():
            try:
                rmtree_readonly(wt)
            except OSError as exc:
                warnings.append(f"rmtree failed: {exc}")
    if paths:
        prune = runner(["worktree", "prune"], cwd=project_path, timeout=60)
        if prune.returncode != 0:
            raise OrchError(
                "integration_failed",
                (prune.stderr or prune.stdout or "worktree prune failed").strip()[:500],
            )
    remaining = [str(wt) for wt in paths if wt.exists()]
    listed = runner(["worktree", "list", "--porcelain"], cwd=project_path, timeout=60)
    if listed.returncode != 0:
        raise OrchError(
            "integration_failed",
            (listed.stderr or listed.stdout or "git worktree list failed").strip()[:500],
        )
    registered = set()
    for line in (listed.stdout or "").splitlines():
        if line.startswith("worktree "):
            registered.add(os.path.normcase(str(Path(line[9:]).resolve())))
    for wt in paths:
        if os.path.normcase(str(wt.resolve())) in registered:
            remaining.append(str(wt))
    if remaining:
        raise OrchError(
            "integration_failed",
            f"failed to remove integration worktree: {', '.join(remaining)}",
        )
    if branch:
        check = runner(
            ["rev-parse", "--verify", f"refs/heads/{branch}"],
            cwd=project_path, timeout=30,
        )
        if check.returncode == 0:
            delete = runner(["branch", "-D", branch], cwd=project_path, timeout=60)
            if delete.returncode != 0:
                raise OrchError(
                    "integration_failed",
                    (delete.stderr or delete.stdout or f"failed to delete {branch}").strip()[:500],
                )
    return warnings
