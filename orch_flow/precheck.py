"""Implementation of the task acceptance precheck."""

from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any

from .common import (FlowError, annotate_gate_evidence, clean_git_env, group_evidence_error, normalize_files, normalize_path,
                     validate_gate_evidence,
                     report_directory, run_orch, subject_kind, tail_lines, timestamp, truncate, unwrap, write_json)


def _object(payload: Any, *names: str) -> dict[str, Any]:
    value = payload
    for _ in range(3):
        nested = unwrap(value, *names)
        if nested is value:
            break
        value = nested
    return value if isinstance(value, dict) else {}


def _projects(payload: Any) -> list[dict[str, Any]]:
    value: Any = payload
    for _ in range(3):
        nested = unwrap(value, "projects", "items", "data")
        if nested is value:
            break
        value = nested
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return [value] if isinstance(value, dict) else []


def _read_allow_file(path: str) -> list[str]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise FlowError(f"无法读取 allow 文件 {path}: {exc}") from exc
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def _allowed(path: str, patterns: list[str]) -> bool:
    candidate = normalize_path(path)
    for pattern in patterns:
        item = normalize_path(pattern)
        if item.endswith("/") and candidate.startswith(item):
            return True
        if not item.endswith("/") and fnmatch.fnmatchcase(candidate, item):
            return True
    return False


def _find_meta(report_dir: Path, task_id: str, status: dict[str, Any], result: dict[str, Any]) -> Path | None:
    candidates: list[Path] = []
    for source in (status, result):
        for key in ("artifacts_dir", "artifact_dir", "report_dir"):
            if value := source.get(key):
                candidates.append(Path(str(value)) / "meta.json")
        for key in ("result_path", "diff_path", "worktree_path"):
            if value := source.get(key):
                path = Path(str(value))
                parent = path.parent if path.suffix else path
                candidates.extend((parent / "meta.json", parent / "artifacts" / "meta.json"))
    candidates.extend((report_dir / task_id / "meta.json", report_dir / f"{task_id}_artifacts" / "meta.json", report_dir / "meta.json"))
    return next((path for path in candidates if path.is_file()), None)


def _git_root(status: dict[str, Any], result: dict[str, Any], project: dict[str, Any]) -> Path | None:
    for source in (project, status, result):
        for key in ("repo_path", "repository_path", "path", "root", "worktree_path"):
            value = source.get(key)
            if value and Path(str(value)).is_dir():
                return Path(str(value))
    return None


def _git_command(repo: Path | None, *args: str) -> tuple[int, str, str]:
    if repo is None or not repo.is_dir():
        return 127, "", "repo path missing"
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, env=clean_git_env(),
        )
    except OSError as exc:
        return 127, "", str(exc)
    return completed.returncode, completed.stdout.strip(), completed.stderr.strip()


def _git_diff(root: Path | None, base: str, branch: str) -> tuple[list[str], str | None]:
    code, stdout, stderr = _git_command(root, "-c", "core.quotepath=false", "diff", "--name-only", f"{base}..{branch}")
    if code != 0:
        return [], stderr[:500] or "git diff 失败"
    return normalize_files(stdout.splitlines()), None


def _kill_process(process: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
        except OSError:
            pass
        try:
            process.kill()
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


def run_gate(worktree: Path, command: str, timeout: int, log_path: Path) -> dict[str, Any]:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not shell:
        message = "找不到 pwsh 或 powershell"
        log_path.write_text(message + "\n", encoding="utf-8")
        return {"status": "failed", "gate_exit": None, "gate_sec": 0, "gate_log": str(log_path), "tail": [message]}
    start = time.monotonic()
    kwargs: dict[str, Any] = {"cwd": str(worktree), "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(
            [shell, "-NoProfile", "-Command", command], env=clean_git_env(), **kwargs
        )
    except OSError as exc:
        message = f"无法启动 gate: {exc}"
        log_path.write_text(message + "\n", encoding="utf-8")
        return {"status": "failed", "gate_exit": None, "gate_sec": round(time.monotonic() - start, 3), "gate_log": str(log_path), "tail": [message]}
    timed_out = False
    try:
        output, _ = process.communicate(timeout=max(1, timeout))
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        _kill_process(process)
        try:
            output, _ = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                output, _ = process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                output = b""
        if not output:
            output = exc.output or b""
    text = (output or b"").decode("utf-8", errors="replace")
    log_path.write_text(text, encoding="utf-8")
    return {"status": "timeout" if timed_out else ("passed" if process.returncode == 0 else "failed"), "gate_exit": None if timed_out else process.returncode, "gate_sec": round(time.monotonic() - start, 3), "gate_log": str(log_path), "tail": tail_lines(text)}


def _isolated_failure(log_path: Path, message: str, *, commit: str | None = None) -> dict[str, Any]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(message + "\n", encoding="utf-8")
    return {"status": "failed", "gate_exit": None, "gate_sec": 0, "gate_log": str(log_path), "tail": [message], "isolated": True, "target_commit": commit, "setup_status": "skipped", "setup_log": None, "cleanup_error": None}


def _norm_resolved(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _worktree_list(repo: Path) -> tuple[bool, list[str], str]:
    code, stdout, stderr = _git_command(repo, "worktree", "list", "--porcelain")
    paths = [line[9:].strip() for line in stdout.splitlines() if line.startswith("worktree ") and line[9:].strip()]
    if code != 0 or not paths:
        return False, paths, stderr or "git worktree list 失败"
    return True, paths, ""


def _cleanup_isolated(repo: Path, base: Path, wt: Path) -> str | None:
    remove_errors: list[str] = []
    for _ in range(2):
        code, _, stderr = _git_command(repo, "worktree", "remove", "--force", str(wt))
        if code == 0 or not wt.exists():
            break
        remove_errors.append(stderr or "git worktree remove 失败")
    shutil.rmtree(wt, ignore_errors=True)
    prune_code, _, prune_error = _git_command(repo, "worktree", "prune")
    list_ok, paths, list_error = _worktree_list(repo)
    residual: list[str] = []
    try:
        target = _norm_resolved(wt)
        if not list_ok:
            residual.append(list_error or "无法复核 git worktree list")
        elif any(_norm_resolved(Path(path)) == target for path in paths):
            residual.append("隔离 worktree 仍在 git worktree list 中")
        if wt.exists():
            residual.append("隔离 worktree 路径仍存在")
    except (OSError, RuntimeError) as exc:
        residual.append(f"无法规范化隔离路径: {exc}")
    shutil.rmtree(base, ignore_errors=True)
    if base.exists():
        residual.append("隔离临时目录仍存在")
    if prune_code != 0:
        residual.append(prune_error or "git worktree prune 失败")
    if not residual:
        return None
    return "; ".join(residual + remove_errors)


def run_isolated_gate(
    repo: str | Path, commit: str, command: str, timeout: int, log_path: Path,
    setup_cmd: str = "", setup_log_path: Path | None = None,
    task_worktree: str | Path | None = None,
) -> dict[str, Any]:
    """Run setup and verify in a detached temporary worktree outside source paths."""
    repo_path = Path(str(repo))
    log_path = Path(log_path)
    setup_log = setup_log_path or log_path.with_name(log_path.stem + "_setup" + log_path.suffix)
    result: dict[str, Any] = _isolated_failure(log_path, "隔离 gate 未执行", commit=commit)
    result["setup_log"] = str(setup_log)
    base: Path | None = None
    wt: Path | None = None
    def fail(message: str) -> dict[str, Any]:
        result.update(_isolated_failure(log_path, message, commit=commit))
        result["setup_log"] = str(setup_log)
        return result
    try:
        if not repo_path.is_dir():
            return fail("项目仓库根目录不存在")
        code, top, _ = _git_command(repo_path, "rev-parse", "--show-toplevel")
        root = Path(top) if code == 0 and top else None
        if (root is None or _norm_resolved(root) != _norm_resolved(repo_path)) and not (repo_path / ".git").exists():
            return fail("repo 不是仓库根目录")
        code, _, error = _git_command(repo_path, "rev-parse", "--verify", f"{commit}^{{commit}}")
        if code != 0:
            return fail(error or "目标提交不存在")
        base = Path(tempfile.mkdtemp(prefix="orch-gate-"))
        wt = base / "wt"
        repo_norm = _norm_resolved(repo_path)
        wt_norm = _norm_resolved(wt)
        task_norm = _norm_resolved(Path(str(task_worktree))) if task_worktree else None
        protected = wt_norm == repo_norm or wt_norm.startswith(repo_norm + os.sep)
        protected = protected or bool(task_norm and (wt_norm == task_norm or wt_norm.startswith(task_norm + os.sep)))
        if protected:
            return fail("隔离 worktree 路径落在受保护目录内")
        code, _, error = _git_command(repo_path, "worktree", "add", "--detach", str(wt), commit)
        if code != 0:
            return fail(error or "git worktree add 失败")
        result.update({"status": "failed", "tail": [], "setup_status": "skipped"})
        if setup_cmd.strip():
            setup = run_gate(wt, setup_cmd, int(timeout), setup_log)
            result.update({"setup_status": setup.get("status"), "setup_exit": setup.get("gate_exit"), "setup_sec": setup.get("gate_sec"), "setup_log": setup.get("gate_log")})
            if setup.get("status") != "passed":
                result.update({"status": setup.get("status"), "gate_exit": None, "gate_sec": setup.get("gate_sec"), "gate_log": str(setup_log), "tail": setup.get("tail", [])})
                return result
        gate = run_gate(wt, command, int(timeout), log_path)
        result.update(gate)
        result.update({"isolated": True, "target_commit": commit, "setup_log": str(setup_log)})
        return result
    except Exception as exc:
        result.update({"status": "failed", "gate_exit": None, "tail": [str(exc)]})
        try:
            log_path.write_text(str(exc) + "\n", encoding="utf-8")
        except OSError:
            pass
        return result
    finally:
        if base is not None and wt is not None:
            cleanup_error = _cleanup_isolated(repo_path, base, wt)
            if cleanup_error:
                result["pre_cleanup_status"] = result.get("status")
                result["status"] = "failed"
                result["cleanup_error"] = cleanup_error
                result.setdefault("tail", []).append(f"cleanup_error: {cleanup_error}")
            else:
                result["cleanup_error"] = None


# Keep the previous private name available for callers that used it directly.
_run_gate = run_gate


def _branch_target(repo: Path | None, branch: str) -> tuple[str | None, dict[str, str] | None]:
    branch_name = branch.removeprefix("refs/heads/")
    if not branch_name or branch_name.startswith("-"):
        return None, {"check": "branch_invalid", "message": "任务 branch 非法，跳过 gate"}
    code, _, error = _git_command(repo, "check-ref-format", "--branch", branch_name)
    if code != 0:
        return None, {"check": "branch_invalid", "message": error or "branch 非法"}
    code, target, error = _git_command(repo, "rev-parse", "--verify", f"refs/heads/{branch_name}^{{commit}}")
    if code != 0 or not target:
        return None, {"check": "target_commit_missing", "message": error or "branch tip 不存在"}
    return target, None


def run_precheck(args: Any) -> tuple[int, dict[str, Any]]:
    task_id = str(args.task_id)
    precheck_report = getattr(args, "precheck_report", None)
    patterns = [str(item) for item in (args.allow or [])]
    for path in args.allow_file or []:
        patterns.extend(_read_allow_file(path))
    patterns = [item.strip() for item in patterns if item.strip() and not item.lstrip().startswith("#")]
    if not patterns and not args.no_scope_check:
        raise FlowError("至少提供一个 --allow 或 --allow-file，或显式使用 --no-scope-check", 2)
    report_dir = report_directory(args.report_dir)
    status = _object(run_orch(["task", "status", task_id, "--json"]), "task", "data")
    result = _object(run_orch(["task", "result", task_id, "--json"]), "result", "data")
    project_id = str(status.get("project_id") or result.get("project_id") or "")
    projects = _projects(run_orch(["project", "list", "--json"]))
    project = next((item for item in projects if str(item.get("id") or item.get("project_id")) == project_id), {})
    kind = subject_kind(status, result)
    changed = normalize_files(result.get("changed_files", []))
    base = str(status.get("base_commit") or result.get("base_commit") or "")
    branch = str(status.get("branch") or result.get("branch") or "")
    project_root = _git_root(status, result, project)
    git_files, git_error = [], None
    if base and branch:
        git_files, git_error = _git_diff(project_root, base, branch)
    elif branch and not base:
        git_error = "base_commit 为空，无法执行 git diff"
    failures: list[dict[str, Any]] = []
    warnings: list[str] = []
    if kind != "group" and status.get("status") != "done":
        failures.append({"check": "status", "message": f"status 必须为 done，实际为 {status.get('status', '')}"})
    if kind != "group" and status.get("error_code"):
        failures.append({"check": "error_code", "message": f"任务包含 error_code: {status['error_code']}"})
    evidence_error = None
    if kind == "group":
        evidence_error = group_evidence_error(
            task_id, status, result, project_path=str(project_root or ""), run_orch_fn=run_orch,
        )
        if evidence_error:
            failures.append({"check": evidence_error[0], "message": evidence_error[1]})
    if not branch:
        failures.append({"check": "branch", "message": "任务 branch 为空"})
    if git_error:
        check = "missing_base_commit" if branch and not base else "git_diff"
        failures.append({"check": check, "message": git_error})
    elif base and branch and changed != git_files:
        failures.append({"check": "changed_files_mismatch", "message": "result.changed_files 与 git diff 不一致", "expected": git_files, "actual": changed})
    if args.no_scope_check:
        warnings.append("已使用 --no-scope-check，未核对允许范围")
    else:
        out = [path for path in changed if not _allowed(path, patterns)]
        if out:
            failures.append({"check": "out_of_scope", "files": out, "message": "存在不在允许清单内的改动"})
    meta_path = _find_meta(report_dir, task_id, status, result)
    meta: dict[str, Any] = {}
    if meta_path:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            warnings.append(f"无法读取 meta.json: {meta_path}")
        if meta.get("readonly_violation"):
            failures.append({"check": "readonly_violation", "message": "meta.json 标记 readonly_violation"})
        if meta.get("output_truncated"):
            warnings.append("meta.json 标记 output_truncated")
    worktree_value = status.get("worktree_path") or result.get("worktree_path")
    worktree = Path(str(worktree_value)) if worktree_value else None
    cleaned = status.get("worktree_cleaned")
    if cleaned is None:
        cleaned = result.get("worktree_cleaned")
    verify_cmd = str(project.get("verify_cmd") or "").strip()
    setup_cmd = str(project.get("setup_cmd") or "").strip()
    target_commit: str | None = None
    if evidence_error:
        gate = {"status": "skipped", "gate_status": "skipped", "reason": "group_evidence_failed", "isolated": False}
    elif args.no_gate:
        gate = {"status": "skipped", "gate_status": "skipped"}
        warnings.append("已使用 --no-gate，未执行项目 gate")
    elif not verify_cmd:
        gate = {"status": "skipped_no_verify_cmd", "gate_status": "skipped_no_verify_cmd"}
        warnings.append("项目未配置 verify_cmd，跳过 gate")
        if precheck_report is not None:
            failure = "项目未配置 verify_cmd，不能复用 gate 证据"
            failures.append({"check": "gate_evidence_invalid", "message": failure})
            gate.update({"status": "skipped", "gate_status": "skipped", "reason": "gate_evidence_invalid"})
    elif precheck_report is not None:
        target_commit, branch_failure = _branch_target(project_root or worktree, branch)
        if branch_failure:
            failures.append(branch_failure)
            gate = {"status": "skipped", "gate_status": "skipped", "reason": branch_failure["check"],
                    "target_commit": target_commit, "isolated": False}
        else:
            gate, evidence_error = validate_gate_evidence(
                precheck_report, task_id=task_id, project_id=project_id,
                repo_root=project_root or worktree, target_commit=target_commit or branch,
                verify_cmd=verify_cmd, setup_cmd=setup_cmd,
            )
            if evidence_error:
                failures.append({"check": "gate_evidence_invalid", "message": evidence_error})
                gate = {"status": "skipped", "gate_status": "skipped", "reason": "gate_evidence_invalid",
                        "target_commit": target_commit, "isolated": False}
            else:
                gate["gate_status"] = "passed"
            if worktree is None or not worktree.is_dir() or bool(cleaned):
                failures.append({"check": "worktree_missing", "message": "gate 需要的 worktree 不存在或已清理"})
            else:
                code, dirty, error = _git_command(worktree, "--no-optional-locks", "status", "--porcelain")
                if code != 0 or dirty:
                    failures.append({"check": "worktree_dirty", "message": error or "worktree 有未提交改动"})
    elif worktree is None or not worktree.is_dir() or bool(cleaned):
        gate = {"status": "skipped", "gate_status": "skipped", "reason": "worktree_missing"}
        failures.append({"check": "worktree_missing", "message": "gate 需要的 worktree 不存在或已清理"})
    else:
        code, dirty, error = _git_command(worktree, "--no-optional-locks", "status", "--porcelain")
        if code != 0 or dirty:
            failures.append({"check": "worktree_dirty", "message": error or "worktree 有未提交改动"})
            gate = {"status": "skipped", "gate_status": "skipped", "reason": "worktree_dirty", "isolated": False}
        else:
            target_commit, branch_failure = _branch_target(project_root or worktree, branch)
            if branch_failure:
                failures.append(branch_failure)
                gate = {"status": "skipped", "gate_status": "skipped", "reason": branch_failure["check"], "target_commit": target_commit, "isolated": False}
            else:
                log_path = report_dir / f"{task_id}_{timestamp()}_gate.log"
                setup_log = log_path.with_name(log_path.stem + "_setup" + log_path.suffix)
                try:
                    gate = run_isolated_gate(project_root or worktree, target_commit or branch, verify_cmd, int(args.gate_timeout), log_path,
                                             setup_cmd=setup_cmd, setup_log_path=setup_log, task_worktree=worktree)
                except Exception as exc:
                    gate = _isolated_failure(log_path, str(exc), commit=target_commit)
                    gate.update({"gate_status": "failed", "isolated": True, "setup_log": str(setup_log)})
                gate["gate_status"] = gate.get("status")
                if gate.get("status") == "passed":
                    gate = annotate_gate_evidence(
                        gate, task_id=task_id, project_id=project_id, repo_root=project_root or worktree,
                        target_commit=target_commit or branch, verify_cmd=verify_cmd, setup_cmd=setup_cmd,
                    )
                if gate.get("status") in {"failed", "timeout"}:
                    failures.append({"check": "gate", "message": f"gate {gate['status']}"})
    report_path = report_dir / f"{task_id}_precheck_{timestamp()}.json"
    report = {
        "task_id": task_id, "input": {"allow": patterns, "allow_file": args.allow_file or [], "precheck_report": str(precheck_report) if precheck_report is not None else None,
                                         "no_gate": bool(args.no_gate), "no_scope_check": bool(args.no_scope_check), "gate_timeout": args.gate_timeout},
        "status": status, "result": {"changed_files": changed, "diff_stat": truncate(result.get("diff_stat"), 2000), "diff_path": result.get("diff_path"), "result_path": result.get("result_path"), "final_message": truncate(result.get("final_message"), 1000)},
        "git": {"base_commit": base, "branch": branch, "files": git_files, "error": git_error},
        "subject_kind": kind, "target_commit": target_commit, "failures": failures, "warnings": warnings,
        "meta_path": str(meta_path) if meta_path else None, "gate": gate, "gate_status": gate.get("status"),
        "isolated": gate.get("isolated"), "setup_status": gate.get("setup_status"),
        "cleanup_error": gate.get("cleanup_error"), "ok": not failures,
    }
    write_json(report_path, report)
    output = {"ok": not failures, "task_id": task_id, "subject_kind": kind, "target_commit": target_commit, "report_path": str(report_path), "failures": failures, "warnings": warnings,
              "gate": {key: value for key, value in gate.items() if key != "tail"}}
    if gate.get("status") in {"failed", "timeout"} and gate.get("tail"):
        output["gate_tail"] = gate["tail"]
    return (0 if not failures else 1), output
