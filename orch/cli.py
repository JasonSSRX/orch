import argparse
import json
import sys

from . import __version__
from . import db
from .advisor_ops import (
    advisor_status, check_provider, export_decisions, list_decisions,
)
from .agent_ops import agent_list, agent_probe, agent_smoke, doctor
from .config import ensure_home, load_config, orch_home
from .errors import OrchError
from .inbox_evidence import resolve_reports_dir, validate_allow_file, validate_inbox_arg
from .inbox_ops import collect_inbox, format_inbox_text, sanitize_inbox_payload
from .integration import integrate_group
from .observe_ops import format_watch_event, task_logs, wait_task, watch_task
from .projects import (
    add_project, create_project, list_projects, remove_project, update_project,
)
from .retention import auto_prune_after_submit, prune_tasks
from .retry_ops import retry_task
from .security import redact, redact_obj
from .task_ops import (
    cancel_task, cleanup_task, task_list, task_result, task_status,
)
from .tasks import continue_task, create_group, submit_task


class OrchArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise OrchError("invalid_argument", message, exit_code=2)


def build_parser():
    parser = OrchArgumentParser(
        prog="orch", description="orch multi-agent control layer",
    )
    parser.add_argument("--version", action="version", version=f"orch {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=OrchArgumentParser)

    sub.add_parser("doctor", help="check environment and agents")

    agent = sub.add_parser("agent", help="agent management")
    agent_sub = agent.add_subparsers(
        dest="agent_cmd", required=True, parser_class=OrchArgumentParser,
    )
    agent_sub.add_parser("list")
    probe = agent_sub.add_parser("probe")
    probe.add_argument("agent_id")
    smoke = agent_sub.add_parser("smoke")
    smoke.add_argument("agent_id")

    project = sub.add_parser("project", help="project management")
    project_sub = project.add_subparsers(
        dest="project_cmd", required=True, parser_class=OrchArgumentParser,
    )
    p_add = project_sub.add_parser("add")
    p_add.add_argument("--path", required=True)
    p_add.add_argument("--kind", required=True, choices=["git", "folder"])
    p_add.add_argument("--name")
    p_add.add_argument("--base-ref", dest="base_ref")
    p_add.add_argument("--setup-cmd", dest="setup_cmd")
    p_add.add_argument("--verify-cmd", dest="verify_cmd")
    p_add.add_argument("--default-agent", dest="default_agent")
    p_create = project_sub.add_parser("create")
    p_create.add_argument("--parent", required=True)
    p_create.add_argument("--name", required=True)
    p_create.add_argument("--kind", required=True, choices=["git", "folder"])
    p_create.add_argument("--setup-cmd", dest="setup_cmd")
    p_create.add_argument("--verify-cmd", dest="verify_cmd")
    p_create.add_argument("--default-agent", dest="default_agent")
    p_update = project_sub.add_parser("update")
    p_update.add_argument("project_id")
    p_update.add_argument("--name")
    p_update.add_argument("--base-ref", dest="base_ref")
    p_update.add_argument("--setup-cmd", dest="setup_cmd")
    p_update.add_argument("--verify-cmd", dest="verify_cmd")
    p_update.add_argument("--default-agent", dest="default_agent")
    p_remove = project_sub.add_parser("remove")
    p_remove.add_argument("project_id")
    project_sub.add_parser("list")

    task = sub.add_parser("task", help="task lifecycle")
    task_sub = task.add_subparsers(
        dest="task_cmd", required=True, parser_class=OrchArgumentParser,
    )
    t_group = task_sub.add_parser("group")
    t_group.add_argument("--project", required=True)
    t_group.add_argument("--title", required=True)
    t_group.add_argument("--base-ref", dest="base_ref")
    t_submit = task_sub.add_parser("submit")
    t_submit.add_argument("--project", required=True)
    t_submit.add_argument("--title", required=True)
    t_submit.add_argument("--agent", required=True)
    t_submit.add_argument("--prompt-file", dest="prompt_file", required=True)
    t_submit.add_argument("--task-type", dest="task_type", choices=["edit", "review", "research", "test"])
    t_submit.add_argument("--scope")
    t_submit.add_argument("--permission", choices=["read-only", "workspace-write", "full-access"])
    t_submit.add_argument("--parent-task", dest="parent_task")
    t_submit.add_argument("--base-ref", dest="base_ref")
    t_submit.add_argument("--timeout")
    t_submit.add_argument("--priority", choices=["normal", "high", "low"])
    t_status = task_sub.add_parser("status")
    t_status.add_argument("task_id")
    t_result = task_sub.add_parser("result")
    t_result.add_argument("task_id")
    t_result.add_argument("--full", action="store_true")
    t_list = task_sub.add_parser("list")
    t_list.add_argument("--project")
    t_list.add_argument("--status")
    t_inbox = task_sub.add_parser("inbox")
    t_inbox.add_argument("--project")
    t_inbox.add_argument("--reports-dir", dest="reports_dir")
    t_inbox.add_argument("--allow-file", dest="allow_file", default=None)
    t_inbox.add_argument("--json", action="store_true")
    t_cancel = task_sub.add_parser("cancel")
    t_cancel.add_argument("task_id")
    t_continue = task_sub.add_parser("continue")
    t_continue.add_argument("task_id")
    t_continue.add_argument("--prompt-file", dest="prompt_file", required=True)
    t_continue.add_argument("--timeout")
    t_wait = task_sub.add_parser("wait")
    t_wait.add_argument("task_id")
    t_wait.add_argument("--timeout", default="30m")
    t_watch = task_sub.add_parser("watch")
    t_watch.add_argument("task_id")
    t_watch.add_argument("--interval", default="1s")
    t_watch.add_argument("--timeout", default="30m")
    t_watch.add_argument("--terminal-only", dest="terminal_only", action="store_true")
    t_logs = task_sub.add_parser("logs")
    t_logs.add_argument("task_id")
    t_logs.add_argument("--turn", type=int)
    t_logs.add_argument("--tail", type=int, default=100)
    t_retry = task_sub.add_parser("retry")
    t_retry.add_argument("task_id")
    t_retry.add_argument("--prompt-file", dest="prompt_file")
    t_retry.add_argument("--timeout")
    t_retry.add_argument("--dry-run", dest="dry_run", action="store_true")
    t_integrate = task_sub.add_parser("integrate")
    t_integrate.add_argument("task_id")
    t_integrate_mode = t_integrate.add_mutually_exclusive_group()
    t_integrate_mode.add_argument("--continue", dest="continue_mode", action="store_true")
    t_integrate_mode.add_argument("--reset", dest="reset", action="store_true")
    t_cleanup = task_sub.add_parser("cleanup")
    t_cleanup.add_argument("task_id")
    t_prune = task_sub.add_parser("prune")
    t_prune.add_argument("--project")
    t_prune.add_argument("--older-than", dest="older_than")
    t_prune.add_argument("--keep-latest", dest="keep_latest", type=int)
    t_prune.add_argument("--apply", action="store_true")

    advisor = sub.add_parser("advisor", help="advisor decisions")
    advisor_sub = advisor.add_subparsers(
        dest="advisor_cmd", required=True, parser_class=OrchArgumentParser,
    )
    advisor_sub.add_parser("status")
    a_list = advisor_sub.add_parser("list")
    a_list.add_argument("--task", dest="task_id")
    a_check = advisor_sub.add_parser("check")
    a_check.add_argument("--provider", required=True)
    a_export = advisor_sub.add_parser("export")
    a_export.add_argument("--out", required=True)
    a_export.add_argument("--since")

    worker = sub.add_parser("_worker", help=argparse.SUPPRESS)
    worker.add_argument("task_id")
    worker.add_argument("turn_id")
    return parser


def _print_project(project):
    print(f"id={project['id']} name={project['name']} kind={project['kind']} path={project['path']}")
    print(f"  base_ref={project['base_ref']} default_agent={project['default_agent']}")


def print_text(args, payload):
    if args.cmd == "doctor":
        for name, check in payload["checks"].items():
            print(f"{name}: {'OK' if check['ok'] else 'FAIL'} {check.get('detail', '')}")
        for agent in payload["agents"]:
            print(
                f"agent {agent['id']}: enabled={agent['enabled']} "
                f"available={agent['available']} version={agent.get('version')}"
            )
        adv = payload["advisor"]
        print(f"advisor: provider={adv['provider']} mode={adv['mode']} fallbacks={adv['fallback_count']}")
    elif args.cmd == "agent":
        if args.agent_cmd == "list":
            for agent in payload["agents"]:
                print(
                    f"{agent['id']}\t{agent['kind']}\tenabled={agent['enabled']}\t"
                    f"{','.join(agent['capabilities'])}"
                )
        else:
            for key in ("agent_id", "id", "ok", "available", "version", "exit_code",
                        "final_message", "session_id", "duration_ms", "artifacts_dir", "error"):
                if key in payload:
                    print(f"{key}: {payload[key]}")
    elif args.cmd == "project":
        if args.project_cmd == "list":
            for project in payload["projects"]:
                _print_project(project)
        elif args.project_cmd == "remove":
            print(f"removed project={payload['id']} name={payload['name']}")
        else:
            _print_project(payload["project"])
    elif args.cmd == "task":
        sub = args.task_cmd
        if sub == "list":
            for item in payload["tasks"]:
                print(f"{item['id']}\t{item['kind']}\t{item['status']}\t{item['title']}")
        elif sub == "status":
            print(
                f"{payload['id']} kind={payload['kind']} status={payload['status']} "
                f"agent={payload['agent_id']} error={payload['error_code']}"
            )
            if payload.get("branch"):
                print(f"  branch={payload['branch']} worktree={payload['worktree_path']}")
            if payload.get("conflict_files"):
                print(f"  conflict_files={payload['conflict_files']}")
            if any(key in payload for key in ("elapsed_sec", "heartbeat_at", "heartbeat_age_sec")):
                print(
                    f"  elapsed_sec={payload.get('elapsed_sec')} "
                    f"heartbeat_at={payload.get('heartbeat_at')} "
                    f"heartbeat_age_sec={payload.get('heartbeat_age_sec')}"
                )
            for child in payload.get("children") or []:
                print(f"  child {child['id']} status={child['status']}")
        elif sub in ("result", "wait"):
            print(f"task={payload['task_id']} status={payload['status']} error={payload.get('error_code')}")
            if payload.get("final_message"):
                print(payload["final_message"])
            for key in ("changed_files", "diff_stat", "result_path", "diff_path", "artifacts_dir",
                        "advisor_decision_id", "agent_session_id"):
                value = payload.get(key)
                if value not in (None, "", []):
                    print(f"{key}: {value}")
        elif sub == "logs":
            for key in ("events", "stderr", "result"):
                print(f"[{key}]")
                if payload.get(key):
                    print(payload[key])
        elif sub in ("submit", "continue"):
            print(
                f"task={payload['task_id']} turn={payload['turn_id']} "
                f"status={payload['status']} worker_pid={payload.get('worker_pid')}"
            )
        elif sub == "retry":
            if payload.get("dry_run"):
                print(
                    f"task={payload.get('task_id')} dry_run=True "
                    f"status={payload.get('status')} retryable={payload.get('retryable')}"
                )
                agent = payload.get("agent") or {}
                print(
                    f"agent={agent.get('agent_id')} config_ok={agent.get('config_ok')} "
                    f"error={agent.get('error_code')}"
                )
                if agent.get("warnings"):
                    print(f"warnings={','.join(str(item) for item in agent['warnings'])}")
                prompt = payload.get("prompt") or {}
                print(
                    f"prompt source={prompt.get('source')} reused={prompt.get('reused')} "
                    f"sha256={prompt.get('sha256')} error={prompt.get('error_code')}"
                )
                for blocker in payload.get("blockers") or []:
                    print(f"blocker: {blocker.get('code')} — {blocker.get('message')}")
            else:
                print(
                    f"task={payload.get('task_id')} turn={payload.get('turn_id')} "
                    f"status={payload.get('status')} worker_pid={payload.get('worker_pid')}"
                )
        elif sub == "group":
            print(f"group={payload['group_id']} status={payload['status']} base_ref={payload['base_ref']}")
        elif sub == "integrate":
            print(
                f"group={payload['group_id']} status={payload['status']} "
                f"verify_status={payload.get('verify_status')} conflicts={payload.get('conflict_files')}"
            )
        elif sub == "prune":
            print(
                f"dry_run={payload['dry_run']} candidates={len(payload['candidates'])} "
                f"cleaned={len(payload['cleaned'])} failed={len(payload['failed'])}"
            )
            for item in payload["candidates"]:
                print(
                    f"{item['task_id']}\t{item['kind']}\t{item['status']}\t"
                    f"{item['updated_at']}\t{item.get('worktree_path')}"
                )
            for item in payload["failed"]:
                print(
                    f"failed\t{item['task_id']}\t{item['error_code']}\t{item['message']}"
                )
        else:
            for key, value in payload.items():
                if key != "ok":
                    print(f"{key}: {value}")
    elif args.cmd == "advisor":
        if args.advisor_cmd == "status":
            print(f"config: {payload['config']}")
            print(
                f"effective_provider={payload['effective_provider']} "
                f"effective_model_version={payload['effective_model_version']} "
                f"decisions_total={payload['decisions_total']} fallback_count={payload['fallback_count']}"
            )
        elif args.advisor_cmd == "list":
            for row in payload["decisions"]:
                print(
                    f"{row['id']}\ttask={row['task_id']}\tattempt={row['attempt']}\t"
                    f"provider={row['provider_id']}->{row['effective_provider_id']}\t"
                    f"status={row['advice_status']}\tfallback={int(row['fallback_used'])}\tmode={row['mode']}"
                )
        elif args.advisor_cmd == "check":
            print(f"provider={payload['provider']} ok={payload['ok']} error={payload.get('error')}")
            for check in payload.get("checks", []):
                print(f"  {check['name']}: {'OK' if check['ok'] else 'FAIL'} {check.get('detail', '')}")
        elif args.advisor_cmd == "export":
            print(f"out={payload['out']} rows={payload['rows']}")


def emit(payload, json_mode, args):
    payload = redact_obj(payload)
    if json_mode:
        print(redact(json.dumps(payload, ensure_ascii=False)))
    else:
        print_text(args, payload)


def _run_inbox(args, json_mode):
    try:
        allow_file = validate_allow_file(args.allow_file)
        validate_inbox_arg(args.project, "--project")
        validate_inbox_arg(args.reports_dir, "--reports-dir")
        try:
            home = orch_home()
        except (OSError, RuntimeError, ValueError) as exc:
            raise OrchError("inbox_read_failed", f"cannot resolve ORCH_HOME: {exc}") from exc
        try:
            cfg = load_config(home)
        except OrchError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise OrchError("inbox_read_failed", f"cannot read configuration: {exc}") from exc
        home_abs = home.expanduser().resolve(strict=False)
        reports_dir = resolve_reports_dir(args.reports_dir)
        payload = collect_inbox(
            home_abs, cfg, project=args.project, reports_dir=reports_dir, allow_file=allow_file,
        )
        payload = sanitize_inbox_payload(payload)
        if json_mode:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(format_inbox_text(payload))
        return 0
    except OrchError:
        raise
    except Exception as exc:
        raise OrchError("inbox_read_failed", f"failed to read inbox: {exc}") from exc


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in raw
    argv = [item for item in raw if item != "--json"]
    if argv and argv[0] in ("--version", "-V"):
        print(f"orch {__version__}")
        return 0
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.cmd == "_worker":
            from .worker import worker_main
            return worker_main(args.task_id, args.turn_id)
        if args.cmd == "task" and args.task_cmd == "inbox":
            return _run_inbox(args, json_mode)
        home = ensure_home()
        cfg = load_config(home)
        conn = db.connect(home)
        skip_reconcile = args.cmd == "task" and (
            args.task_cmd == "watch" or (args.task_cmd == "retry" and args.dry_run)
        )
        if not skip_reconcile:
            try:
                from .orphan_ops import reconcile_orphans
                reconcile_orphans(conn, home)
            except Exception:
                pass
        exit_code = 0
        try:
            if args.cmd == "doctor":
                payload = doctor(cfg, home)
                exit_code = 0 if payload.get("ok") else 1
            elif args.cmd == "agent":
                if args.agent_cmd == "list":
                    payload = agent_list(cfg, home)
                elif args.agent_cmd == "probe":
                    payload = agent_probe(cfg, home, args.agent_id)
                    exit_code = 0 if payload["available"] else 1
                else:
                    payload = agent_smoke(cfg, home, args.agent_id)
                    exit_code = 0 if payload["ok"] else 1
                payload.setdefault("ok", True)
            elif args.cmd == "project":
                if args.project_cmd == "add":
                    payload = add_project(conn, home, args)
                elif args.project_cmd == "create":
                    payload = create_project(conn, home, args)
                elif args.project_cmd == "update":
                    payload = update_project(conn, home, args)
                elif args.project_cmd == "remove":
                    payload = remove_project(conn, args.project_id)
                else:
                    payload = list_projects(conn)
                payload["ok"] = True
            elif args.cmd == "task":
                sub = args.task_cmd
                if sub == "group":
                    payload = create_group(conn, cfg, home, args)
                elif sub == "submit":
                    payload = submit_task(conn, cfg, home, args)
                    try:
                        pruned = auto_prune_after_submit(conn, cfg, home)
                        if pruned is not None:
                            payload["pruned"] = pruned
                    except Exception as exc:
                        payload["prune_error"] = redact(str(exc))
                elif sub == "status":
                    payload = task_status(conn, cfg, home, args.task_id)
                elif sub == "result":
                    payload = task_result(conn, cfg, home, args.task_id, full=args.full)
                elif sub == "list":
                    payload = task_list(conn, project_id=args.project, status=args.status)
                elif sub == "cancel":
                    payload = cancel_task(conn, cfg, home, args.task_id)
                elif sub == "continue":
                    payload = continue_task(conn, cfg, home, args)
                elif sub == "wait":
                    payload = wait_task(conn, cfg, home, args.task_id, args.timeout)
                elif sub == "watch":
                    for event in watch_task(
                        conn, cfg, home, args.task_id, args.interval, args.timeout, args.terminal_only,
                    ):
                        print(format_watch_event(event, json_mode), flush=True)
                    return 0
                elif sub == "logs":
                    payload = task_logs(
                        conn, cfg, home, args.task_id, turn_no=args.turn, tail=args.tail,
                    )
                elif sub == "retry":
                    payload = retry_task(conn, cfg, home, args)
                elif sub == "integrate":
                    mode = "reset" if args.reset else (
                        "continue" if args.continue_mode else "auto"
                    )
                    payload = integrate_group(conn, cfg, home, args.task_id, mode=mode)
                elif sub == "prune":
                    payload = prune_tasks(
                        conn, cfg, home, apply=args.apply, project_id=args.project,
                        older_than=args.older_than, keep_latest=args.keep_latest,
                    )
                else:
                    payload = cleanup_task(conn, cfg, home, args.task_id)
                payload.setdefault("ok", True)
            else:
                if args.advisor_cmd == "status":
                    payload = advisor_status(conn, cfg, home)
                elif args.advisor_cmd == "list":
                    payload = list_decisions(conn, task_id=args.task_id)
                elif args.advisor_cmd == "check":
                    payload = check_provider(cfg, home, args.provider)
                    exit_code = 0 if payload["ok"] else 1
                else:
                    payload = export_decisions(conn, home, args.out, since=args.since)
                payload.setdefault("ok", True)
        finally:
            conn.close()
        emit(payload, json_mode, args)
        return exit_code
    except OrchError as exc:
        if json_mode:
            print(redact(json.dumps(exc.to_dict(), ensure_ascii=False)))
        else:
            print(f"ERROR [{exc.code}]: {redact(exc.message)}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        error = OrchError("internal_error", f"{type(exc).__name__}: {exc}")
        if json_mode:
            print(redact(json.dumps(error.to_dict(), ensure_ascii=False)))
        else:
            print(f"ERROR [internal_error]: {redact(str(exc))}", file=sys.stderr)
        return 1
