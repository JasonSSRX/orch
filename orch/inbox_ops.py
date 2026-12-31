"""Inbox aggregation, continuation payloads, and deterministic formatting."""

import os
import subprocess
from pathlib import Path

from . import security
from .config import DEFAULT_CONFIG
from .errors import OrchError
from .inbox_evidence import (
    candidate_evidence, continuation, find_latest_candidate, group_evidence,
    latest_turn, resolve_reports_dir, safe_run_result, validate_candidate,
)
from .inbox_snapshot import snapshot_database


CODES = (
    "task_failed", "task_timeout", "group_failed", "group_needs_integration",
    "review_needs_changes", "review_stale", "review_missing",
    "task_ready_land", "group_ready_integrate",
    "queued_capacity_blocked",
)
_PATH_FIELDS = {"evidence", "next_argv", "next_exec", "next_cwd", "next_env", "next_command"}


def _next(home_abs, argv, executable=True, requires=None):
    logical, command_exec, cwd, env, command = continuation(argv, home_abs)
    return {
        "next_argv": logical, "next_exec": command_exec, "next_cwd": cwd,
        "next_env": env, "next_executable": bool(executable),
        "next_requires": list(requires or []), "next_command": command,
    }


def _item(code, task, reason, evidence, home_abs, argv, executable=True, requires=None):
    item = {
        "code": code, "task_id": task.get("id"), "project_id": task.get("project_id"),
        "kind": task.get("kind"), "status": task.get("status"), "reason": reason,
        "evidence": list(dict.fromkeys(str(path) for path in evidence)),
    }
    item.update(_next(home_abs, argv, executable, requires))
    return item


def _status_next(home_abs, task_id):
    return ["orch", "task", "status", str(task_id), "--json"]


def _review_next(home_abs, task_id, reports_dir):
    return ["orch-flow", "review", str(task_id), "--report-dir", str(reports_dir), "--json"]


def _result_next(task_id):
    return ["orch", "task", "result", str(task_id), "--json"]


def _turn_result(home_abs, task, turns):
    path = safe_run_result(home_abs, task.get("id"), turns)
    return [str(path)] if path is not None else []


def _review_item(home_abs, reports_dir, task, turns, project, allow_file, directory_cache):
    branch = task.get("branch")
    if branch is None or branch == "":
        return _item(
            "review_stale", task, "branch_missing", [], home_abs,
            _status_next(home_abs, task["id"]),
        )
    worktree = task.get("worktree_path")
    try:
        worktree_ok = bool(worktree) and Path(worktree).is_dir()
    except (OSError, RuntimeError, ValueError, TypeError):
        worktree_ok = False
    if not worktree_ok:
        return _item(
            "review_stale", task, "worktree_missing", [], home_abs,
            _status_next(home_abs, task["id"]),
        )
    cache_key = (reports_dir, task["id"])
    if cache_key not in directory_cache:
        directory_cache[cache_key] = find_latest_candidate(reports_dir, task["id"])
    pair, directory_ok, directory_error = directory_cache[cache_key]
    if directory_error:
        evidence = candidate_evidence(pair, reports_dir, allow_fallback=directory_ok)
        return _item("review_missing", task, directory_error, evidence, home_abs,
                     _review_next(home_abs, task["id"], reports_dir))
    if pair is None:
        return _item(
            "review_missing", task, "review_report_missing",
            candidate_evidence(None, reports_dir, allow_fallback=directory_ok), home_abs,
            _review_next(home_abs, task["id"], reports_dir),
        )
    state, reason, verdict = validate_candidate(task, pair, turns, project)
    evidence = candidate_evidence(pair, reports_dir, allow_fallback=directory_ok)
    if state == "needs_changes":
        return _item("review_needs_changes", task, reason, evidence, home_abs,
                     _result_next(task["id"]))
    if state == "ready":
        allow = allow_file if allow_file is not None else "<allow-file>"
        argv = [
            "orch-flow", "land", str(task["id"]), "--report-dir", str(reports_dir),
            "--review-report", str(pair[0]), "--allow-file", allow, "--json",
        ]
        requires = [] if allow_file is not None else ["allow_file"]
        return _item("task_ready_land", task, reason, evidence, home_abs, argv,
                     allow_file is not None, requires)
    if state == "stale":
        return _item("review_stale", task, reason, evidence, home_abs,
                     _review_next(home_abs, task["id"], reports_dir))
    return _item("review_missing", task, reason, evidence, home_abs,
                 _review_next(home_abs, task["id"], reports_dir))


def _is_review_task(task):
    worktree_cleaned = task.get("worktree_cleaned")
    parent_task_id = task.get("parent_task_id")
    return (
        task.get("kind") == "task" and (parent_task_id is None or parent_task_id == "")
        and task.get("status") == "done"
        and task.get("permission") in ("workspace-write", "full-access")
        and isinstance(worktree_cleaned, int)
        and not isinstance(worktree_cleaned, bool)
        and worktree_cleaned == 0
    )


def _capacity_item(home_abs, task, running, cfg):
    defaults = dict(DEFAULT_CONFIG.get("limits", {}))
    configured = (cfg or {}).get("limits", {}) or {}
    limits = {**defaults, **configured}
    global_limit = int(limits["global"])
    agent_limit = int(limits.get(task.get("agent_id"), limits["default_agent_concurrency"]))
    if running >= global_limit:
        reason = f"global_limit={running}/{global_limit}"
    else:
        agent_running = running_by_agent = None
        # The caller places a per-agent count on the temporary row.
        agent_running = int(task.get("_agent_running", 0))
        running_by_agent = agent_running
        if running_by_agent < agent_limit:
            return None
        reason = f"agent_limit={task.get('agent_id') or '(none)'}:{running_by_agent}/{agent_limit}"
    return _item("queued_capacity_blocked", task, reason, [], home_abs,
                 _status_next(home_abs, task["id"]))


def collect_inbox(home_abs, cfg, project=None, reports_dir=None, allow_file=None):
    home_abs = Path(home_abs)
    reports_dir = resolve_reports_dir(reports_dir) if reports_dir is not None else resolve_reports_dir()
    snapshot = snapshot_database(home_abs, reports_dir)
    tasks = snapshot["tasks"]
    turns = snapshot["turns"]
    projects = {row["id"]: row for row in snapshot["projects"]}
    items = []
    directory_cache = {}
    for task in tasks:
        kind = task.get("kind")
        status = task.get("status")
        if kind == "task" and status in ("failed", "timeout"):
            code = "task_failed" if status == "failed" else "task_timeout"
            reason = task.get("error_code") or ("failed" if status == "failed" else "timeout")
            items.append(_item(code, task, reason, _turn_result(home_abs, task, turns), home_abs,
                               _status_next(home_abs, task["id"])))
        elif kind == "group" and status in ("failed", "needs_integration"):
            code = "group_failed" if status == "failed" else "group_needs_integration"
            reason = task.get("error_code") or ("group_failed" if status == "failed" else "needs_integration")
            items.append(_item(code, task, reason, group_evidence(home_abs, task["id"]), home_abs,
                               _status_next(home_abs, task["id"])))
    groups = [row for row in tasks if row.get("kind") == "group" and row.get("status") == "open"]
    for group in groups:
        children = [row for row in tasks if row.get("parent_task_id") == group.get("id")]
        if children and all(row.get("kind") == "task" and row.get("status") == "done" for row in children):
            children.sort(key=lambda row: (row.get("created_at") or "", str(row.get("id"))))
            evidence = []
            for child in children:
                evidence.extend(_turn_result(home_abs, child, turns))
            items.append(_item("group_ready_integrate", group, "all_children_done", evidence, home_abs,
                               ["orch", "task", "integrate", str(group["id"]), "--json"]))
    for task in tasks:
        if _is_review_task(task):
            items.append(_review_item(home_abs, reports_dir, task, turns,
                                      projects.get(task.get("project_id")), allow_file, directory_cache))
    running = [row for row in tasks if row.get("status") == "running"]
    running_by_agent = {}
    for row in running:
        key = row.get("agent_id")
        running_by_agent[key] = running_by_agent.get(key, 0) + 1
    for task in tasks:
        if task.get("kind") != "task" or task.get("status") != "queued":
            continue
        if project is not None and task.get("project_id") != project:
            continue
        if not any(row.get("task_id") == task.get("id") and row.get("status") == "queued" for row in turns):
            continue
        enriched = dict(task)
        enriched["_agent_running"] = running_by_agent.get(task.get("agent_id"), 0)
        item = _capacity_item(home_abs, enriched, len(running), cfg)
        if item:
            items.append(item)
    if project is not None:
        items = [item for item in items if item.get("project_id") == project]
    order = {code: index for index, code in enumerate(CODES)}
    items.sort(key=lambda item: (order.get(item["code"], len(CODES)), str(item.get("task_id")), item["code"]))
    counts = {code: 0 for code in CODES}
    for item in items:
        counts[item["code"]] += 1
    return {
        "ok": True, "items": items, "count": len(items), "counts": counts,
        "reports_dir": str(reports_dir), "project": project,
    }


def _replace_path(value, secrets):
    if not isinstance(value, str):
        return value, False
    output = value
    for secret in secrets:
        if secret and secret in output:
            output = output.replace(secret, security.REDACTED)
    return output, output != value


def sanitize_inbox_payload(payload):
    security.refresh_secret_cache()
    secrets = security.secret_values()
    result = dict(payload)
    result["reports_dir"], _ = _replace_path(result.get("reports_dir"), secrets)
    result["project"] = security.redact(result.get("project")) if result.get("project") is not None else None
    clean_items = []
    for original in payload.get("items", []):
        item = {}
        path_changed = False
        for key, value in original.items():
            if key in _PATH_FIELDS:
                if isinstance(value, list):
                    cleaned = []
                    for entry in value:
                        new, changed = _replace_path(entry, secrets)
                        cleaned.append(new)
                        path_changed = path_changed or changed
                    item[key] = cleaned
                elif isinstance(value, dict):
                    cleaned = {}
                    for subkey, entry in value.items():
                        new, changed = _replace_path(entry, secrets)
                        cleaned[subkey] = new
                        path_changed = path_changed or changed
                    item[key] = cleaned
                else:
                    item[key], changed = _replace_path(value, secrets)
                    path_changed = path_changed or changed
            else:
                item[key] = security.redact_obj(value)
        if path_changed:
            item["next_executable"] = False
            required = list(item.get("next_requires") or [])
            if "redacted_secret" not in required:
                required.append("redacted_secret")
            item["next_requires"] = required
        if isinstance(item.get("next_argv"), list):
            item["next_command"] = subprocess.list2cmdline(item["next_argv"])
        clean_items.append(item)
    result["items"] = clean_items
    return result


def format_inbox_text(payload):
    lines = []
    for item in payload.get("items", []):
        lines.append(
            f"[{item['code']}] task_id={item['task_id']} kind={item['kind']} "
            f"status={item['status']} reason={item['reason']}"
        )
        evidence = item.get("evidence") or []
        if evidence:
            lines.extend(f"  evidence: {path}" for path in evidence)
        else:
            lines.append("  evidence: -")
        next_line = f"  next: {item['next_command']}"
        if not item.get("next_executable", True):
            next_line += " (requires: " + ", ".join(item.get("next_requires") or []) + ")"
        lines.append(next_line)
    lines.append(f"inbox: {len(payload.get('items', []))} item(s)")
    return "\n".join(lines)
