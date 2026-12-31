"""Report evidence and continuation command helpers for task inbox."""

import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .errors import OrchError


STAMP = r"[0-9]{8}_[0-9]{6}_[0-9]{6}_[0-9a-f]{8}"
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", re.ASCII)
HEX = re.compile(r"^[0-9a-fA-F]+$", re.ASCII)


def resolve_reports_dir(raw=None):
    try:
        if raw is None:
            value = os.environ.get("ORCH_FLOW_DIR")
            if value:
                value = str(value)
            elif os.name == "nt" and os.environ.get("LOCALAPPDATA"):
                value = str(Path(os.environ["LOCALAPPDATA"]) / "orch-flow" / "reports")
            else:
                value = str(Path.home() / ".orch-flow" / "reports")
        else:
            value = raw
        if isinstance(value, os.PathLike):
            value = os.fspath(value)
    except (OSError, RuntimeError, ValueError) as exc:
        raise OrchError("inbox_read_failed", f"invalid reports directory: {exc}") from exc
    except TypeError as exc:
        raise OrchError("inbox_read_failed", f"invalid reports directory: {exc}") from exc
    if not isinstance(value, str) or "\x00" in value:
        raise OrchError("inbox_read_failed", "invalid reports directory")
    try:
        return Path(value).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise OrchError("inbox_read_failed", f"invalid reports directory: {exc}") from exc


def validate_allow_file(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise OrchError("invalid_argument", "--allow-file must name a regular file")
    try:
        path = Path(os.path.realpath(os.path.expanduser(value)))
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            raise OrchError("invalid_argument", "--allow-file must name a regular file")
        return str(path)
    except OrchError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise OrchError("invalid_argument", f"invalid --allow-file: {exc}") from exc


def validate_inbox_arg(value, option):
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise OrchError("invalid_argument", f"{option} must not be empty")


def candidate_name_matches(name, task_id):
    """Return ``(kind, stamp)`` for a strict report filename, else ``None``."""
    if not isinstance(name, str) or not isinstance(task_id, str):
        return None
    escaped = re.escape(task_id)
    report = re.fullmatch(
        rf"review_result_{escaped}_({STAMP})\.md", name, flags=re.ASCII,
    )
    if report:
        return "report", report.group(1)
    meta = re.fullmatch(
        rf"review_meta_{escaped}_({STAMP})\.json", name, flags=re.ASCII,
    )
    if meta:
        return "meta", meta.group(1)
    return None


def safe_task_id(task_id):
    return isinstance(task_id, str) and bool(SAFE_ID.fullmatch(task_id))


def _ordinary(path):
    try:
        info = path.lstat()
        return bool(info) and stat.S_ISREG(info.st_mode)
    except (FileNotFoundError, NotADirectoryError, AttributeError):
        return False


def evidence_file(path):
    try:
        info = path.lstat()
        return path if info and stat.S_ISREG(info.st_mode) else None
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError, RuntimeError, ValueError, AttributeError):
        return None


def safe_run_result(home_abs, task_id, turns):
    if not safe_task_id(task_id):
        return None
    usable = []
    for row in turns:
        if row.get("task_id") != task_id:
            continue
        try:
            number = int(row.get("turn_no"))
        except (TypeError, ValueError, OverflowError):
            continue
        usable.append((number, row))
    if not usable:
        return None
    _, latest = max(usable, key=lambda pair: pair[0])
    try:
        number = int(latest.get("turn_no"))
    except (TypeError, ValueError, OverflowError):
        return None
    path = Path(home_abs) / "runs" / task_id / f"turn_{number}" / "result.md"
    return evidence_file(path)


def group_evidence(home_abs, task_id):
    if not safe_task_id(task_id):
        return []
    base = Path(home_abs) / "runs" / task_id
    result = evidence_file(base / "result.md")
    integration = evidence_file(base / "integration_result.json")
    return [str(path) for path in (result, integration) if path is not None]


def latest_turn(turns, task_id):
    rows = []
    for row in turns:
        if row.get("task_id") != task_id:
            continue
        try:
            number = int(row.get("turn_no"))
        except (TypeError, ValueError, OverflowError):
            continue
        rows.append((number, row))
    return max(rows, key=lambda pair: pair[0])[1] if rows else None


def parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _first_last_verdict(path):
    first = last = None
    try:
        with path.open("r", encoding="utf-8") as stream:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                if first is None:
                    first = line
                last = line
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return None
    verdicts = []
    for line in (first, last):
        if line is None:
            return None
        match = re.fullmatch(r"REVIEW_VERDICT:\s*(PASS|NEEDS_CHANGES)", line)
        if not match:
            return None
        verdicts.append(match.group(1))
    return verdicts[0] if verdicts[0] == verdicts[1] else None


def _meta(path):
    try:
        with path.open("r", encoding="utf-8") as stream:
            value = json.load(stream)
    except (OSError, UnicodeError, ValueError, TypeError, RuntimeError):
        return None
    return value if isinstance(value, dict) else None


def _candidate_paths(reports_dir, task_id, entries):
    found = {}
    for entry in entries:
        match = candidate_name_matches(entry.name, task_id)
        if match:
            kind, stamp = match
            found.setdefault(stamp, {})[kind] = reports_dir / entry.name
    if not found:
        return None
    stamp = max(found)
    pair = found[stamp]
    return pair.get("report"), pair.get("meta")


def find_latest_candidate(reports_dir, task_id):
    """Return ``(pair, directory_state, error_reason)`` for one task."""
    reports_dir = Path(reports_dir)
    try:
        info = reports_dir.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None, False, "review_report_missing"
    except (PermissionError, OSError, ValueError, RuntimeError):
        return None, False, "review_evidence_invalid"
    try:
        is_directory = bool(info) and stat.S_ISDIR(info.st_mode)
    except (AttributeError, OSError, ValueError, RuntimeError):
        return None, False, "review_evidence_invalid"
    if not is_directory:
        return None, False, "review_report_missing"
    try:
        entries = list(reports_dir.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return None, False, "review_report_missing"
    except (PermissionError, OSError, ValueError, RuntimeError):
        return None, True, "review_evidence_invalid"
    try:
        pair = _candidate_paths(reports_dir, task_id, entries)
    except (OSError, RuntimeError, ValueError):
        return None, True, "review_evidence_invalid"
    return pair, True, None


def candidate_evidence(pair, reports_dir, allow_fallback=True):
    paths = []
    for path in pair or ():
        if path is not None:
            item = evidence_file(path)
            if item is not None:
                paths.append(str(item))
    if paths or not allow_fallback:
        return paths
    return [str(reports_dir)] if reports_dir is not None else []


def validate_candidate(task, pair, turns, project):
    """Validate a complete report pair and return ``(state, reason, verdict)``."""
    report, meta_path = pair or (None, None)
    if report is None or meta_path is None:
        return "missing", "review_pair_incomplete", None
    try:
        report_ok = _ordinary(report)
        meta_ok = _ordinary(meta_path)
    except (PermissionError, OSError, ValueError, RuntimeError):
        return "invalid", "review_evidence_invalid", None
    if not report_ok or not meta_ok:
        return "missing", "review_pair_incomplete", None
    verdict = _first_last_verdict(report)
    metadata = _meta(meta_path)
    if verdict is None or metadata is None:
        return "invalid", "review_evidence_invalid", None
    raw_branch = task.get("branch")
    try:
        recorded = metadata.get("report_path")
        same = (
            isinstance(recorded, str) and bool(recorded)
            and os.path.samefile(str(report), recorded)
        )
    except (OSError, ValueError, TypeError, RuntimeError):
        same = False
    target_commit = metadata.get("target_commit")
    valid_commit = (
        isinstance(target_commit, str) and len(target_commit) in (40, 64)
        and bool(HEX.fullmatch(target_commit))
    )
    if not (
        metadata.get("task_id") == task.get("id")
        and same
        and metadata.get("verdict") == verdict
        and valid_commit
        and isinstance(metadata.get("target_branch"), str)
        and metadata.get("target_branch") == task.get("branch")
    ):
        return "invalid", "review_evidence_invalid", verdict
    task_turns = [row for row in turns if row.get("task_id") == task.get("id")]
    watermark_row = latest_turn(task_turns, task.get("id"))
    if task_turns and watermark_row is None:
        watermark_value = None
    elif watermark_row is not None:
        watermark_value = watermark_row.get("finished_at")
    else:
        watermark_value = task.get("updated_at")
    reviewed = parse_time(metadata.get("reviewed_at"))
    watermark = parse_time(watermark_value)
    if reviewed is None or watermark is None:
        return "missing", "review_timestamp_invalid", verdict
    if reviewed < watermark:
        return "stale", "review_before_latest_turn", verdict
    if verdict == "NEEDS_CHANGES":
        return "needs_changes", "review_verdict_needs_changes", verdict
    if not project or project.get("kind") != "git":
        return "stale", "branch_tip_unverifiable", verdict
    project_path = project.get("path")
    if not isinstance(project_path, str) or not project_path:
        return "stale", "branch_tip_unverifiable", verdict
    try:
        if not Path(project_path).is_dir():
            return "stale", "branch_tip_unverifiable", verdict
    except (OSError, RuntimeError, ValueError):
        return "stale", "branch_tip_unverifiable", verdict
    if not isinstance(raw_branch, str):
        return "stale", "branch_tip_unverifiable", verdict
    branch = raw_branch.removeprefix("refs/heads/")
    if not branch or branch.startswith("-"):
        return "stale", "branch_tip_unverifiable", verdict
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    try:
        checked = subprocess.run(
            ["git", "--no-optional-locks", "check-ref-format", "--branch", branch],
            capture_output=True, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace",
            timeout=15, env=env,
        )
        if checked.returncode != 0:
            return "stale", "branch_tip_unverifiable", verdict
        tip = subprocess.run(
            ["git", "--no-optional-locks", "-C", project_path, "rev-parse", "--verify",
             f"refs/heads/{branch}^{{commit}}"],
            capture_output=True, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace",
            timeout=15, env=env,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "stale", "branch_tip_unverifiable", verdict
    actual = tip.stdout.strip() if tip.returncode == 0 and isinstance(tip.stdout, str) else ""
    if tip.returncode != 0 or len(actual) not in (40, 64) or not HEX.fullmatch(actual):
        return "stale", "branch_tip_unverifiable", verdict
    if actual.lower() != target_commit.lower():
        return "stale", "review_commit_mismatch", verdict
    return "ready", "review_pass_ready_for_land_preflight", verdict


def continuation(next_argv, home_abs):
    logical = list(next_argv)
    module = "orch" if logical[0] == "orch" else "orch_flow"
    app_root = Path(__file__).resolve().parent.parent
    executable = [sys.executable, "-X", "utf8", "-m", module] + logical[1:]
    env = {
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(app_root),
        "ORCH_HOME": str(home_abs), "ORCH_CMD": str(app_root / "bin" / "orch.cmd"),
    }
    return logical, executable, str(app_root), env, subprocess.list2cmdline(logical)
