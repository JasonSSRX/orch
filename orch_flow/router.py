"""Rule based agent routing with optional capacity-aware dispatch."""

from __future__ import annotations

import os
from pathlib import Path
import tomllib
from typing import Any

from .common import FlowError, report_directory, run_orch, timestamp, write_json


KINDS = ("implement", "review", "deep-review", "data-review")
DEFAULT_ROUTING = Path(__file__).resolve().parents[1] / "routing.toml"
DEFAULT_LIMITS = {
    "global": 3,
    "default_agent_concurrency": 1,
    "codex": 3,
    "trae": 1,
    "opencode": 1,
    "dsh": 1,
    "mock": 3,
}


def _load_routing(path: Path) -> tuple[dict[str, str], dict[str, list[str]], bool]:
    try:
        with path.open("rb") as stream:
            value = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise FlowError(f"无法读取路由文件: {type(exc).__name__}", 2) from exc
    if type(value.get("version")) is not int or value.get("version") != 1:
        raise FlowError("路由文件 version 必须为 1", 2)
    routes = value.get("routes")
    if not isinstance(routes, dict) or any(
        not isinstance(routes.get(kind), str) or not routes[kind].strip() for kind in KINDS
    ):
        raise FlowError("路由文件 [routes] 必须包含四种 kind 的非空 agent", 2)
    fallbacks = value.get("fallbacks", {})
    if not isinstance(fallbacks, dict):
        raise FlowError("路由文件 [fallbacks] 必须是表", 2)
    normalized: dict[str, list[str]] = {}
    for kind in KINDS:
        items = fallbacks.get(kind, [])
        if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
            raise FlowError(f"路由文件 fallbacks.{kind} 必须是字符串列表", 2)
        normalized[kind] = list(dict.fromkeys(item.strip() for item in items))
    capacity = value.get("capacity")
    if capacity is None:
        enabled = False
    else:
        if not isinstance(capacity, dict) or set(capacity) != {"enabled"} or type(capacity.get("enabled")) is not bool:
            raise FlowError("路由文件 [capacity] 只允许 bool 类型的 enabled", 2)
        enabled = capacity["enabled"]
    return {kind: routes[kind].strip() for kind in KINDS}, normalized, enabled


def _load_routes(path: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Compatibility loader retained for callers that only need routes."""
    routes, fallbacks, _ = _load_routing(path)
    return routes, fallbacks


def _kind_permission(kind: str, permission: str) -> bool:
    return permission == ("workspace-write" if kind == "implement" else "read-only")


def _agents(payload: Any) -> list[dict[str, Any]]:
    value = payload.get("agents") if isinstance(payload, dict) else None
    if not isinstance(value, list):
        raise FlowError("orch agent list JSON 缺少 agents 列表", 1)
    return [item for item in value if isinstance(item, dict)]


def _orch_home() -> Path:
    raw = os.environ.get("ORCH_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local).expanduser() / "orch-data"
    return Path.home() / ".orch-data"


def _load_limits() -> dict[str, int]:
    path = _orch_home() / "config.toml"
    try:
        with path.open("rb") as stream:
            value = tomllib.load(stream)
    except FileNotFoundError:
        return dict(DEFAULT_LIMITS)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise FlowError(f"容量配置不可用: {type(exc).__name__}", 1) from exc
    limits = value.get("limits", None)
    if limits is None:
        return dict(DEFAULT_LIMITS)
    if not isinstance(limits, dict):
        raise FlowError("容量配置 limits 必须是表", 1)
    merged = dict(DEFAULT_LIMITS)
    for key, item in limits.items():
        if type(item) is not int or item < 1:
            raise FlowError("容量配置 limits 值必须是 >= 1 的整数", 1)
        merged[key] = item
    return merged


def _task_snapshot(status: str) -> list[dict[str, Any]]:
    try:
        payload = run_orch(["task", "list", "--status", status, "--json"])
    except Exception as exc:
        raise FlowError(f"容量任务列表不可用: {_safe_error(exc)}", 1) from exc
    tasks = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(tasks, list):
        raise FlowError(f"容量任务列表 {status} 响应缺少 tasks 列表", 1)
    for item in tasks:
        if not isinstance(item, dict) or not isinstance(item.get("agent_id"), str) or not item["agent_id"].strip():
            raise FlowError(f"容量任务列表 {status} 含非法任务条目", 1)
    return tasks


def _capacity_data(candidates: list[str]) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, Any]]:
    limits = _load_limits()
    running_tasks = _task_snapshot("running")
    queued_tasks = _task_snapshot("queued")
    running: dict[str, int] = {}
    queued: dict[str, int] = {}
    for item in running_tasks:
        agent = item["agent_id"]
        running[agent] = running.get(agent, 0) + 1
    for item in queued_tasks:
        agent = item["agent_id"]
        queued[agent] = queued.get(agent, 0) + 1
    global_limit = limits.get("global", 3)
    summary: dict[str, Any] = {
        "policy": "least_pressure",
        "global_running": len(running_tasks),
        "global_queued": len(queued_tasks),
        "global_limit": global_limit,
        "global_full": len(running_tasks) >= global_limit,
        "candidate_count": len(candidates),
        "selected": None,
    }
    return limits, running, queued, summary


def _metrics(agent: str, limits: dict[str, int], running: dict[str, int], queued: dict[str, int]) -> dict[str, Any]:
    limit = limits.get(agent, limits.get("default_agent_concurrency", 1))
    active = running.get(agent, 0)
    waiting = queued.get(agent, 0)
    return {
        "running": active,
        "queued": waiting,
        "limit": limit,
        "free_slots": max(limit - active, 0),
        "full": active >= limit,
        "pressure": max(0, active + waiting - limit),
    }


def _select_disabled(candidates: list[str], permission: str) -> tuple[str | None, list[dict[str, str]]]:
    capability = "workspace_write" if permission == "workspace-write" else "read_only"
    try:
        agents = _agents(run_orch(["agent", "list", "--json"]))
    except Exception as exc:
        raise FlowError(_safe_error(exc), 1) from exc
    attempts: list[dict[str, str]] = []
    for agent_id in candidates:
        item = next((entry for entry in agents if entry.get("id") == agent_id), None)
        if not item or item.get("enabled") is not True:
            attempts.append({"agent": agent_id, "reason": "missing_or_disabled"})
            continue
        capabilities = item.get("capabilities")
        if not isinstance(capabilities, list) or capability not in capabilities:
            attempts.append({"agent": agent_id, "reason": "capability_mismatch"})
            continue
        try:
            probe = run_orch(["agent", "probe", agent_id, "--json"])
            if isinstance(probe, dict) and probe.get("available") is True and probe.get("ok", True) is True and not probe.get("error"):
                attempts.append({"agent": agent_id, "reason": "available"})
                return agent_id, attempts
            reason = _safe_error(probe.get("error") or "unavailable") if isinstance(probe, dict) else "invalid_probe_json"
        except Exception as exc:
            reason = _safe_error(exc)
        attempts.append({"agent": agent_id, "reason": _safe_error(reason)})
    return None, attempts


def _select(candidates: list[str], permission: str) -> tuple[str | None, list[dict[str, str]]]:
    """Compatibility selector for callers using the pre-capacity helper."""
    return _select_disabled(candidates, permission)


def _select_capacity(
    candidates: list[str], permission: str, limits: dict[str, int], running: dict[str, int], queued: dict[str, int], summary: dict[str, Any],
) -> tuple[str | None, list[dict[str, Any]]]:
    capability = "workspace_write" if permission == "workspace-write" else "read_only"
    try:
        agents = _agents(run_orch(["agent", "list", "--json"]))
    except Exception as exc:
        raise FlowError(_safe_error(exc), 1) from exc
    attempts: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    for route_index, agent_id in enumerate(candidates):
        metric = _metrics(agent_id, limits, running, queued)
        item: dict[str, Any] = {"agent": agent_id, "route_index": route_index, "decision": "skipped", "reason": "", "capacity": metric}
        configured = next((entry for entry in agents if entry.get("id") == agent_id), None)
        if not configured or configured.get("enabled") is not True:
            item["reason"] = "missing_or_disabled"
        elif not isinstance(configured.get("capabilities"), list) or capability not in configured["capabilities"]:
            item["reason"] = "capability_mismatch"
        else:
            try:
                probe = run_orch(["agent", "probe", agent_id, "--json"])
                available = isinstance(probe, dict) and probe.get("available") is True and probe.get("ok", True) is True and not probe.get("error")
                if available:
                    item["reason"] = "available"
                    eligible.append(item)
                else:
                    item["reason"] = _safe_error(probe.get("error") or "unavailable") if isinstance(probe, dict) else "invalid_probe_json"
            except Exception as exc:
                item["reason"] = _safe_error(exc)
        attempts.append(item)
    if eligible:
        selected_item = min(eligible, key=lambda entry: (1 if entry["capacity"]["full"] else 0, entry["capacity"]["pressure"], entry["route_index"]))
        selected = selected_item["agent"]
        chosen_key = (selected_item["capacity"]["full"], selected_item["capacity"]["pressure"])
        for item in eligible:
            if item is selected_item:
                item["decision"] = "selected"
                item["reason"] = "selected_least_pressure"
            else:
                item["decision"] = "not_selected"
                key = (item["capacity"]["full"], item["capacity"]["pressure"])
                item["reason"] = "not_selected_busier" if key > chosen_key else "not_selected_route_priority"
        summary["selected"] = {"agent": selected, "route_index": selected_item["route_index"], **selected_item["capacity"]}
        return selected, attempts
    return None, attempts


def _task_id(payload: Any) -> str | None:
    value = payload
    for _ in range(4):
        if not isinstance(value, dict):
            return None
        found = value.get("task_id") or value.get("id")
        if found:
            return str(found)
        nested = next((value.get(name) for name in ("task", "data", "result") if isinstance(value.get(name), dict)), None)
        if nested is None:
            break
        value = nested
    return None


def _safe_error(value: Any) -> str:
    text = str(value or "")
    for key in ("ORCH_HOME", "LOCALAPPDATA", "ORCH_CMD", "ORCH_FLOW_ROUTING", "ORCH_FLOW_DIR", "ORCH_FLOW_ACCEPT_DIR"):
        secret = os.environ.get(key)
        if secret:
            text = text.replace(secret, "<redacted>")
    return text[:300]


def _agent_list_error(value: Any) -> str:
    detail = _safe_error(value)
    while detail.startswith("agent_list_failed:"):
        detail = detail[len("agent_list_failed:"):].lstrip()
    return _safe_error(f"agent_list_failed: {detail}")


def _base_output(args: Any, *, explicit: bool, route: str | None, routing_path: str | None, policy: str, attempts: list[Any] | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "agent": args.agent if explicit else None,
        "routing_source": "explicit" if explicit else "route",
        "route": route,
        "permission": args.permission,
        "task_type": args.task_type or ("review" if (args.kind and args.kind != "implement") or (not args.kind and args.permission == "read-only") else "edit"),
        "task_id": None,
        "dry_run": args.dry_run,
        "routing_file": routing_path,
        "attempts": [] if attempts is None else attempts,
        "warnings": [],
        "capacity_policy": policy,
        "capacity": None,
    }


def _run_dispatch(args: Any) -> tuple[int, dict[str, Any]]:
    explicit = args.agent is not None and args.agent != "auto"
    policy = "bypass" if explicit else "not_evaluated"
    routing_path: str | None = None
    route: str | None = None
    prompt = Path(args.prompt_file).expanduser()
    try:
        if not prompt.is_file():
            raise FlowError("prompt 文件不存在或不是文件", 2)
        try:
            if not prompt.read_bytes().strip():
                raise FlowError("prompt 文件不能为空", 2)
        except (OSError, UnicodeError) as exc:
            raise FlowError("无法读取 prompt 文件", 2) from exc
        prompt = prompt.resolve()
        if args.agent is not None and not args.agent:
            raise FlowError("--agent 不能为空", 2)
        task_type = args.task_type or ("review" if (args.kind and args.kind != "implement") or (not args.kind and args.permission == "read-only") else "edit")
        selected: str | None = args.agent if explicit else None
        attempts: list[Any] = []
        summary: dict[str, Any] | None = None
        if not explicit:
            kind = args.kind or ("implement" if args.permission == "workspace-write" else "review")
            if not _kind_permission(kind, args.permission):
                raise FlowError(f"kind {kind} 与 permission {args.permission} 不匹配", 2)
            routing_path = str(Path(args.routing_file or os.environ.get("ORCH_FLOW_ROUTING") or DEFAULT_ROUTING).expanduser().resolve())
            routes, fallbacks, enabled = _load_routing(Path(routing_path))
            route = kind
            policy = "least_pressure" if enabled else "disabled"
            candidates = list(dict.fromkeys([routes[kind], *fallbacks.get(kind, [])]))
            if enabled:
                try:
                    limits, running, queued, summary = _capacity_data(candidates)
                except Exception as exc:
                    output = _base_output(args, explicit=False, route=route, routing_path=routing_path, policy="least_pressure")
                    output.update({"reason": "capacity_unavailable", "error": _safe_error(exc)})
                    _save_report(output, args.report_dir)
                    return 1, output
                try:
                    selected, attempts = _select_capacity(candidates, args.permission, limits, running, queued, summary)
                except FlowError as exc:
                    output = _base_output(args, explicit=False, route=route, routing_path=routing_path, policy="least_pressure")
                    output.update({"reason": "agent_list_failed", "error": _agent_list_error(exc), "capacity": summary})
                    if summary["global_full"]:
                        output["warnings"].append("global_concurrency_full")
                    _save_report(output, args.report_dir)
                    return 1, output
                if selected is None:
                    output = _base_output(args, explicit=False, route=route, routing_path=routing_path, policy=policy, attempts=attempts)
                    output.update({"reason": "all_candidates_unavailable", "error": "所有候选 agent 均不可用", "capacity": summary})
                    if summary["global_full"]:
                        output["warnings"].append("global_concurrency_full")
                    _save_report(output, args.report_dir)
                    return 1, output
            else:
                try:
                    selected, attempts = _select_disabled(candidates, args.permission)
                except FlowError as exc:
                    output = _base_output(args, explicit=False, route=route, routing_path=routing_path, policy=policy)
                    output.update({"reason": "agent_list_failed", "error": _agent_list_error(exc)})
                    _save_report(output, args.report_dir)
                    return 1, output
                if selected is None:
                    output = _base_output(args, explicit=False, route=route, routing_path=routing_path, policy=policy, attempts=attempts)
                    output.update({"reason": "all_candidates_unavailable", "error": "所有候选 agent 均不可用"})
                    _save_report(output, args.report_dir)
                    return 1, output
        output = _base_output(args, explicit=explicit, route=route, routing_path=routing_path, policy=policy, attempts=attempts)
        output.update({"ok": True, "agent": selected, "reason": "explicit_agent" if explicit else "route_selected"})
        if not explicit and policy == "least_pressure":
            output["capacity"] = summary
            if summary and summary["global_full"]:
                output["warnings"].append("global_concurrency_full")
        if not args.dry_run:
            command = ["task", "submit", "--project", args.project, "--title", args.title, "--agent", str(selected), "--task-type", task_type, "--permission", args.permission, "--prompt-file", str(prompt), "--timeout", str(args.timeout), "--priority", args.priority]
            for flag, value in (("--scope", args.scope), ("--base-ref", args.base_ref), ("--parent-task", args.parent_task)):
                if value is not None:
                    command.extend((flag, value))
            command.append("--json")
            try:
                result = run_orch(command)
                output["task_id"] = _task_id(result)
                if output["task_id"] is None:
                    output["warnings"].append("orch submit 未返回 task_id")
            except Exception as exc:
                output.update({"ok": False, "error": _safe_error(exc), "reason": "submit_failed"})
                _save_report(output, args.report_dir)
                return 1, output
        _save_report(output, args.report_dir)
        return 0, output
    except Exception as exc:
        output = _base_output(args, explicit=explicit, route=route, routing_path=routing_path, policy=policy)
        output["error"] = _safe_error(exc)
        output["reason"] = "validation_or_routing_failed"
        _save_report(output, args.report_dir)
        return exc.code if isinstance(exc, FlowError) else 2, output


def run_dispatch(args: Any) -> tuple[int, dict[str, Any]]:
    return _run_dispatch(args)


def _save_report(output: dict[str, Any], report_dir: str | None) -> None:
    output.setdefault("warnings", [])
    output.setdefault("attempts", [])
    output.setdefault("capacity_policy", "not_evaluated")
    output.setdefault("capacity", None)
    output["error"] = _safe_error(output["error"]) if output.get("error") is not None else None
    try:
        path = report_directory(report_dir) / f"dispatch_{timestamp()}.json"
        output["report_path"] = str(path)
        write_json(path, output)
    except OSError as exc:
        output.setdefault("warnings", []).append(f"无法写 dispatch 报告: {type(exc).__name__}")
