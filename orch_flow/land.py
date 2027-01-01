"""Safe preflight and explicit ff-only completion for an orch task."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
from typing import Any

from .common import (
    FlowError,
    clean_git_env,
    default_accept_dir,
    group_evidence_error,
    group_snapshot,
    annotate_gate_evidence,
    report_directory,
    run_orch,
    subject_kind,
    timestamp,
    truncate,
    unwrap,
    validate_gate_evidence,
    write_json,
)
from .precheck import _read_allow_file, run_isolated_gate, run_precheck
from .review import parse_review_verdict


def _current_code_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _is_self_worktree(worktree: Path) -> bool:
    try:
        code_root = os.path.normcase(str(_current_code_root().resolve()))
        source_worktree = os.path.normcase(str(Path(worktree).resolve()))
        return code_root == source_worktree
    except (OSError, RuntimeError):
        try:
            try:
                code_path = _current_code_root()
            except (OSError, RuntimeError):
                code_path = Path(__file__).parent.parent
            code_root = os.path.normcase(os.path.realpath(code_path))
            source_worktree = os.path.normcase(os.path.realpath(worktree))
            return code_root == source_worktree
        except (OSError, RuntimeError):
            return False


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


def _git(repo: Path, *args: str) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, env=clean_git_env(),
        )
    except OSError as exc:
        return 127, "", str(exc)
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def _latest_review(report_dir: Path, task_id: str) -> Path | None:
    prefix = f"review_result_{task_id}_"
    candidates = [path for path in report_dir.glob("review_result_*.md") if path.name.startswith(prefix)]
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime_ns, path.name))


def _review_pair(report_path: Path, task_id: str) -> tuple[Path | None, dict[str, Any] | None, str | None]:
    prefix = f"review_result_{task_id}_"
    if not report_path.name.startswith(prefix) or not report_path.name.endswith(".md"):
        return None, None, "review_report_name_invalid"
    stamp = report_path.name[len(prefix):-3]
    meta_path = report_path.with_name(f"review_meta_{task_id}_{stamp}.json")
    if not report_path.is_file():
        return meta_path, None, "review_report_missing"
    if not meta_path.is_file():
        return meta_path, None, "review_meta_missing"
    try:
        report_text = report_path.read_text(encoding="utf-8")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return meta_path, None, "review_evidence_unreadable"
    if not isinstance(meta, dict):
        return meta_path, None, "review_meta_invalid"
    recorded_report = meta.get("report_path")
    if not isinstance(recorded_report, str) or not recorded_report.strip():
        return meta_path, meta, "review_report_meta_missing"
    try:
        if Path(recorded_report).resolve() != report_path.resolve():
            return meta_path, meta, "review_report_meta_mismatch"
    except OSError:
        return meta_path, meta, "review_report_meta_mismatch"
    if parse_review_verdict(report_text) != "PASS" or meta.get("verdict") != "PASS":
        return meta_path, meta, "review_not_pass"
    if meta.get("task_id") != task_id:
        return meta_path, meta, "review_task_id_mismatch"
    target = meta.get("target_commit")
    if not isinstance(target, str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", target):
        return meta_path, meta, "review_target_commit_missing"
    return meta_path, meta, None


def _slug(value: Any) -> str:
    result = re.sub(r"[^A-Za-z0-9._-]", "-", str(value or "")).strip("-")
    return result or "project"


def _accept_text(output: dict[str, Any], plan: str | None, changed: list[str], diff_stat: str,
                 review_task_id: str, worktree_gate: dict[str, Any], final_status: str, final_head: str) -> str:
    gate = output["main_gate"]
    cleanup = output["cleanup"]
    files = "\n".join(f"- `{item}`" for item in changed) or "- （无）"
    def gate_evidence(label: str, value: dict[str, Any]) -> str:
        if value.get("reused") is True:
            return (f"{label}：{value.get('status')}（复用 precheck 证据，来源报告 `{value.get('reused_from')}`，"
                    f"原始耗时 {value.get('gate_sec')} 秒，原始日志 `{value.get('gate_log') or '无'}`）")
        return f"{label}：{value.get('status')}（隔离 gate，目标提交 target_commit），耗时 {value.get('gate_sec')} 秒，日志 {value.get('gate_log') or '无'}"
    return f"""# 验收收尾草稿

**自动生成草稿（待 MainAgent 审核补全）**

由 orch-flow land 生成。日期：{date.today().isoformat()}

## 来源

- task_id：{output['task_id']}
- project_id：{output.get('project_id') or '未知'}
- 计划：{plan or '未提供'}
- review_task_id：{review_task_id or '未知'}

## 改动

- 任务标题：{output.get('task_title') or '未知'}
- branch：{output.get('branch') or '未知'}
- ff-only 合并：`{output.get('old_head') or '未知'}` → `{output.get('target_commit') or '未知'}`（目标提交 target_commit）
- changed_files：
{files}
- diff_stat：{diff_stat or '未提供'}

## 证据

- precheck 报告：{output.get('precheck_report') or '未生成'}
- {gate_evidence('worktree gate', worktree_gate)}
- review 报告：{output.get('review_report') or '未找到'}（PASS）
- review meta：{output.get('review_meta') or '未找到'}（target_commit `{output.get('target_commit') or '未知'}`）
- {gate_evidence('主仓库 gate', gate)}
- cleanup：cleaned={cleanup.get('cleaned')}，skipped={cleanup.get('skipped')}，reason={cleanup.get('reason') or '无'}，warning={cleanup.get('warning') or '无'}
- gate 后 git status --porcelain：{final_status or '干净'}
- gate 后 HEAD：{final_head or '无法读取'}

## 未做与遗留

- 未 push。
- 未删除任务 branch。
- 未自动解决冲突。
- 任务 branch 保留，待人工处理。
- group 使用 integration branch 作为目标，cleanup 后该 group 一次性消费，不再接受。
- 本草稿需人工补全。

## 收尾五项自查

1. 存档：草稿已生成，待人工确认存档位置。
2. 验证：precheck、review PASS 与主仓库 gate 通过，待人工复核证据。
3. 遗留与待办：待人工确认。
4. 规则与文档沉淀：待人工确认。
5. 记忆回写：待人工确认。
"""


def _save(output: dict[str, Any], report_path: Path) -> None:
    output["report_path"] = str(report_path)
    output["ok"] = not output["failures"] and output.get("error") is None
    try:
        write_json(report_path, output)
    except OSError as exc:
        output["warnings"].append(f"无法写 land 报告：{exc}")


def run_land(args: Any) -> tuple[int, dict[str, Any]]:
    report_dir = report_directory(args.report_dir)
    stamp = timestamp()
    report_path = report_dir / f"land_{args.task_id}_{stamp}.json"
    output: dict[str, Any] = {
        "ok": False, "applied": False, "dry_run": not bool(args.apply), "would_merge": False,
        "task_id": str(args.task_id), "input": {"precheck_report": (str(args.precheck_report) if getattr(args, "precheck_report", None) is not None else None)},
        "project_id": None, "branch": None, "task_title": None,
        "old_head": None, "target_commit": None, "precheck_report": None,
        "review_report": None, "review_meta": None,
        "main_gate": {"status": "not_run", "gate_exit": None, "gate_sec": None, "gate_log": None,
                      "executed": False, "reused": False, "reused_from": None},
        "cleanup": {"ok": None, "cleaned": None, "skipped": False, "reason": None, "warning": None}, "accept_path": None,
        "rolled_back": None, "rollback_exit": None, "rollback_head": None, "rollback_stderr": None,
        "rollback_error": None, "failures": [], "warnings": [], "error": None,
    }

    def fail(stage: str, code: str, message: str, exit_code: int = 1) -> tuple[int, dict[str, Any]]:
        output["stage"] = stage
        output["error"] = f"{code}: {message}"
        output["failures"].append({"check": code, "message": message})
        _save(output, report_path)
        return exit_code, output

    allow = [str(item).strip() for item in (args.allow or [])]
    for path in args.allow_file or []:
        try:
            allow.extend(_read_allow_file(path))
        except FlowError as exc:
            return fail("arguments", "allow_file_invalid", str(exc), 2)
    allow = [item for item in allow if item and not item.lstrip().startswith("#")]
    if not allow and not args.no_scope_check:
        return fail("arguments", "allow_missing", "至少提供一个 --allow 或 --allow-file，或显式使用 --no-scope-check", 2)

    pre_args = SimpleNamespace(
        task_id=args.task_id, allow=args.allow or [], allow_file=args.allow_file or [], no_gate=False,
        no_scope_check=bool(args.no_scope_check), gate_timeout=args.gate_timeout, report_dir=str(report_dir),
        precheck_report=getattr(args, "precheck_report", None),
    )
    try:
        pre_code, pre_output = run_precheck(pre_args)
    except Exception as exc:
        return fail("precheck", "precheck_failed", str(exc))
    output["precheck_report"] = pre_output.get("report_path")
    output["precheck"] = pre_output
    if pre_code != 0 or pre_output.get("ok") is not True:
        invalid = next((item for item in pre_output.get("failures", [])
                        if isinstance(item, dict) and item.get("check") == "gate_evidence_invalid"), None)
        if invalid:
            return fail("precheck", "gate_evidence_invalid", str(invalid.get("message") or "证据无效"))
        return fail("precheck", "precheck_failed", "precheck 未通过")
    pre_gate = pre_output.get("gate") if isinstance(pre_output.get("gate"), dict) else {}
    if pre_gate.get("status") == "skipped_no_verify_cmd":
        return fail("task", "verify_cmd_missing", "项目未配置 verify_cmd")
    if pre_gate.get("status") != "passed":
        return fail("precheck", "worktree_gate_not_passed", "land 要求来源 worktree gate 实际通过")
    try:
        status = _object(run_orch(["task", "status", args.task_id, "--json"]), "task", "data")
        result = _object(run_orch(["task", "result", args.task_id, "--json"]), "result", "data")
        project_id = str(status.get("project_id") or result.get("project_id") or "")
        projects = _projects(run_orch(["project", "list", "--json"]))
    except Exception as exc:
        return fail("task", "task_context_failed", str(exc))
    project = next((item for item in projects if str(item.get("id") or item.get("project_id")) == project_id), {})
    output["project_id"] = project_id or None
    output["task_title"] = str(status.get("title") or status.get("task_title") or "")
    output["branch"] = str(status.get("branch") or result.get("branch") or "") or None
    repo_value = next((project.get(key) for key in ("repo_path", "repository_path", "path", "root") if project.get(key)), None)
    repo = Path(str(repo_value)) if repo_value else None
    base_ref = str(project.get("base_ref") or status.get("base_ref") or "").removeprefix("refs/heads/")
    verify_cmd = str(project.get("verify_cmd") or "").strip()
    kind = subject_kind(status, result)
    initial_group_status = dict(status)
    if not project_id or not output["branch"] or not base_ref or repo is None or not repo.is_dir():
        return fail("task", "project_context_missing", "project_id、branch、repo_path 和 base_ref 必须可用")
    if not verify_cmd:
        return fail("task", "verify_cmd_missing", "项目未配置 verify_cmd")
    if kind == "group":
        evidence_error = group_evidence_error(
            args.task_id, status, result, project_path=str(repo), run_orch_fn=run_orch,
        )
        if evidence_error:
            return fail("task", "group_evidence_failed", f"{evidence_error[0]}: {evidence_error[1]}")

    review_report = Path(args.review_report) if args.review_report else _latest_review(report_dir, args.task_id)
    if review_report is None:
        return fail("review", "review_report_missing", "找不到 review PASS 报告")
    review_meta, meta, review_error = _review_pair(review_report, str(args.task_id))
    output["review_report"] = str(review_report)
    output["review_meta"] = str(review_meta) if review_meta else None
    if review_error or meta is None:
        return fail("review", review_error or "review_meta_invalid", "review 报告与 sidecar meta 校验失败")
    target_commit = str(meta["target_commit"])
    output["target_commit"] = target_commit
    if meta.get("target_branch") and meta["target_branch"] != output["branch"]:
        return fail("review", "review_branch_mismatch", "meta target_branch 与来源任务 branch 不匹配")

    if base_ref.startswith("-") or _git(repo, "check-ref-format", "--branch", base_ref)[0] != 0:
        return fail("main_repo", "base_ref_invalid", f"base_ref 不是本地 branch 名称：{base_ref}")
    head_code, current_branch, head_err = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if head_code != 0 or current_branch != base_ref:
        return fail("main_repo", "base_branch_mismatch", head_err or f"当前分支 {current_branch}，要求 {base_ref}")
    status_code, porcelain, status_err = _git(repo, "status", "--porcelain")
    if status_code != 0 or porcelain:
        return fail("main_repo", "main_repo_dirty", status_err or "主仓库工作区不干净")
    head_code, old_head, head_err = _git(repo, "rev-parse", "HEAD")
    branch_name = str(output["branch"]).removeprefix("refs/heads/")
    branch_check, _, branch_error = _git(repo, "check-ref-format", "--branch", branch_name)
    if head_code != 0 or branch_check != 0:
        return fail("main_repo", "branch_invalid", head_err or branch_error or "无法解析 HEAD 或任务 branch")
    tip_code, branch_tip, tip_error = _git(repo, "rev-parse", "--verify", f"refs/heads/{branch_name}^{{commit}}")
    if tip_code != 0:
        return fail("main_repo", "branch_missing", tip_error or "任务 branch 不存在")
    if branch_tip.lower() != target_commit.lower():
        return fail("review", "review_commit_mismatch", "任务 branch tip 已不同于 review meta target_commit")
    ancestor_code, _, ancestor_error = _git(repo, "merge-base", "--is-ancestor", old_head, target_commit)
    if ancestor_code != 0:
        return fail("main_repo", "not_fast_forward", ancestor_error or "target_commit 不是主分支的后代")
    output["old_head"] = old_head
    output["would_merge"] = True
    output["checks"] = {"base_branch": base_ref, "main_clean": True, "review_commit_matches_tip": True,
                        "fast_forward": True, "main_gate_reused": False}
    if not args.apply:
        output["stage"] = "preflight_passed"
        _save(output, report_path)
        return 0, output

    try:
        latest = _object(run_orch(["task", "status", args.task_id, "--json"]), "task", "data")
    except Exception as exc:
        return fail("race_check", "task_status_recheck_failed", str(exc))
    if kind == "group":
        try:
            latest_result = _object(run_orch(["task", "result", args.task_id, "--json"]), "result", "data")
        except Exception as exc:
            return fail("race_check", "group_evidence_failed", str(exc))
        evidence_error = group_evidence_error(
            args.task_id, latest, latest_result, project_path=str(repo), run_orch_fn=run_orch,
        )
        if evidence_error:
            return fail("race_check", "group_evidence_failed", f"{evidence_error[0]}: {evidence_error[1]}")
        compare_keys = ("project_id", "branch", "worktree_path", "worktree_cleaned", "integration_run_id", "updated_at")
        initial_values = group_snapshot(initial_group_status)
        latest_values = group_snapshot(latest)
        if any(initial_values.get(key) != latest_values.get(key) for key in compare_keys):
            return fail("race_check", "group_changed", "合并前 group status 快照已变化")
    elif latest.get("status") != "done" or latest.get("error_code") or str(latest.get("project_id") or "") != project_id or str(latest.get("branch") or "") != output["branch"]:
        return fail("race_check", "task_changed", "合并前任务状态、project 或 branch 已变化")
    current_branch_code, latest_branch, _ = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    latest_head_code, latest_head, _ = _git(repo, "rev-parse", "HEAD")
    latest_status_code, latest_status, _ = _git(repo, "status", "--porcelain")
    latest_tip_code, latest_tip, _ = _git(repo, "rev-parse", "--verify", f"refs/heads/{branch_name}^{{commit}}")
    if current_branch_code or latest_branch != base_ref or latest_head_code or latest_head != old_head or latest_status_code or latest_status:
        return fail("race_check", "main_repo_changed", "合并前主仓库分支、HEAD 或干净状态已变化")
    if latest_tip_code or latest_tip.lower() != target_commit.lower():
        return fail("race_check", "branch_tip_changed", "合并前任务 branch tip 已变化")
    worktree_value = latest.get("worktree_path") or status.get("worktree_path") or result.get("worktree_path")
    worktree = Path(str(worktree_value)) if worktree_value else None
    if worktree is None or not worktree.is_dir():
        return fail("race_check", "worktree_missing", "合并前来源 worktree 不存在")
    worktree_code, worktree_status, worktree_error = _git(worktree, "--no-optional-locks", "status", "--porcelain")
    if worktree_code != 0 or worktree_status:
        return fail("race_check", "worktree_dirty", worktree_error or "合并前来源 worktree 不干净")

    accept_dir = Path(args.accept_dir).expanduser() if args.accept_dir else default_accept_dir().expanduser()
    try:
        accept_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return fail("accept", "accept_write_failed", str(exc))

    merge_code, _, merge_error = _git(repo, "merge", "--ff-only", target_commit)
    if merge_code != 0:
        return fail("merge", "merge_failed", merge_error or "git merge --ff-only 失败")
    merged_code, merged_head, merged_error = _git(repo, "rev-parse", "HEAD")
    if merged_code != 0 or merged_head.lower() != target_commit.lower():
        return fail("merge", "merge_head_mismatch", merged_error or f"合并后 HEAD 为 {merged_head}")
    output["applied"] = True
    output["dry_run"] = False
    setup_cmd = str(project.get("setup_cmd") or "").strip()
    explicit_precheck_report = getattr(args, "precheck_report", None)
    evidence_source = explicit_precheck_report if explicit_precheck_report is not None else pre_output.get("report_path")
    gate, evidence_error = validate_gate_evidence(
        evidence_source, task_id=str(args.task_id), project_id=project_id, repo_root=repo,
        target_commit=target_commit, verify_cmd=verify_cmd, setup_cmd=setup_cmd,
    ) if evidence_source else (None, "precheck 报告路径缺失")
    if gate is not None:
        output["checks"]["main_gate_reused"] = True
    else:
        output["warnings"].append(f"无法复用 precheck gate 证据，已重新执行主 gate：{evidence_error}")
        gate_log = str(report_dir / f"land_{args.task_id}_{stamp}_maingate.log")
        try:
            gate = run_isolated_gate(
                str(repo), target_commit, verify_cmd, int(args.gate_timeout), Path(gate_log),
                setup_cmd=setup_cmd, task_worktree=str(worktree),
            )
        except Exception as exc:
            gate = {"status": "failed", "gate_exit": None, "gate_sec": 0, "gate_log": gate_log, "tail": [str(exc)]}
        gate.update({"executed": True, "reused": False, "reused_from": None})
        if gate.get("status") == "passed":
            gate = annotate_gate_evidence(
                gate, task_id=str(args.task_id), project_id=project_id, repo_root=repo,
                target_commit=target_commit, verify_cmd=verify_cmd, setup_cmd=setup_cmd,
            )
    output["main_gate"] = {key: value for key, value in gate.items() if key != "tail"}
    if gate.get("status") != "passed":
        reset_code, _, reset_error = _git(repo, "reset", "--keep", old_head)
        after_code, after_head, after_error = _git(repo, "rev-parse", "HEAD")
        output["rollback_exit"] = reset_code
        output["rollback_head"] = after_head or None
        output["rollback_stderr"] = reset_error
        output["rolled_back"] = reset_code == 0 and after_code == 0 and after_head.lower() == old_head.lower()
        if not output["rolled_back"]:
            output["rollback_error"] = (
                f"reset rc={reset_code}; reset stderr={reset_error or '（无）'}; "
                f"回退后 HEAD={after_head or '（无法读取）'}"
            )
            if after_code != 0:
                output["rollback_error"] += f"; rev-parse stderr={after_error or '（无）'}"
            return fail("main_gate", "main_gate_failed", "主分支仍含合并提交，需人工处理；" + output["rollback_error"])
        output["applied"] = False
        return fail("main_gate", "main_gate_failed", f"主仓库 gate {gate.get('status')}，已回退到 {old_head}")

    final_status_code, final_status, final_status_error = _git(repo, "status", "--porcelain")
    final_head_code, final_head, final_head_error = _git(repo, "rev-parse", "HEAD")
    if final_status_code or final_head_code:
        return fail("main_repo", "post_gate_state_failed", final_status_error or final_head_error or "无法读取 gate 后主仓库状态")
    if _is_self_worktree(worktree):
        warning = (
            f"当前代码位于待清理 worktree 内，已跳过自动 cleanup；请从主仓库入口运行 "
            f"orch task cleanup {args.task_id} --json"
        )
        output["cleanup"] = {
            "ok": False, "cleaned": False, "skipped": True,
            "reason": "self_worktree", "warning": warning,
        }
        output["warnings"].append(warning)
    else:
        try:
            cleaned_payload = run_orch(["task", "cleanup", args.task_id, "--json"])
            cleaned_obj = _object(cleaned_payload, "task", "data", "result")
            cleaned = cleaned_obj.get("cleaned") is True
            cleanup_failed = bool(cleaned_obj.get("cleanup_failed"))
            warning = None if cleaned and not cleanup_failed else str(cleaned_obj.get("error") or "orch cleanup 未确认 cleaned=true")
            output["cleanup"] = {
                "ok": warning is None, "cleaned": cleaned, "skipped": False,
                "reason": None, "warning": warning,
            }
            if warning:
                output["warnings"].append(f"cleanup 失败：{warning}")
        except Exception as exc:
            output["cleanup"] = {
                "ok": False, "cleaned": False, "skipped": False,
                "reason": None, "warning": str(exc),
            }
            output["warnings"].append(f"cleanup 失败：{exc}")
    changed = result.get("changed_files") if isinstance(result.get("changed_files"), list) else []
    diff_stat = truncate(result.get("diff_stat"), 4000)
    project_name = str(project.get("name") or project.get("id") or project_id)
    accept_path = accept_dir / f"accept_{_slug(project_name)}_{_slug(args.task_id)}_{timestamp()}.md"
    output["accept_path"] = str(accept_path)
    review_task_id = str(meta.get("review_task_id") or "")
    try:
        accept_dir.mkdir(parents=True, exist_ok=True)
        with accept_path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(_accept_text(output, args.plan, changed, diff_stat, review_task_id, pre_gate, final_status, final_head))
    except FileExistsError:
        return fail("accept", "accept_exists", f"accept 草稿已存在，未覆盖：{accept_path}")
    except OSError as exc:
        return fail("accept", "accept_write_failed", str(exc))
    output["stage"] = "completed"
    _save(output, report_path)
    return 0, output
