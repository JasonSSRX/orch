import json
from contextlib import contextmanager
from pathlib import Path

from .errors import OrchError
from .group_lock import acquire_group_lock
from .integration_scene import (
    cleanup_integration_scene, diff_artifacts, input_fingerprint, write_result_files,
)
from .projects import get_project
from .security import minimal_env, redact
from .tasks import get_task, list_children
from .util import (
    GIT_IDENTITY, load_json, new_id, now_iso, run_git, run_process, write_text,
)

FENCED_FIELDS = frozenset({
    "status", "error_code", "verify_status", "conflict_files", "branch",
    "worktree_path", "base_commit", "worktree_cleaned", "integration_run_id",
    "updated_at",
})


def _summary(exc):
    return redact(f"{type(exc).__name__}: {exc}")[:500]


@contextmanager
def _immediate(conn):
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


def update_group_fenced(conn, group_id, run_id, fields):
    unknown = [key for key in fields if key not in FENCED_FIELDS]
    if unknown:
        raise ValueError(f"unsupported fenced fields: {', '.join(sorted(unknown))}")
    values = dict(fields)
    values.setdefault("updated_at", now_iso())
    assignments = ", ".join(f"{key} = ?" for key in values)
    params = list(values.values()) + [group_id, run_id]
    cur = conn.execute(
        f"UPDATE tasks SET {assignments} WHERE id = ? AND integration_run_id = ?",
        params,
    )
    if cur.rowcount != 1:
        raise OrchError("integration_fenced", f"integration ownership lost: {group_id}")
    return cur.rowcount


def _fenced_update_tx(conn, group_id, run_id, fields):
    with _immediate(conn):
        update_group_fenced(conn, group_id, run_id, fields)


def _set_integrating(conn, group_id, run_id):
    with _immediate(conn):
        cur = conn.execute(
            "UPDATE tasks SET status = 'integrating', integration_run_id = ?,"
            " error_code = NULL, verify_status = NULL, conflict_files = '[]',"
            " updated_at = ? WHERE id = ? AND kind = 'group'",
            (run_id, now_iso(), group_id),
        )
        if cur.rowcount != 1:
            raise OrchError("integration_fenced", f"group disappeared: {group_id}")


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


def _git_lines(cwd, args):
    proc = run_git(args, cwd=cwd, timeout=60)
    if proc.returncode != 0:
        raise OrchError(
            "integration_failed",
            redact((proc.stderr or proc.stdout or "git command failed").strip()[:500]),
        )
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]


def _validate_continue_worktree(wt):
    merge_head = run_git(
        ["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=wt, timeout=30,
    ).returncode == 0
    if merge_head:
        unmerged = _git_lines(wt, ["diff", "--name-only", "--diff-filter=U"])
        unstaged = _git_lines(wt, ["diff", "--name-only"])
        untracked = _git_lines(wt, ["ls-files", "--others", "--exclude-standard"])
        if unmerged or unstaged or untracked:
            raise OrchError(
                "worktree_dirty",
                "resolve conflicts, git add files, and leave no unstaged/untracked files",
            )
    else:
        status = run_git(["status", "--porcelain"], cwd=wt, timeout=60)
        if status.returncode != 0:
            raise OrchError(
                "integration_failed",
                redact((status.stderr or status.stdout or "git status failed").strip()[:500]),
            )
        if (status.stdout or "").strip():
            raise OrchError(
                "worktree_dirty",
                "commit your fix on the integration branch before --continue",
            )
    return merge_head


def _commit_merge(wt):
    return run_git(
        GIT_IDENTITY + ["commit", "--no-verify", "--no-gpg-sign", "--no-edit"],
        cwd=wt, timeout=120,
    )


def _merge_writable(wt, writable, skip_merged):
    for child in writable:
        branch = child.get("branch")
        if not branch:
            return {
                "status": "error",
                "conflict_files": [],
                "error": f"child {child['id']} has no branch",
            }
        if skip_merged:
            ancestor = run_git(
                ["merge-base", "--is-ancestor", branch, "HEAD"], cwd=wt, timeout=60,
            )
            if ancestor.returncode == 0:
                continue
        merge = run_git(
            GIT_IDENTITY + [
                "merge", "--no-ff", "-m", f"integrate: {child['id']}", branch,
            ],
            cwd=wt, timeout=120,
        )
        if merge.returncode != 0:
            files = _git_lines(wt, ["diff", "--name-only", "--diff-filter=U"])
            if files:
                return {
                    "status": "conflict",
                    "conflict_files": [redact(name) for name in files],
                    "error": None,
                }
            message = ((merge.stderr or "") + (merge.stdout or "")).strip()[:500]
            return {"status": "error", "conflict_files": [], "error": message}
    return {"status": "merged", "conflict_files": [], "error": None}


def _run_verify(wt, project, cfg, runs):
    if not project.get("verify_cmd"):
        return "skipped", None, True
    timeout = float(cfg.get("timeouts", {}).get("verify_sec", 1200))
    verify_env = minimal_env()
    if not verify_env.get("PYTHONUTF8"):
        verify_env["PYTHONUTF8"] = "1"
    if not verify_env.get("PYTHONIOENCODING"):
        verify_env["PYTHONIOENCODING"] = "utf-8"
    code, stdout, stderr, timed_out = run_process(
        project["verify_cmd"], shell=True, cwd=str(wt), env=verify_env,
        timeout=timeout, text=True,
        max_output_bytes=(cfg.get("output") or {}).get("tool_bytes"),
    )
    if timed_out:
        write_text(
            runs / "verify.log",
            redact(f"$ {project['verify_cmd']}\nTIMEOUT after {timeout}s\n"),
        )
        return "failed", -1, False
    log = (
        f"$ {project['verify_cmd']}\nexit={code}\n--- stdout ---\n"
        f"{stdout}\n--- stderr ---\n{stderr}\n"
    )
    write_text(runs / "verify.log", redact(log))
    return ("passed" if code == 0 else "failed"), code, code == 0


def integrate_group(conn, cfg, home, group_id, mode="auto"):
    if mode not in ("auto", "continue", "reset"):
        raise OrchError("invalid_argument", f"invalid integrate mode: {mode}")
    group = get_task(conn, group_id)
    if group["kind"] != "group":
        raise OrchError("invalid_argument", f"task is not a group: {group_id}")
    run_id = new_id("int")
    with acquire_group_lock(home, group_id, run_id):
        return _integrate_locked(conn, cfg, home, group_id, mode, run_id)


def _integrate_locked(conn, cfg, home, group_id, mode, run_id):
    group = get_task(conn, group_id)
    project = get_project(conn, group["project_id"])
    children = list_children(conn, group_id)
    if not children:
        raise OrchError("no_children", "group has no child tasks")
    pending = [
        {"id": child["id"], "status": child["status"]}
        for child in children if child["status"] != "done"
    ]
    if pending:
        raise OrchError(
            "children_not_done", "not all child tasks are done", data={"pending": pending},
        )
    if mode == "auto" and group["status"] == "verified":
        return _verified_idempotent(conn, home, project, group, children)
    if mode == "auto" and group["status"] == "integrating":
        raise OrchError(
            "integration_in_progress",
            "group is already integrating; use --reset if the previous run crashed",
        )
    if mode == "auto" and group["status"] == "needs_integration":
        raise OrchError(
            "integration_needs_resolution",
            "group needs integration resolution; use --continue or --reset",
        )
    if mode == "continue" and group["status"] != "needs_integration":
        raise OrchError(
            "integration_not_resumable",
            f"group status is not resumable: {group['status']}",
        )

    readonly = [c for c in children if c.get("permission") == "read-only"]
    writable = [c for c in children if c.get("permission") != "read-only"]
    readonly_ids = [c["id"] for c in readonly]
    if writable and project["kind"] != "git":
        raise OrchError("invalid_argument", "integration requires a git project")

    wt = None
    branch = f"integration/{group_id}" if project["kind"] == "git" else None
    merge_head = False
    if mode == "continue":
        stored_wt = group.get("worktree_path")
        if not stored_wt or not Path(stored_wt).is_dir():
            raise OrchError("worktree_missing", "integration worktree is missing")
        wt = Path(stored_wt)
        branch = group.get("branch") or branch
        saved = _saved_result(home, group_id)
        fingerprint = input_fingerprint(conn, project, group, children)
        if saved.get("input_fingerprint") != fingerprint:
            raise OrchError(
                "integration_stale", "group inputs changed since verified; use --reset",
            )
        merge_head = _validate_continue_worktree(wt)
    else:
        fingerprint = input_fingerprint(conn, project, group, children)
        if project["kind"] == "git":
            wt = Path(home) / "worktrees" / project["id"] / f"integration-{group_id}"
    base_commit = None
    if writable:
        base_ref = group["base_ref"] or project["base_ref"]
        base = run_git(
            ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
            cwd=project["path"], timeout=30,
        )
        if base.returncode != 0:
            raise OrchError("base_ref_not_found", f"base ref not found: {base_ref}")
        base_commit = base.stdout.strip()

    _set_integrating(conn, group_id, run_id)
    try:
        runs = Path(home) / "runs" / group_id
        runs.mkdir(parents=True, exist_ok=True)
        if mode in ("auto", "reset"):
            old_paths = [str(wt)] if wt else []
            if group.get("worktree_path"):
                old_paths.append(group["worktree_path"])
            if project["kind"] == "git":
                cleanup_integration_scene(
                    project["path"], old_paths, branch, git_runner=run_git,
                )
            if not writable:
                return _finish_readonly(
                    conn, home, group_id, project, children, readonly_ids,
                    fingerprint, run_id,
                )
            wt.parent.mkdir(parents=True, exist_ok=True)
            if wt.exists():
                raise OrchError(
                    "integration_failed", f"integration worktree still exists: {wt}",
                )
            add = run_git(
                ["worktree", "add", "-b", branch, str(wt), base_commit],
                cwd=project["path"], timeout=120,
            )
            if add.returncode != 0:
                raise OrchError(
                    "integration_failed",
                    (add.stderr or add.stdout or "failed to create integration worktree").strip()[:500],
                )
            _fenced_update_tx(conn, group_id, run_id, {
                "worktree_path": str(wt),
                "branch": branch,
                "base_commit": base_commit,
                "worktree_cleaned": 0,
            })
            merge_frame = _merge_writable(wt, writable, skip_merged=False)
        else:
            if merge_head:
                commit = _commit_merge(wt)
                if commit.returncode != 0:
                    message = ((commit.stderr or "") + (commit.stdout or "")).strip()[:500]
                    result = _result_payload(
                        group_id, project["id"], children, readonly_ids, fingerprint,
                        run_id, "needs_integration", None, None,
                        "merge_continue_failed", [], branch, wt, base_commit,
                        [], "", note=None, error_detail=message,
                    )
                    write_result_files(home, group_id, result)
                    _fenced_update_tx(conn, group_id, run_id, {
                        "status": "needs_integration",
                        "error_code": "merge_continue_failed",
                        "verify_status": None,
                        "conflict_files": "[]",
                        "worktree_path": str(wt),
                        "branch": branch,
                        "base_commit": base_commit,
                        "worktree_cleaned": 0,
                    })
                    return result
            merge_frame = _merge_writable(wt, writable, skip_merged=True)

        if merge_frame["status"] == "conflict":
            status, error_code = "needs_integration", "merge_conflict"
            conflict_files = merge_frame["conflict_files"]
            verify_status, verify_exit = None, None
        elif merge_frame["status"] == "error":
            status, error_code = "failed", "integration_failed"
            conflict_files = []
            verify_status, verify_exit = None, None
        else:
            conflict_files = []
            verify_status, verify_exit, verify_ok = _run_verify(wt, project, cfg, runs)
            if verify_ok:
                status, error_code = "verified", None
            else:
                status, error_code = "needs_integration", "verify_failed"

        changed, diff_stat = diff_artifacts(wt, base_commit, runs)
        result = _result_payload(
            group_id, project["id"], children, readonly_ids, fingerprint, run_id,
            status, verify_status, verify_exit, error_code, conflict_files,
            branch, wt, base_commit, changed, diff_stat, note=None,
            error_detail=merge_frame.get("error"),
        )
        write_result_files(home, group_id, result)
        _fenced_update_tx(conn, group_id, run_id, {
            "status": status,
            "error_code": error_code,
            "verify_status": verify_status,
            "conflict_files": json.dumps(conflict_files, ensure_ascii=False),
            "worktree_path": str(wt),
            "branch": branch,
            "base_commit": base_commit,
            "worktree_cleaned": 0,
        })
        return result
    except Exception as exc:
        _converge_failure(
            conn, home, group_id, project, children, readonly_ids, fingerprint,
            run_id, branch, wt, base_commit, exc,
        )
        if isinstance(exc, OrchError):
            raise
        raise OrchError("integration_failed", _summary(exc)) from exc
def _finish_readonly(conn, home, group_id, project, children, skipped, fingerprint, run_id):
    result = _result_payload(
        group_id, project["id"], children, skipped, fingerprint, run_id,
        "verified", "skipped", None, None, [], None, None, None, [], "",
        note="no_integrable_changes",
    )
    write_result_files(home, group_id, result)
    _fenced_update_tx(conn, group_id, run_id, {
        "status": "verified",
        "error_code": None,
        "verify_status": "skipped",
        "conflict_files": "[]",
        "branch": None,
        "worktree_path": None,
        "base_commit": None,
        "integration_run_id": None,
        "worktree_cleaned": 0,
    })
    return result


def _converge_failure(
    conn, home, group_id, project, children, skipped, fingerprint, run_id,
    branch, wt, base_commit, exc,
):
    try:
        _fenced_update_tx(conn, group_id, run_id, {
            "status": "failed",
            "error_code": "integration_failed",
        })
    except Exception:
        return
    try:
        result = _result_payload(
            group_id, project["id"], children, skipped, fingerprint, run_id,
            "failed", None, None, "integration_failed", [], branch, wt,
            base_commit, [], "", note=None, error_detail=_summary(exc),
        )
        write_result_files(home, group_id, result)
    except Exception:
        pass
