import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from . import db, git_ops
from .adapters import create_adapter
from .adapters.base import safe_session_id
from .config import OUTPUT_DEFAULTS, ensure_home, load_agent, load_config
from .errors import OrchError
from .process import (
    assign_pid_to_job, close_job_handle, close_process_handles, create_anonymous_job,
    create_job_for_current_process, process_start_token, terminate_owned, worker_job_name,
)
from .readonly_ops import finalize_readonly, is_readonly, isolation_mode
from .scheduling import pick_claim_candidate
from .security import agent_env, redact
from .task_ops import owns_turn, reconcile_dead_workers
from .util import append_text_safe, now_iso, write_text
from .util import run_git as _util_run_git
from .worker_helpers import (
    StreamLogPump, fail_worker_error, run_setup as _run_setup,
    collect_invalid_session_values, sanitize_session_lines, sanitize_session_text,
    sanitize_session_value,
)
from .worker_meta import early_failure_meta, ownership_lost_meta, write_meta
run_git = _util_run_git


def _try_claim(conn, cfg, task_id, turn_id):
    conn.execute("BEGIN IMMEDIATE")
    try:
        turn = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,))
        task = db.fetchone(conn, "SELECT status FROM tasks WHERE id = ?", (task_id,))
        if not turn or not task or turn["status"] != "queued" or task["status"] != "queued":
            conn.execute("ROLLBACK")
            return False
        selected = pick_claim_candidate(conn, cfg)
        if not selected or selected["task_id"] != task_id or selected["turn_id"] != turn_id:
            conn.execute("ROLLBACK")
            return False
        now = now_iso()
        token = process_start_token(os.getpid())
        cur = conn.execute(
            "UPDATE tasks SET status = 'running', worker_pid = ?, worker_token = ?,"
            " active_turn_id = ?, agent_pid = NULL, agent_token = NULL, updated_at = ?"
            " WHERE id = ? AND status = 'queued'",
            (os.getpid(), token, turn_id, now, task_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        cur = conn.execute(
            "UPDATE task_turns SET status = 'running', started_at = ?"
            " WHERE id = ? AND status = 'queued'",
            (now, turn_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise

def _finish_db(conn, task_id, turn_id, status, exit_code, error_code, session_id, duration_ms):
    now = now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "UPDATE task_turns SET status = ?, exit_code = ?, error_code = ?, session_id = ?,"
            " duration_ms = ?, finished_at = ? WHERE id = ? AND status = 'running'",
            (status, exit_code, error_code, session_id, duration_ms, now, turn_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        if session_id:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, exit_code = ?, error_code = ?, agent_session_id = ?,"
                " duration_ms = ?, updated_at = ?"
                " WHERE id = ? AND active_turn_id = ? AND status = 'running'",
                (status, exit_code, error_code, session_id, duration_ms, now, task_id, turn_id),
            )
        else:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, exit_code = ?, error_code = ?, duration_ms = ?,"
                " updated_at = ? WHERE id = ? AND active_turn_id = ? AND status = 'running'",
                (status, exit_code, error_code, duration_ms, now, task_id, turn_id),
            )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return False
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise

def _finalize_git(task, run_dir, cfg=None):
    runner = run_git if run_git is not _util_run_git else None
    return git_ops.finalize_git(task, run_dir, cfg, git_runner=runner)

def resolve_kill_protection(os_name, worker_ok, worker_required, agent_ok):
    if os_name != "nt":
        return "token"
    return "job" if ((not worker_required or worker_ok) and agent_ok) else "degraded"

def _execute(conn, cfg, home, task, turn, prompt_text, worker_job_ok=False,
             worker_job_required=False):
    task_id = task["id"]
    turn_id = turn["id"]
    run_dir = Path(turn["run_dir"])
    run_dir.mkdir(parents=True, exist_ok=True)
    project = db.fetchone(conn, "SELECT * FROM projects WHERE id = ?", (task["project_id"],))
    if not project:
        raise RuntimeError(f"project missing for task {task_id}")
    agent_cfg = load_agent(task["agent_id"], home)
    adapter = create_adapter(agent_cfg, cfg, home=home)
    started_at = now_iso()
    start_mono = time.monotonic()
    mode = isolation_mode(project, task, cfg)
    kill_protection = resolve_kill_protection(
        os.name, worker_job_ok, worker_job_required, False,
    )
    if not owns_turn(conn, task_id, turn_id):
        current_task = db.fetchone(conn, "SELECT status FROM tasks WHERE id = ?", (task_id,))
        current_turn = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,))
        task_status = current_task["status"] if current_task else None
        turn_status = current_turn["status"] if current_turn else None
        if task_status != "cancelled" and turn_status != "cancelled":
            write_meta(run_dir, ownership_lost_meta(
                task, turn, adapter, task.get("worktree_path") or project["path"],
                None, started_at, 0, mode, kill_protection, False,
            ))
        return
    if prompt_text is None or not str(prompt_text).strip():
        duration_ms = int((time.monotonic() - start_mono) * 1000)
        write_text(run_dir / "result.md", "prompt_missing\n")
        write_meta(run_dir, early_failure_meta(
            task, turn, project, mode, started_at, duration_ms,
            "prompt_missing", "prompt_missing", kill_protection, adapter.kind,
        ))
        _finish_db(conn, task_id, turn_id, "failed", None, "prompt_missing",
                   task.get("agent_session_id"), duration_ms)
        return
    prompt = str(prompt_text)
    ok, setup_error = _run_setup(project, task, turn, run_dir, cfg)
    if not ok:
        duration_ms = int((time.monotonic() - start_mono) * 1000)
        write_text(run_dir / "result.md", redact(setup_error) + "\n")
        write_meta(run_dir, early_failure_meta(
            task, turn, project, mode, started_at, duration_ms,
            "setup_failed", setup_error, kill_protection, adapter.kind,
        ))
        _finish_db(conn, task_id, turn_id, "failed", None, "setup_failed",
                   task.get("agent_session_id"), duration_ms)
        return
    if not owns_turn(conn, task_id, turn_id):
        current_task = db.fetchone(conn, "SELECT status FROM tasks WHERE id = ?", (task_id,))
        current_turn = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,))
        task_status = current_task["status"] if current_task else None
        turn_status = current_turn["status"] if current_turn else None
        if task_status != "cancelled" and turn_status != "cancelled":
            write_meta(run_dir, ownership_lost_meta(
                task, turn, adapter, task.get("worktree_path") or project["path"],
                None, started_at, int((time.monotonic() - start_mono) * 1000),
                mode, kill_protection, False,
            ))
        return
    cwd = task.get("worktree_path") or project["path"]
    if task.get("worktree_path") and not Path(cwd).exists():
        raise RuntimeError(f"worktree missing: {cwd}")
    resume = int(turn["turn_no"]) > 1 and bool(task.get("agent_session_id"))
    spec = adapter.build_exec(task, turn, prompt, cwd, resume=resume)
    env = agent_env(agent_cfg)
    env.update(spec.get("env") or {})
    argv = spec["argv"]
    stdin_text = spec.get("stdin")
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = None
    agent_token = None
    agent_job = create_anonymous_job()
    stdout_lines = []
    log_pumps = []
    timed_out = cancelled = ownership_lost = False
    def terminate_agent():
        return terminate_owned(proc, agent_token, job_handle=agent_job)
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
            bufsize=1,
        )
        agent_token = process_start_token(proc.pid)
        if agent_job and not assign_pid_to_job(agent_job, proc.pid):
            append_text_safe(Path(run_dir) / "worker.log", f"agent_job_assign_failed pid={proc.pid}")
            close_job_handle(agent_job)
            agent_job = None
            agent_job_ok = False
        elif os.name == "nt" and not agent_job:
            append_text_safe(Path(run_dir) / "worker.log", f"agent_job_unavailable pid={proc.pid}")
            agent_job_ok = False
        else:
            agent_job_ok = os.name != "nt" or bool(agent_job)
        kill_protection = resolve_kill_protection(
            os.name, worker_job_ok, worker_job_required, agent_job_ok,
        )
        cur = conn.execute(
            "UPDATE tasks SET agent_pid = ?, agent_token = ?, updated_at = ?"
            " WHERE id = ? AND active_turn_id = ? AND status = 'running'",
            (proc.pid, agent_token, now_iso(), task_id, turn_id),
        )
        if cur.rowcount != 1:
            ownership_lost = True
            terminate_agent()
        else:
            events_path = run_dir / "events.jsonl"
            stderr_path = run_dir / "stderr.log"
            output_cfg = {
                "capture_bytes": OUTPUT_DEFAULTS["capture_bytes"],
                "log_bytes": OUTPUT_DEFAULTS["log_bytes"],
            }
            output_cfg.update(cfg.get("output") or {})
            stdout_pump = StreamLogPump(
                proc.stdout, events_path, collected=stdout_lines,
                max_capture_bytes=output_cfg.get("capture_bytes"),
                max_log_bytes=output_cfg.get("log_bytes"),
            )
            log_pumps.append(stdout_pump)
            stderr_pump = StreamLogPump(
                proc.stderr, stderr_path,
                max_log_bytes=output_cfg.get("log_bytes"),
                max_capture_bytes=output_cfg.get("capture_bytes"),
            )
            log_pumps.append(stderr_pump)
            def write_stdin():
                try:
                    if stdin_text:
                        proc.stdin.write(stdin_text)
                        if not stdin_text.endswith("\n"):
                            proc.stdin.write("\n")
                    proc.stdin.close()
                except Exception:
                    pass
            if stdin_text is not None:
                threading.Thread(target=write_stdin, daemon=True).start()
            timeout_sec = float(task.get("timeout_sec") or cfg.get("timeouts", {}).get("task_sec", 1800))
            last_check = 0.0
            last_heartbeat = start_mono
            while proc.poll() is None:
                now_mono = time.monotonic()
                if now_mono - start_mono >= timeout_sec:
                    timed_out = True
                    terminate_agent()
                    break
                if now_mono - last_heartbeat >= 5.0:
                    last_heartbeat = now_mono
                    conn.execute(
                        "UPDATE tasks SET updated_at = ?"
                        " WHERE id = ? AND active_turn_id = ? AND status = 'running'",
                        (now_iso(), task_id, turn_id),
                    )
                if now_mono - last_check >= 0.15:
                    last_check = now_mono
                    trow = db.fetchone(conn, "SELECT status, active_turn_id FROM tasks WHERE id = ?", (task_id,))
                    turn_row = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,))
                    if (not trow or not turn_row or trow["active_turn_id"] != turn_id
                            or trow["status"] != "running" or turn_row["status"] != "running"):
                        if turn_row and turn_row["status"] == "cancelled":
                            cancelled = True
                        else:
                            ownership_lost = True
                        terminate_agent()
                        break
                time.sleep(0.05)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            terminate_agent()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
    except Exception:
        if proc is not None:
            try:
                terminate_agent()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        raise
    finally:
        for pump in log_pumps:
            try:
                pump.close(timeout=5.0)
            except Exception:
                pass
        if agent_job:
            close_job_handle(agent_job)
            agent_job = None
        close_process_handles(proc)
    output_truncated = any(getattr(pump, "truncated", False) for pump in log_pumps)
    if ownership_lost:
        write_meta(run_dir, ownership_lost_meta(
            task, turn, adapter, cwd, proc, started_at,
            int((time.monotonic() - start_mono) * 1000), mode,
            kill_protection, output_truncated,
        ))
        return
    row = db.fetchone(conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,))
    if row and row["status"] == "cancelled":
        cancelled = True
    exit_code = proc.returncode
    if timed_out:
        status, error_code = "timeout", "timeout"
    elif cancelled:
        status, error_code = "cancelled", "cancelled"
    elif exit_code == 0:
        status, error_code = "done", None
    else:
        status, error_code = "failed", f"agent_exit_{exit_code}"
    stdout_lines, invalid_session_values, session_changed = sanitize_session_lines(
        stdout_lines, return_changed=True,
    )
    parsed = adapter.parse_stream(stdout_lines)
    raw_session_id = parsed.get("session_id") or adapter.extract_session_id(parsed.get("events", []))
    invalid_values = set(invalid_session_values)
    collect_invalid_session_values(parsed, invalid_values)
    session_id = safe_session_id(raw_session_id)
    if raw_session_id is not None and session_id is None:
        if isinstance(raw_session_id, str):
            invalid_values.add(raw_session_id)
        session_changed = True
    cleaned_parsed = sanitize_session_value(parsed, invalid_values)
    session_changed = session_changed or cleaned_parsed != parsed
    if invalid_values or session_changed:
        stdout_lines, _, rewrite_changed = sanitize_session_lines(
            stdout_lines, invalid_values, return_changed=True,
        )
        session_changed = session_changed or rewrite_changed
        write_text(run_dir / "events.jsonl", "".join(stdout_lines))
        for name in ("stderr.log", "worker.log"):
            path = run_dir / name
            try:
                current = path.read_text(encoding="utf-8", errors="replace")
                write_text(path, sanitize_session_text(current, invalid_values))
            except OSError:
                pass
        append_text_safe(Path(run_dir) / "worker.log", "invalid_session_id_ignored")
        parsed = cleaned_parsed
    final_message = redact(parsed.get("final_message") or "")
    events = [event for event in list(parsed.get("events") or []) if isinstance(event, dict)]
    events = [event for event in events if event.get("event") != "session"]
    if session_id:
        events.insert(0, {"event": "session", "session_id": session_id})
    events.append({"event": "exit", "code": exit_code})
    normalized = "\n".join(redact(json.dumps(ev, ensure_ascii=False)) for ev in events) + "\n"
    write_text(run_dir / "normalized.jsonl", normalized)
    result_text = final_message + ("\n" if final_message else "")
    write_text(run_dir / "result.md", result_text)
    changed_files, diff_stat, git_error = [], "", None
    readonly_violation = False
    readonly_error = None
    if is_readonly(task):
        ro = finalize_readonly(project, task, home, run_dir)
        mode = ro["isolation_mode"]
        changed_files = ro.get("changed_files") or []
        diff_stat = ro.get("diff_stat") or ""
        readonly_violation = bool(ro.get("violation"))
        readonly_error = ro.get("error")
        hints = []
        if readonly_violation:
            hints.append("[readonly_violation] readonly workspace was modified")
            if status == "done":
                status = "failed"
                error_code = "readonly_violation"
        if readonly_error:
            hints.append(f"[readonly_error] {redact(readonly_error)}")
        if hints:
            prefix = result_text
            if prefix and not prefix.endswith("\n"):
                prefix += "\n"
            result_text = prefix + "\n".join(hints) + "\n"
            write_text(run_dir / "result.md", result_text)
    elif status in ("done", "failed", "timeout"):
        git_result = _finalize_git(task, run_dir, cfg)
        changed_files = git_result.get("changed_files") or []
        diff_stat = git_result.get("diff_stat") or ""
        git_error = git_result.get("error")
        if git_error:
            if status == "done":
                status = "failed"
                error_code = "git_finalize_failed"
            write_text(
                run_dir / "result.md",
                result_text + f"\n[git_finalize_error] {redact(git_error)}\n",
            )
    elif not (run_dir / "diff.patch").exists():
        write_text(run_dir / "diff.patch", "")
    duration_ms = int((time.monotonic() - start_mono) * 1000)
    ended_at = now_iso()
    meta = {
        "task_id": task_id, "turn_id": turn_id, "turn_no": turn["turn_no"],
        "agent_id": task["agent_id"], "agent_kind": adapter.kind,
        "adapter_version": getattr(adapter, "adapter_version", "unknown"),
        "permission": task["permission"], "cwd": cwd, "branch": task.get("branch"),
        "base_commit": task.get("base_commit"), "worker_pid": os.getpid(),
        "agent_pid": proc.pid, "session_id": session_id, "exit_code": exit_code,
        "duration_ms": duration_ms, "error_code": error_code, "status": status,
        "started_at": started_at, "ended_at": ended_at, "timeout_sec": task.get("timeout_sec"),
        "changed_files": changed_files, "diff_stat": diff_stat,
        "final_message_chars": len(final_message), "isolation_mode": mode,
        "readonly_violation": readonly_violation,
        "kill_protection": kill_protection, "output_truncated": output_truncated,
    }
    if git_error:
        meta["git_finalize_error"] = git_error
    if readonly_error:
        meta["readonly_error"] = readonly_error
    write_meta(run_dir, meta)
    _finish_db(conn, task_id, turn_id, status, exit_code, error_code, session_id, duration_ms)

def worker_main(task_id, turn_id):
    try:
        prompt_text = sys.stdin.read()
    except Exception:
        prompt_text = ""
    job_name = worker_job_name(task_id, turn_id)
    job_required = os.name == "nt" and bool(job_name)
    job_ok = (not job_required) or create_job_for_current_process(job_name)
    home = None
    conn = None
    try:
        home = ensure_home()
        cfg = load_config(home)
        conn = db.connect(home)
    except Exception:
        return 1
    try:
        missing_deadline = time.monotonic() + 10.0
        while True:
            task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", (task_id,))
            turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", (turn_id,))
            if not task or not turn:
                if time.monotonic() >= missing_deadline:
                    return 0
                time.sleep(0.05)
                continue
            if task["status"] == "cancelled" or turn["status"] == "cancelled":
                return 0
            if task["status"] != "queued" or turn["status"] != "queued":
                return 0
            try:
                reconcile_dead_workers(conn)
            except Exception:
                pass
            if _try_claim(conn, cfg, task_id, turn_id):
                break
            time.sleep(max(0.05, float(cfg.get("timeouts", {}).get("queue_poll_sec", 0.2))))
        if job_required and not job_ok:
            append_text_safe(Path(turn["run_dir"]) / "worker.log", "job_object_unavailable")
        task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", (task_id,))
        turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", (turn_id,))
        _execute(
            conn, cfg, home, task, turn, prompt_text,
            worker_job_ok=job_ok, worker_job_required=job_required,
        )
    except Exception as exc:
        error_code = exc.code if isinstance(exc, OrchError) else "worker_error"
        fail_worker_error(conn, home, task_id, turn_id, exc, error_code=error_code)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return 0
