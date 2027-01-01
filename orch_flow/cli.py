"""Argument parsing and concise terminal output for orch-flow."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from .common import FlowError, compact_json
from .land import run_land
from .precheck import run_precheck
from .review import run_review
from .router import run_dispatch


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是正整数") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("必须是正整数")
    return number


def _common_report(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--report-dir", help="报告目录")
    parser.add_argument("--json", action="store_true", help="只输出单行 JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orch-flow", description="orch 外部自动化预检、只读审查、任务 dispatch 与 land")
    commands = parser.add_subparsers(dest="command")
    pre = commands.add_parser("precheck", help="验收预检")
    pre.add_argument("task_id")
    pre.add_argument("--allow", action="append", default=[])
    pre.add_argument("--allow-file", action="append", default=[])
    pre.add_argument("--no-gate", action="store_true")
    pre.add_argument("--no-scope-check", action="store_true")
    pre.add_argument("--gate-timeout", type=_positive_int, default=1800)
    _common_report(pre)
    review = commands.add_parser("review", help="提交只读独立审查")
    review.add_argument("task_id")
    review.add_argument("--agent", default="opencode")
    review.add_argument("--allow", action="append", default=[])
    review.add_argument("--allow-file", action="append", default=[])
    review.add_argument("--plan")
    review.add_argument("--spec")
    review.add_argument("--timeout", type=_positive_int, default=600)
    review.add_argument("--wait-timeout", type=_positive_int, default=720)
    review.add_argument("--no-wait", action="store_true")
    review.add_argument("--keep-worktree", action="store_true")
    _common_report(review)
    land = commands.add_parser("land", help="预检并显式收尾任务")
    land.add_argument("task_id")
    land.add_argument("--allow", action="append", default=[])
    land.add_argument("--allow-file", action="append", default=[])
    land.add_argument("--no-scope-check", action="store_true")
    land.add_argument("--review-report")
    land.add_argument("--precheck-report")
    land.add_argument("--accept-dir")
    land.add_argument("--plan")
    land.add_argument("--gate-timeout", type=_positive_int, default=1800)
    land.add_argument("--apply", action="store_true")
    _common_report(land)
    dispatch = commands.add_parser("dispatch", help="按规则路由并提交任务")
    dispatch.add_argument("--project", required=True)
    dispatch.add_argument("--title", required=True)
    dispatch.add_argument("--permission", required=True, choices=("read-only", "workspace-write"))
    dispatch.add_argument("--prompt-file", required=True)
    dispatch.add_argument("--kind", choices=("implement", "review", "deep-review", "data-review"))
    dispatch.add_argument("--agent")
    dispatch.add_argument("--task-type", choices=("edit", "review", "research", "test"))
    dispatch.add_argument("--timeout", type=_positive_int, default=1800)
    dispatch.add_argument("--priority", choices=("normal", "high", "low"), default="normal")
    dispatch.add_argument("--scope")
    dispatch.add_argument("--base-ref")
    dispatch.add_argument("--parent-task")
    dispatch.add_argument("--routing-file")
    dispatch.add_argument("--dry-run", action="store_true")
    _common_report(dispatch)
    return parser


def _print_human(command: str, code: int, output: dict[str, Any]) -> None:
    if command == "dispatch":
        print(f"dispatch: {'PASS' if output.get('ok') else 'FAIL'}")
        print(f"agent: {output.get('agent') or '未选择'} ({output.get('routing_source', '')})")
        print(f"task: {output.get('task_id') or '未提交'}")
        print(f"report: {output.get('report_path', '')}")
        warnings = output.get("warnings") or []
        if warnings:
            for warning in warnings:
                print(f"warning: {warning}")
        else:
            print("warnings: 无")
        if output.get("capacity"):
            capacity = output["capacity"]
            print(f"capacity: {capacity.get('policy', '')} global={capacity.get('global_running', 0)}/{capacity.get('global_limit', 0)}")
        if output.get("attempts"):
            for attempt in output["attempts"]:
                line = f"attempt: {attempt.get('agent', '')} — {attempt.get('reason', '')}"
                if "decision" in attempt and attempt.get("decision") is not None:
                    line += f" decision={attempt['decision']}"
                metric = attempt.get("capacity")
                if isinstance(metric, dict):
                    line += (f" [running={metric.get('running', 0)} queued={metric.get('queued', 0)} "
                             f"limit={metric.get('limit', 0)} full={str(bool(metric.get('full'))).lower()} "
                             f"pressure={metric.get('pressure', 0)}]")
                print(line)
    elif command == "precheck":
        print(f"precheck: {'PASS' if output.get('ok') else 'FAIL'}")
        print(f"task: {output.get('task_id', '')}")
        print(f"report: {output.get('report_path', '')}")
        gate = output.get("gate") or {}
        gate_status = gate.get("status", output.get("gate_status", ""))
        gate_sec = gate.get("gate_sec", 0)
        reused = " reused" if gate.get("reused") is True else ""
        print(f"gate: {gate_status} ({gate_sec}s{reused})")
        for line in (output.get("gate_tail") or [])[:12]:
            print(str(line))
        if output.get("failures"):
            print("failures: " + "; ".join(str(item.get("check", item)) for item in output["failures"][:6]))
        if output.get("warnings"):
            print("warnings: " + "; ".join(str(item) for item in output["warnings"][:4]))
    elif command == "land":
        print(f"land: {'PASS' if output.get('ok') else 'FAIL'}")
        print(f"task: {output.get('task_id', '')}")
        print(f"applied: {str(bool(output.get('applied'))).lower()}")
        print(f"merge: {output.get('old_head') or '未检查'} -> {output.get('target_commit') or '未检查'}")
        gate = output.get("main_gate") or {}
        if gate.get("status"):
            reused = " (reused)" if gate.get("reused") is True else ""
            print(f"main gate: {gate['status']}{reused}")
        if output.get("accept_path"):
            print(f"accept: {output['accept_path']}")
        if output.get("report_path"):
            print(f"report: {output['report_path']}")
        for warning in output.get("warnings") or []:
            print(f"warning: {warning}")
        if output.get("error"):
            print(f"error: {output['error']}", file=sys.stderr)
    else:
        print(f"verdict: {output.get('verdict', '')}")
        print(f"summary: {output.get('summary', '')}")
        print(f"blockers: {output.get('blockers', '')}")
        print(f"review_task_id: {output.get('review_task_id', '')}")
        print(f"report: {output.get('report_path') or '未生成（--no-wait）'}")
        print(f"prompt: {output.get('prompt_path', '')}")
        if output.get("warning"):
            print(f"warning: {output['warning']}")
        if output.get("warnings"):
            for warning in output["warnings"]:
                print(f"warning: {warning}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (OSError, ValueError):
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    try:
        if args.command == "precheck":
            code, output = run_precheck(args)
        elif args.command == "review":
            code, output = run_review(args)
        elif args.command == "land":
            code, output = run_land(args)
        else:
            code, output = run_dispatch(args)
    except FlowError as exc:
        output = {"ok": False, "error": str(exc)}
        code = exc.code
    except Exception as exc:  # keep CLI output concise for unexpected integration errors
        output = {"ok": False, "error": str(exc)}
        code = 2
    if getattr(args, "json", False):
        print(compact_json(output))
    else:
        if output.get("error"):
            if args.command == "land":
                _print_human(args.command, code, output)
            else:
                print(f"orch-flow: {output['error']}", file=sys.stderr)
                if args.command == "dispatch":
                    _print_human(args.command, code, output)
        else:
            _print_human(args.command, code, output)
    return code
