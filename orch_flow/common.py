"""Small standard-library helpers shared by the CLI commands."""

from __future__ import annotations

import json
import os
import signal
from datetime import datetime
from pathlib import Path
import uuid
import subprocess
from typing import Any, Iterable


def default_orch_cmd() -> str:
    return os.environ.get("ORCH_CMD") or str(Path(__file__).resolve().parents[1] / "bin" / "orch.cmd")


def _user_flow_dir(name: str) -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app_data:
        return Path(local_app_data) / "orch-flow" / name
    return Path.home() / ".orch-flow" / name


def default_report_dir() -> Path:
    return Path(os.environ["ORCH_FLOW_DIR"]) if os.environ.get("ORCH_FLOW_DIR") else _user_flow_dir("reports")


def default_accept_dir() -> Path:
    return Path(os.environ["ORCH_FLOW_ACCEPT_DIR"]) if os.environ.get("ORCH_FLOW_ACCEPT_DIR") else _user_flow_dir("accept")


class FlowError(RuntimeError):
    """An expected CLI error with the requested process exit code."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


class OrchError(FlowError):
    """An orch invocation or JSON protocol error."""


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + uuid.uuid4().hex[:8]


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def clean_git_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment without inherited Git repository overrides."""
    source = os.environ if env is None else env
    return {key: value for key, value in source.items() if not key.upper().startswith("GIT_")}


def normalize_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def normalize_files(values: Iterable[Any] | None) -> list[str]:
    return sorted({normalize_path(value) for value in (values or []) if normalize_path(value)})


def report_directory(value: str | os.PathLike[str] | None = None) -> Path:
    path = Path(value).expanduser() if value else default_report_dir().expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FlowError(f"无法读取 JSON 文件 {path}: {exc}") from exc


def unwrap(value: Any, *names: str) -> Any:
    """Return a conventional nested orch object while accepting direct fixtures."""
    if not isinstance(value, dict):
        return value
    for name in names:
        candidate = value.get(name)
        if isinstance(candidate, (dict, list)):
            return candidate
    return value


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
        except OSError:
            pass
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            process.kill()
        except OSError:
            pass


def run_orch(args: list[str], timeout: float | None = None) -> Any:
    """Call orch with list arguments and decode its JSON response as UTF-8."""
    command = default_orch_cmd()
    env = clean_git_env()
    argv = [command, *args]
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
        "text": False,
        "shell": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(argv, **kwargs)
    except FileNotFoundError as exc:
        raise OrchError(f"找不到 orch 命令: {command}") from exc
    except OSError as exc:
        raise OrchError(f"无法启动 orch 命令: {exc}") from exc
    try:
        try:
            stdout_raw, stderr_raw = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(process)
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            raise OrchError(f"orch 调用超时: {' '.join(args)}") from exc
    finally:
        for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    completed = type("Completed", (), {"stdout": stdout_raw, "stderr": stderr_raw, "returncode": process.returncode})()
    stdout = completed.stdout.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    stderr = completed.stderr.decode("utf-8", errors="replace").strip()
    try:
        payload = json.loads(stdout) if stdout else None
    except json.JSONDecodeError as exc:
        detail = stderr or stdout[:300] or "无输出"
        raise OrchError(f"orch 返回不是有效 JSON: {detail}") from exc
    if completed.returncode != 0:
        detail = ""
        if isinstance(payload, dict):
            error = payload.get("error")
            detail = error if isinstance(error, str) else compact_json(error or payload)
        detail = str(detail or stderr or f"退出码 {completed.returncode}")
        raise OrchError(f"orch 调用失败: {detail}")
    if isinstance(payload, dict) and payload.get("ok") is False:
        error = payload.get("error")
        detail = error if isinstance(error, str) else compact_json(error or payload)
        raise OrchError(f"orch 返回失败: {detail}")
    if payload is None:
        raise OrchError("orch 返回空 JSON")
    return payload


def subject_kind(status: dict[str, Any], result: dict[str, Any]) -> str:
    return str(status.get("kind") or result.get("kind") or "task")


def _status_object(payload: Any) -> dict[str, Any]:
    value = payload
    if isinstance(value, dict):
        for key in ("task", "data"):
            nested = value.get(key)
            if isinstance(nested, dict):
                value = nested
                break
    return value if isinstance(value, dict) else {}


def _call_orch(runner: Any, args: list[str], timeout: float | None = None) -> Any:
    if timeout is None:
        return runner(args)
    try:
        return runner(args, timeout=timeout)
    except TypeError as exc:
        if "unexpected keyword argument 'timeout'" not in str(exc):
            raise
        return runner(args)


def _git_check(repo: str, *args: str) -> tuple[int, str, str]:
    if not repo or not Path(repo).is_dir():
        return 127, "", "repo path missing"
    try:
        completed = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, env=clean_git_env(),
        )
    except OSError as exc:
        return 127, "", str(exc)
    return completed.returncode, completed.stdout.strip(), completed.stderr.strip()


def group_evidence_error(
    task_id: str,
    status: dict[str, Any],
    result: dict[str, Any],
    *,
    project_path: str = "",
    integrate_timeout: float = 60.0,
    run_orch_fn: Any | None = None,
) -> tuple[str, str] | None:
    """Validate a verified group's integration worktree and idempotent result."""
    orch_runner = run_orch if run_orch_fn is None else run_orch_fn
    if subject_kind(status, result) != "group":
        return None
    if status.get("status") != "verified":
        return "group_not_verified", "group status 必须为 verified"
    if status.get("error_code"):
        return "group_error_code", f"group 包含 error_code: {status.get('error_code')}"
    if not project_path or not Path(project_path).is_dir():
        return "group_worktree_missing", "项目仓库根目录不存在"
    branch = str(status.get("branch") or "").strip()
    branch_name = branch.removeprefix("refs/heads/")
    if not branch_name:
        return "group_branch_missing", "group integration branch 为空"
    if branch_name.startswith("-"):
        return "group_branch_invalid", "group integration branch 非法"
    check_code, _, check_error = _git_check(project_path, "check-ref-format", "--branch", branch_name)
    if check_code != 0:
        return "group_branch_invalid", check_error or "group integration branch 非法"
    tip_code, branch_tip, tip_error = _git_check(project_path, "rev-parse", "--verify", f"refs/heads/{branch_name}^{{commit}}")
    if tip_code != 0 or not branch_tip:
        return "group_branch_tip_missing", tip_error or "group integration branch tip 不存在"
    cleaned = status.get("worktree_cleaned")
    if cleaned is not None and (not isinstance(cleaned, (int, bool)) or isinstance(cleaned, bool) and cleaned or int(cleaned) != 0):
        return "group_worktree_cleaned", "group worktree_cleaned 必须为 0、False 或 None"
    worktree_value = status.get("worktree_path")
    if not worktree_value or not Path(str(worktree_value)).is_dir():
        return "group_worktree_missing", "group integration worktree 不存在"
    worktree = str(worktree_value)
    head_code, head, head_error = _git_check(worktree, "rev-parse", "HEAD")
    if head_code != 0 or head.lower() != branch_tip.lower():
        return "group_worktree_commit_mismatch", head_error or "group worktree HEAD 与 integration branch tip 不一致"
    dirty_code, dirty, dirty_error = _git_check(worktree, "--no-optional-locks", "status", "--porcelain")
    if dirty_code != 0 or dirty:
        return "group_worktree_dirty", dirty_error or "group integration worktree 不干净"
    fingerprint = result.get("input_fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        return "group_fingerprint_missing", "group input_fingerprint 为空"
    try:
        integrated = _call_orch(
            orch_runner, ["task", "integrate", str(task_id), "--json"], timeout=integrate_timeout,
        )
    except OrchError as exc:
        message = str(exc)
        lowered = message.lower()
        if "integration_stale" in lowered:
            return "group_fingerprint_mismatch", message
        if "超时" in message or "timeout" in lowered:
            return "group_integration_timeout", message
        return "group_integration_invalid", message
    if not isinstance(integrated, dict) or integrated.get("ok") is not True:
        return "group_integration_invalid", "task integrate 返回 ok 不是 true"
    if integrated.get("status") != "verified":
        return "group_integration_invalid", "task integrate 返回 status 不是 verified"
    if integrated.get("input_fingerprint") != fingerprint:
        return "group_fingerprint_mismatch", "task integrate input_fingerprint 不一致"
    run_id = integrated.get("run_id")
    if integrated.get("idempotent") is not True or not run_id or run_id != status.get("integration_run_id"):
        return "group_integration_not_idempotent", "task integrate 未确认幂等或 run_id 不一致"
    try:
        after = _status_object(_call_orch(orch_runner, ["task", "status", str(task_id), "--json"]))
    except (FlowError, OrchError) as exc:
        return "group_status_changed", f"无法重新读取 group status: {exc}"
    keys = ("kind", "status", "error_code", "branch", "worktree_path", "worktree_cleaned", "integration_run_id", "updated_at")
    if after.get("status") != "verified" or any(after.get(key) != status.get(key) for key in keys):
        return "group_status_changed", "task integrate 前后 group status 快照发生变化"
    return None


def group_snapshot(status: dict[str, Any]) -> dict[str, Any]:
    return {key: status.get(key) for key in (
        "project_id", "kind", "status", "error_code", "branch", "worktree_path",
        "worktree_cleaned", "base_commit", "integration_run_id", "updated_at",
    )}


def tail_lines(text: str, count: int = 12, width: int = 300) -> list[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return [line[-width:] if len(line) > width else line for line in lines[-count:]]


def truncate(text: Any, limit: int) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"
