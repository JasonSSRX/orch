"""Generation and submission of independent read-only review tasks."""

from __future__ import annotations

import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import (
    FlowError,
    OrchError,
    clean_git_env,
    group_evidence_error,
    normalize_files,
    report_directory,
    run_orch,
    subject_kind,
    timestamp,
    truncate,
    unwrap,
    write_json,
)


def _object(payload: Any, *names: str) -> dict[str, Any]:
    value = payload
    for _ in range(3):
        nested = unwrap(value, *names)
        if nested is value:
            break
        value = nested
    return value if isinstance(value, dict) else {}


def _read_result_message(result: dict[str, Any]) -> str:
    # Prefer the complete result file because final_message may be a 6000-character preview.
    path = result.get("result_path")
    if path:
        try:
            message = Path(str(path)).read_text(encoding="utf-8")
            if message:
                return message
        except (OSError, UnicodeError):
            pass
    return str(result.get("final_message") or "")


def _wait_object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    merged: dict[str, Any] = {}
    for key in ("data", "task", "result"):
        value = payload.get(key)
        if isinstance(value, dict):
            merged.update(value)
    merged.update({key: value for key, value in payload.items() if key not in {"data", "task", "result"}})
    return merged


def _review_fields(text: str) -> tuple[str, str, str]:
    verdict_lines = [line.strip() for line in text.splitlines() if line.strip()]
    summary_match = re.search(r"(?im)^\s*REVIEW_SUMMARY\s*:\s*(.*?)\s*$", text)
    blockers_match = re.search(r"(?im)^\s*REVIEW_BLOCKERS\s*:\s*(.*?)\s*$", text)
    verdict = parse_review_verdict(text)
    summary = truncate(summary_match.group(1) if summary_match else "", 200)
    blockers = (blockers_match.group(1).strip() if blockers_match else "") or "无"
    return verdict, summary, blockers


def parse_review_verdict(text: str) -> str:
    """Accept a verdict only when matching PASS/NEEDS_CHANGES lines wrap the report."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    pattern = re.compile(r"REVIEW_VERDICT:\s*(PASS|NEEDS_CHANGES)")
    first = pattern.fullmatch(lines[0]) if lines else None
    last = pattern.fullmatch(lines[-1]) if lines else None
    return first.group(1) if first and last and first.group(1) == last.group(1) else "UNKNOWN"


def _wait_failure_output(
    report_path: Path, review_task_id: str, prompt_path: Path, message: str,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    report_path.write_text(f"REVIEW_VERDICT: UNKNOWN\nREVIEW_SUMMARY: {truncate(message, 200)}\nREVIEW_BLOCKERS: 无\n", encoding="utf-8")
    output = {"verdict": "UNKNOWN", "summary": truncate(message, 200), "blockers": "无", "review_task_id": review_task_id, "report_path": str(report_path), "prompt_path": str(prompt_path)}
    if warnings:
        output["warnings"] = warnings
    return output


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


def _prompt(
    task_id: str, status: dict[str, Any], result: dict[str, Any], project_path: str,
    allow: list[str], plan: str | None, spec: str | None, target_commit: str | None,
) -> str:
    changed = normalize_files(result.get("changed_files", []))
    branch = status.get("branch", "")
    base = status.get("base_commit", "")
    files = "\n".join(f"- {item}" for item in changed) or "- （无）"
    allowed = "\n".join(f"- {item}" for item in allow) or "- （未提供，按任务范围审查）"
    final = truncate(result.get("final_message"), 1000)
    return f"""# 独立只读审查

你是独立审查者。你必须严格只读，不得修改、创建或删除任何文件，不得运行会写盘的测试或构建。允许使用只读 git 命令和文本检查。

## 来源任务

- task_id: {task_id}
- project_id: {status.get('project_id', '')}
- project_path: {project_path}
- source_worktree: {status.get('worktree_path', '')}
- base_commit: {base}
- target_branch: {branch}
- target_commit: {target_commit or '无法预先解析'}
- changed_files:\n{files}
- diff_stat: {truncate(result.get('diff_stat'), 2000)}
- diff_path: {result.get('diff_path', '')}
- result_path: {result.get('result_path', '')}
- task final message:\n{final}
- user plan: {plan or '未提供'}
- user spec: {spec or '未提供'}
- allowed files:\n{allowed}

当前审查任务的只读 worktree 已检出目标分支。请在当前审查任务提供的工作目录中审查。可使用 `git diff {base}..HEAD --no-color` 查看改动。

## 必须检查

检查范围、测试削弱、功能与回归风险、测试充分性、文档同步，并列出具体问题。每个问题必须给出文件:行号、证据和建议。

## 强制输出格式

第一行必须是 `REVIEW_VERDICT: PASS` 或 `REVIEW_VERDICT: NEEDS_CHANGES`。
第二行必须是 `REVIEW_SUMMARY: <不超过200字符>`。
第三行必须是 `REVIEW_BLOCKERS: 无` 或用分号分隔阻断项。
其后写完整审查报告。末尾单独一行再次写 `REVIEW_VERDICT: ...`。
"""


def _git_target_commit(project_path: str, branch: str) -> str | None:
    if not project_path or not branch:
        return None
    branch = branch.removeprefix("refs/heads/")
    ref = f"refs/heads/{branch}^{{commit}}"
    try:
        completed = subprocess.run(
            ["git", "-C", project_path, "rev-parse", "--verify", ref],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            env=clean_git_env(),
        )
    except OSError:
        return None
    value = completed.stdout.strip()
    return value if completed.returncode == 0 and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value) else None


def _review_meta(
    task_id: str, review_task_id: str, target_commit: str | None,
    status: dict[str, Any], result: dict[str, Any], verdict: str,
    summary: str, blockers: str, report_path: Path | None, prompt_path: Path,
) -> dict[str, Any]:
    return {
        "version": 1,
        "task_id": task_id,
        "subject_kind": subject_kind(status, result),
        "review_task_id": review_task_id,
        "target_commit": target_commit,
        "target_branch": str(status.get("branch") or ""),
        "base_ref": str(status.get("base_commit") or status.get("base_ref") or ""),
        "verdict": verdict,
        "summary": summary,
        "blockers": blockers,
        "report_path": str(report_path.resolve()) if report_path else None,
        "reviewed_at": datetime.now().astimezone().isoformat(),
        "prompt_path": str(prompt_path),
    }


def _write_meta(path: Path, value: dict[str, Any], warnings: list[str]) -> None:
    try:
        write_json(path, value)
    except OSError as exc:
        warnings.append(f"无法写 review meta: {exc}")


def run_review(args: Any) -> tuple[int, dict[str, Any]]:
    task_id = str(args.task_id)
    report_dir = report_directory(args.report_dir)
    status_payload = run_orch(["task", "status", task_id, "--json"])
    result_payload = run_orch(["task", "result", task_id, "--json"])
    status = _object(status_payload, "task", "data")
    result = _object(result_payload, "result", "data")
    kind = subject_kind(status, result)
    allow = [str(item).strip() for item in (args.allow or []) if str(item).strip() and not str(item).lstrip().startswith("#")]
    for path in args.allow_file or []:
        try:
            allow.extend(line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#"))
        except OSError as exc:
            raise FlowError(f"无法读取 allow 文件 {path}: {exc}") from exc
    stamp = timestamp()
    prompt_path = report_dir / f"{task_id}_review_prompt_{stamp}.md"
    project_id = str(status.get("project_id") or result.get("project_id") or "")
    if not project_id:
        raise FlowError("来源任务缺少 project_id", 1)
    project_path = ""
    warnings: list[str] = []
    try:
        projects = _projects(run_orch(["project", "list", "--json"]))
        project = next((item for item in projects if str(item.get("id") or item.get("project_id")) == project_id), {})
        project_path = str(project.get("repo_path") or project.get("repository_path") or project.get("path") or "")
        if not project_path:
            warnings.append(f"未能从 project list 获取 project_path（project_id: {project_id}）")
    except FlowError as exc:
        warnings.append(f"project list 获取 project_path 失败: {exc}")
    if kind == "group":
        evidence_error = group_evidence_error(
            task_id, status, result, project_path=project_path, run_orch_fn=run_orch,
        )
        if evidence_error:
            raise FlowError(f"{evidence_error[0]}: {evidence_error[1]}", 1)
    elif status.get("status") != "done" or not status.get("branch"):
        raise FlowError("来源任务必须 status=done 且 branch 非空", 1)
    target_commit = _git_target_commit(project_path, str(status.get("branch") or ""))
    if not target_commit:
        warnings.append("无法在提交审查前解析目标提交，将在审查任务创建后尝试读取 base_commit")
    prompt_path.write_text(_prompt(task_id, status, result, project_path, allow, args.plan, args.spec, target_commit), encoding="utf-8")
    try:
        submit = run_orch([
            "task", "submit", "--project", project_id, "--title", f"独立只读审查 {task_id}", "--agent", args.agent,
            "--task-type", "review", "--permission", "read-only", "--base-ref", str(status["branch"]),
            "--timeout", str(args.timeout), "--prompt-file", str(prompt_path), "--json",
        ])
    except OrchError as exc:
        raise FlowError(str(exc), 1) from exc
    submitted = _object(submit, "task", "data", "result")
    review_task_id = ""
    if isinstance(submit, dict):
        review_task_id = str(
            submitted.get("review_task_id")
            or submitted.get("task_id")
            or submitted.get("id")
            or submit.get("review_task_id")
            or ""
        )
    if not review_task_id:
        raise FlowError("orch submit 未返回 review_task_id", 1)
    try:
        review_status = _object(run_orch(["task", "status", review_task_id, "--json"]), "task", "data")
    except FlowError as exc:
        review_status = {}
        warnings.append(f"无法读取审查任务 base_commit: {exc}")
    review_commit = str(review_status.get("base_commit") or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", review_commit):
        target_commit = review_commit
    else:
        target_commit = _git_target_commit(project_path, str(status.get("branch") or ""))
    if not target_commit:
        warnings.append("review meta 的 target_commit 为空，land 将拒绝该审查证据")
    if args.no_wait:
        output = {"verdict": "SUBMITTED", "summary": "审查任务已提交", "blockers": "无", "review_task_id": review_task_id, "prompt_path": str(prompt_path), "report_path": None}
        meta_path = report_dir / f"review_meta_{task_id}_{stamp}.json"
        _write_meta(meta_path, _review_meta(task_id, review_task_id, target_commit, status, result, "SUBMITTED", output["summary"], "无", None, prompt_path), warnings)
        output["meta_path"] = str(meta_path)
        if warnings:
            output["warnings"] = warnings
        return 0, output
    try:
        waited = run_orch(["task", "wait", review_task_id, "--timeout", str(args.wait_timeout), "--json"])
    except OrchError as exc:
        report_path = report_dir / f"review_result_{task_id}_{stamp}.md"
        output = _wait_failure_output(report_path, review_task_id, prompt_path, str(exc), warnings)
        meta_path = report_dir / f"review_meta_{task_id}_{stamp}.json"
        _write_meta(meta_path, _review_meta(task_id, review_task_id, target_commit, status, result, "UNKNOWN", output["summary"], output["blockers"], report_path, prompt_path), warnings)
        output["meta_path"] = str(meta_path)
        return 1, output
    waited_obj = _wait_object(waited)
    status_value = str(waited_obj.get("status") or "")
    terminal = {"done", "failed", "error", "cancelled", "canceled", "timeout"}
    if status_value not in terminal:
        report_path = report_dir / f"review_result_{task_id}_{stamp}.md"
        output = _wait_failure_output(report_path, review_task_id, prompt_path, f"审查等待未到终态: {status_value or 'unknown'}", warnings)
        meta_path = report_dir / f"review_meta_{task_id}_{stamp}.json"
        _write_meta(meta_path, _review_meta(task_id, review_task_id, target_commit, status, result, "UNKNOWN", output["summary"], output["blockers"], report_path, prompt_path), warnings)
        output["meta_path"] = str(meta_path)
        return 1, output
    review_text = _read_result_message(waited_obj)
    result_path = waited_obj.get("result_path")
    report_path = report_dir / f"review_result_{task_id}_{stamp}.md"
    report_path.write_text(review_text, encoding="utf-8")
    verdict, summary, blockers = _review_fields(review_text)
    if status_value != "done" or waited_obj.get("error_code"):
        verdict = "UNKNOWN"
        if not summary:
            summary = f"审查任务未成功完成: {status_value or 'unknown'}"
    meta_path = report_dir / f"review_meta_{task_id}_{stamp}.json"
    _write_meta(meta_path, _review_meta(task_id, review_task_id, target_commit, status, result, verdict, summary, blockers, report_path, prompt_path), warnings)
    cleanup_warning = ""
    if not args.keep_worktree:
        try:
            run_orch(["task", "cleanup", review_task_id, "--json"])
        except FlowError as exc:
            cleanup_warning = str(exc)
    output = {"verdict": verdict, "summary": summary, "blockers": blockers, "review_task_id": review_task_id, "report_path": str(report_path), "prompt_path": str(prompt_path)}
    output["meta_path"] = str(meta_path)
    if result_path is not None:
        output["result_path"] = str(result_path)
    if cleanup_warning:
        output["warning"] = f"cleanup 失败: {cleanup_warning}"
    if warnings:
        output["warnings"] = warnings
    return (0 if verdict == "PASS" else 1), output
