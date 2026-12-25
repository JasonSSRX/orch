import re
import shutil
from pathlib import Path

from .security import redact
from .util import GIT_IDENTITY, rmtree_readonly, run_git, write_text

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_DIFF_HEADERS = ("diff --git ", "diff --cc ", "diff --combined ")
_PATCH_PREFIXES = (
    "--- ", "+++ ", "@@", "Binary files ", "index ", "new file mode ",
    "deleted file mode ", "old mode ", "new mode ", "similarity index ",
    "rename from ", "rename to ", "copy from ", "copy to ",
)


def _git_flag(cfg, key):
    if not isinstance(cfg, dict):
        return True
    section = cfg.get("git")
    if not isinstance(section, dict):
        return True
    value = section.get(key, True)
    return bool(value)


def _strip_ansi(text):
    return _ANSI_ESCAPE_RE.sub("", text) if "\x1b" in text else text


def split_stat_patch(output):
    """Split `git diff --stat --patch` output into (stat_text, patch_text)."""
    if not output:
        return "", ""
    text = str(output)
    plain = _strip_ansi(text)
    colored = plain != text
    offset = 0
    plain_offset = 0
    for raw_line, plain_line in zip(
        text.splitlines(keepends=True), plain.splitlines(keepends=True),
    ):
        if plain_line.startswith(_DIFF_HEADERS):
            if colored and not raw_line.startswith(_DIFF_HEADERS):
                return plain[:plain_offset].strip(), plain[plain_offset:]
            return text[:offset].strip(), text[offset:]
        offset += len(raw_line)
        plain_offset += len(plain_line)
    stripped_raw = text.lstrip("\r\n")
    stripped_plain = plain.lstrip("\r\n")
    if stripped_plain.startswith(_PATCH_PREFIXES):
        if colored and not stripped_raw.startswith(_PATCH_PREFIXES):
            return "", plain
        return "", text
    if colored:
        return plain.strip(), ""
    return text.strip(), ""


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

    if task.get("permission") == "read-only":
        commit_ok = True
    else:
        add = call(["add", "-A"])
        if add.returncode != 0:
            errors.append(f"git add failed: {(add.stderr or '').strip()[:300]}")
        else:
            cached = call(["diff", "--cached", "--quiet"])
            if cached.returncode == 0:
                commit_ok = True
            elif cached.returncode == 1:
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
            else:
                detail = (cached.stderr or cached.stdout or "").strip()[:300]
                errors.append(f"git diff --cached --quiet failed: {detail}")

    base_commit = task.get("base_commit")
    if base_commit:
        revision = f"{base_commit}..HEAD" if commit_ok else base_commit
        diff = call(["diff", "--no-color", "--stat", "--patch", revision])
        if diff.returncode == 0:
            stat_text, patch_text = split_stat_patch(diff.stdout or "")
            result["diff_stat"] = stat_text
            result["diff_text"] = redact(patch_text)
        else:
            errors.append(f"git diff failed: {(diff.stderr or '').strip()[:300]}")
        names = call(["diff", "--name-only", revision])
        if names.returncode == 0:
            result["changed_files"] = [
                line.strip() for line in (names.stdout or "").splitlines() if line.strip()
            ]
        else:
            errors.append(f"git diff --name-only failed: {(names.stderr or '').strip()[:300]}")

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
                rmtree_readonly(wt)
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
