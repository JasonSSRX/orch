import json
import shutil
from pathlib import Path

from . import folder_ops
from .errors import OrchError
from .git_ops import remove_worktree_and_branch
from .security import redact
from .util import GIT_IDENTITY, load_json, run_git as _util_run_git, slugify, write_text

run_git = _util_run_git


def create_snapshot(source, target, *, exclude=None, with_hash=False):
    return folder_ops.create_snapshot(
        source, target, exclude=exclude, with_hash=with_hash,
    )


def tree_hash(path, exclude=None):
    return folder_ops.tree_hash(path, exclude=exclude)


def remove_snapshot(path, home=None):
    return folder_ops.remove_snapshot(path, home=home)


def is_readonly(task):
    return task.get("permission") == "read-only"


def isolation_mode(project, task, cfg):
    if not is_readonly(task):
        return "workspace_worktree"
    if project.get("kind") == "git":
        return "detached"
    folders = (cfg or {}).get("folders") or {}
    return str(folders.get("readonly_mode") or "copy")


def _isolation_path(home, task_id):
    return Path(home) / "runs" / task_id / "isolation.json"


def write_isolation(home, task_id, payload):
    path = _isolation_path(home, task_id)
    safe = {
        key: (redact(value) if isinstance(value, str) else value)
        for key, value in payload.items()
    }
    write_text(path, json.dumps(safe, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return path


def read_isolation(home, task_id):
    return load_json(_isolation_path(home, task_id), {}) or {}


def prepare_isolation(project, cfg, home, task_id, title, permission, base_commit):
    home = Path(home)
    result = {
        "branch": None,
        "worktree_path": None,
        "worktree_created": False,
        "snapshot_created": False,
        "isolation_mode": "workspace_worktree",
    }
    if project["kind"] == "git":
        target = home / "worktrees" / project["id"] / task_id
        if permission != "read-only":
            branch = f"task/{task_id}-{slugify(title)}"
            target.parent.mkdir(parents=True, exist_ok=True)
            add = run_git(
                ["worktree", "add", "-b", branch, str(target), base_commit],
                cwd=project["path"], timeout=120,
            )
            if add.returncode != 0:
                remove_worktree_and_branch(project["path"], target, branch)
                raise OrchError("worktree_failed", add.stderr.strip() or "git worktree add failed")
            result.update({
                "branch": branch, "worktree_path": target,
                "worktree_created": True, "isolation_mode": "workspace_worktree",
            })
            return result
        target.parent.mkdir(parents=True, exist_ok=True)
        add = run_git(
            ["worktree", "add", "--detach", str(target), base_commit],
            cwd=project["path"], timeout=120,
        )
        if add.returncode != 0:
            remove_worktree_and_branch(project["path"], target, None)
            raise OrchError("worktree_failed", add.stderr.strip() or "git worktree add failed")
        result.update({
            "worktree_path": target, "worktree_created": True,
            "isolation_mode": "detached",
        })
        return result
    return result


def prepare_folder_isolation(project, cfg, home, task_id, permission):
    result = {
        "worktree_path": None,
        "snapshot_created": False,
        "isolation_mode": "copy",
    }
    if permission != "read-only":
        return result
    folders = (cfg or {}).get("folders") or {}
    mode = str(folders.get("readonly_mode") or "copy")
    exclude = folders.get("exclude") or []
    if not isinstance(exclude, list):
        exclude = []
    if mode == "hash":
        try:
            baseline = tree_hash(project["path"], exclude=exclude)
            payload = {
                "mode": "hash",
                "guarantee": "detected_only",
                "baseline_hash": baseline,
            }
            if exclude:
                payload["exclude"] = list(exclude)
            write_isolation(home, task_id, payload)
        except Exception as exc:
            shutil.rmtree(Path(home) / "runs" / task_id, ignore_errors=True)
            if isinstance(exc, OrchError) and exc.code == "snapshot_failed":
                raise
            raise OrchError("snapshot_failed", f"{type(exc).__name__}: {exc}") from exc
        result["isolation_mode"] = "hash"
        return result
    if mode != "copy":
        raise OrchError("config_invalid", f"folders.readonly_mode invalid: {mode}")
    target = Path(home) / "worktrees" / project["id"] / task_id
    created = False
    try:
        _, baseline = create_snapshot(
            project["path"], target, exclude=exclude, with_hash=True,
        )
        created = True
        result["snapshot_created"] = True
        payload = {
            "mode": "copy",
            "guarantee": "snapshot_copy",
            "baseline_hash": baseline,
            "source": project["path"],
        }
        if exclude:
            payload["exclude"] = list(exclude)
        write_isolation(home, task_id, payload)
    except Exception as exc:
        if created:
            remove_snapshot(target, home=home)
        shutil.rmtree(Path(home) / "runs" / task_id, ignore_errors=True)
        if isinstance(exc, OrchError) and exc.code == "snapshot_failed":
            raise
        raise OrchError("snapshot_failed", f"{type(exc).__name__}: {exc}") from exc
    result.update({
        "worktree_path": target, "isolation_mode": "copy",
    })
    return result


def _diagnostic_git_diff(cwd, base_commit, errors):
    diff_text = ""
    changed = []
    stat_text = ""
    if not base_commit:
        errors.append("git base_commit missing for readonly diff")
        return diff_text, changed, stat_text
    args = [base_commit]
    diff = _safe_git(GIT_IDENTITY + ["diff"] + args, cwd, errors, "git diff", 60)
    if diff is not None and diff.returncode == 0:
        diff_text = redact(diff.stdout or "")
    elif diff is not None:
        errors.append(f"git diff failed: {(diff.stderr or '').strip()[:300]}")
    names = _safe_git(
        GIT_IDENTITY + ["diff", "--name-only"] + args, cwd, errors,
        "git diff --name-only", 60,
    )
    if names is not None and names.returncode == 0:
        changed = [line.strip() for line in (names.stdout or "").splitlines() if line.strip()]
    elif names is not None:
        errors.append(f"git diff --name-only failed: {(names.stderr or '').strip()[:300]}")
    stat = _safe_git(
        GIT_IDENTITY + ["diff", "--stat"] + args, cwd, errors,
        "git diff --stat", 60,
    )
    if stat is not None and stat.returncode == 0:
        stat_text = (stat.stdout or "").strip()
    elif stat is not None:
        errors.append(f"git diff --stat failed: {(stat.stderr or '').strip()[:300]}")
    return diff_text, changed, stat_text


def _safe_git(args, cwd, errors, label, timeout=60):
    try:
        return run_git(args, cwd=cwd, timeout=timeout)
    except Exception as exc:
        errors.append(f"{label} failed: {type(exc).__name__}: {exc}")
        return None


def finalize_readonly(project, task, home, run_dir):
    cwd = task.get("worktree_path") or project["path"]
    errors = []
    violation = False
    mode = "detached" if project["kind"] == "git" else "copy"
    base_commit = task.get("base_commit")
    if project["kind"] == "git":
        status = _safe_git(["status", "--porcelain"], cwd, errors, "git status", 60)
        if status is None:
            violation = True
        elif status.returncode != 0:
            errors.append(f"git status failed: {(status.stderr or '').strip()[:300]}")
            violation = True
        elif (status.stdout or "").strip():
            violation = True
        if base_commit:
            head = _safe_git(
                ["rev-parse", "HEAD"], cwd, errors, "git rev-parse HEAD", 60,
            )
            if head is None:
                violation = True
            elif head.returncode != 0:
                errors.append(
                    f"git rev-parse HEAD failed: {(head.stderr or '').strip()[:300]}"
                )
                violation = True
            else:
                actual = (head.stdout or "").strip()
                if actual != base_commit:
                    errors.append(
                        f"git HEAD changed: expected {base_commit}, got {actual[:80]}"
                    )
                    violation = True
        diff_text, changed, diff_stat = _diagnostic_git_diff(
            cwd, base_commit, errors,
        )
        if changed:
            violation = True
    else:
        info = read_isolation(home, task["id"])
        mode = str(info.get("mode") or "copy")
        baseline = info.get("baseline_hash")
        exclude = info.get("exclude") or []
        if not isinstance(exclude, list):
            exclude = []
        if not baseline:
            errors.append("isolation metadata missing baseline_hash")
            violation = True
        else:
            try:
                current = tree_hash(cwd, exclude=exclude)
                violation = current != baseline
            except Exception as exc:
                errors.append(f"readonly tree hash failed: {type(exc).__name__}: {exc}")
                violation = True
        diff_text, changed, diff_stat = "", [], ""
    try:
        write_text(Path(run_dir) / "diff.patch", diff_text)
    except Exception as exc:
        errors.append(f"write diff failed: {type(exc).__name__}: {exc}")
    return {
        "isolation_mode": mode,
        "changed_files": changed,
        "diff_stat": diff_stat,
        "diff_text": diff_text,
        "violation": violation,
        "error": "; ".join(errors)[:1200] if errors else None,
    }
