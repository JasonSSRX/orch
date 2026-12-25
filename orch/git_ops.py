import os
import shutil
import stat
from pathlib import Path

from .security import redact
from .util import GIT_IDENTITY, run_git, write_text


def _retry_remove_readonly(func, path, exc):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc


def _git_flag(cfg, key):
    if not isinstance(cfg, dict):
        return True
    section = cfg.get("git")
    if not isinstance(section, dict):
        return True
    value = section.get(key, True)
    return bool(value)


def finalize_git(task, run_dir, cfg=None, git_runner=None):
    runner = git_runner or run_git
    result = {
        "changed_files": [],
        "diff_stat": "",
        "diff_text": "",
        "error": None,
    }
    worktree = task.get("worktree_path")
    if not worktree or not Path(worktree).exists():
        try:
            write_text(Path(run_dir) / "diff.patch", "")
        except Exception:
            pass
        return result

    errors = []
    commit_ok = False

    def call(args, timeout=60):
        return runner(GIT_IDENTITY + args, cwd=worktree, timeout=timeout)

    status = call(["status", "--porcelain"])
    if status.returncode != 0:
        errors.append(f"git status failed: {(status.stderr or '').strip()[:300]}")
    elif task.get("permission") == "read-only" or not (status.stdout or "").strip():
        commit_ok = True
    else:
        add = call(["add", "-A"])
        if add.returncode != 0:
            errors.append(f"git add failed: {(add.stderr or '').strip()[:300]}")
        else:
            flags = []
            if _git_flag(cfg, "snapshot_no_verify"):
                flags.append("--no-verify")
            if _git_flag(cfg, "snapshot_no_gpg_sign"):
                flags.append("--no-gpg-sign")
            title = redact(task.get("title") or "")
            message = f"task: {task['id']} {title}"
            commit = call(["commit"] + flags + ["-m", message])
            if commit.returncode != 0:
                errors.append(f"git commit failed: {(commit.stderr or '').strip()[:300]}")
            else:
                commit_ok = True

    base_commit = task.get("base_commit")
    if base_commit:
        revision = f"{base_commit}..HEAD" if commit_ok else base_commit
        diff = call(["diff", revision])
        if diff.returncode == 0:
            result["diff_text"] = redact(diff.stdout or "")
        else:
            errors.append(f"git diff failed: {(diff.stderr or '').strip()[:300]}")
        names = call(["diff", "--name-only", revision])
        if names.returncode == 0:
            result["changed_files"] = [
                line.strip() for line in (names.stdout or "").splitlines() if line.strip()
            ]
        else:
            errors.append(f"git diff --name-only failed: {(names.stderr or '').strip()[:300]}")
        stat = call(["diff", "--stat", revision])
        if stat.returncode == 0:
            result["diff_stat"] = (stat.stdout or "").strip()
        else:
            errors.append(f"git diff --stat failed: {(stat.stderr or '').strip()[:300]}")

    try:
        write_text(Path(run_dir) / "diff.patch", result["diff_text"])
    except Exception as exc:
        errors.append(f"write diff failed: {type(exc).__name__}: {exc}")
    if errors:
        result["error"] = "; ".join(errors)[:1200]
    return result


def remove_worktree_and_branch(project_path, worktree_path, branch):
    removed = True
    if worktree_path:
        wt = Path(worktree_path)
        try:
            run_git(["worktree", "remove", "--force", str(wt)], cwd=project_path, timeout=120)
        except Exception:
            pass
        if wt.exists():
            try:
                shutil.rmtree(wt, onexc=_retry_remove_readonly)
            except OSError:
                pass
        try:
            run_git(["worktree", "prune"], cwd=project_path, timeout=60)
        except Exception:
            pass
        try:
            wt.parent.rmdir()
        except OSError:
            pass
        removed = not wt.exists()
    if branch:
        try:
            run_git(["branch", "-D", branch], cwd=project_path, timeout=60)
        except Exception:
            pass
    return removed
