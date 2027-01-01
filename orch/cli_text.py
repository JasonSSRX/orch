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


