import json
import platform
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import db
from .adapters import adapter_source, create_adapter
from .config import (
    MIN_PYTHON, OUTPUT_DEFAULTS, env_token, load_agent, load_agents, load_agents_report, load_config,
)
from .errors import OrchError
from .process import (
    assign_pid_to_job, close_job_handle, close_process_handles, create_anonymous_job,
    process_start_token, terminate_job_handle, terminate_process_tree_token,
)
from .security import agent_env, redact
from .util import now_iso, run_git, write_text

SMOKE_TIMEOUT_SEC = 120


def _unavailable_hint(agent_id, agent_cfg):
    command = agent_cfg.get("command")
    if isinstance(command, list):
        exe = str(command[0]) if command else ""
    elif isinstance(command, str):
        exe = command
    else:
        exe = ""
    if not exe.strip():
        return None
    return (
        f"install '{exe}' on PATH or set ORCH_{env_token(agent_id)}_CMD "
        f"/ edit agents/{agent_id}.toml"
    )


def agent_list(cfg, home):
    agents = []
    for agent_id, agent_cfg in load_agents(home).items():
        command = agent_cfg.get("command")
        agents.append({
            "id": agent_id,
            "kind": agent_cfg.get("kind"),
            "enabled": bool(agent_cfg.get("enabled", True)),
            "builtin": bool(agent_cfg.get("builtin", False)),
            "command": command,
            "capabilities": list(agent_cfg.get("capabilities") or []),
            "source": adapter_source(agent_cfg, home),
        })
    return {"agents": agents}


def agent_probe(cfg, home, agent_id):
    agent_cfg = load_agent(agent_id, home)
    adapter = create_adapter(agent_cfg, cfg, home=home)
    result = adapter.probe()
    payload = {
        "id": agent_id,
        "available": bool(result.get("available")),
        "version": result.get("version"),
        "error": result.get("error"),
        "command": agent_cfg.get("command"),
        "capabilities": list(agent_cfg.get("capabilities") or []),
    }
    if not payload["available"]:
        hint = _unavailable_hint(agent_id, agent_cfg)
        if hint:
            payload["hint"] = hint
    return payload


def agent_smoke(cfg, home, agent_id, timeout_sec=None):
    agent_cfg = load_agent(agent_id, home)
    if not agent_cfg.get("enabled", True):
        raise OrchError("agent_disabled", f"agent is disabled: {agent_id}")
    adapter = create_adapter(agent_cfg, cfg, home=home)
    if not adapter.supports_permission("read-only"):
        raise OrchError("unsupported_permission", f"agent {agent_id} does not support read-only")
    timeout = float(SMOKE_TIMEOUT_SEC if timeout_sec is None else timeout_sec)
    run_dir = Path(home) / "runs" / f"_smoke_{agent_id}_{uuid.uuid4().hex[:8]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    prompt = "只回复 OK"
    write_text(run_dir / "prompt.md", prompt)
    task = {
        "id": "smoke", "permission": "read-only", "agent_id": agent_id,
        "agent_session_id": None, "title": "smoke",
    }
    turn = {"id": "smoke", "turn_no": 1}
    spec = adapter.build_exec(task, turn, prompt, str(run_dir), resume=False)
    env = agent_env(agent_cfg)
    env.update(spec.get("env") or {})
    start = time.monotonic()
    exit_code = -1
    stdout_lines = []
    stderr_lines = []
    threads = []
    timed_out = False
    error_text = None
    proc = None
    proc_token = None
    truncated = [False, False]
    job_handle = create_anonymous_job()

    def _terminate_proc():
        if proc is None:
            return
        if job_handle and terminate_job_handle(job_handle):
            return
        if proc_token and terminate_process_tree_token(proc.pid, proc_token):
            return
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    try:
        stdin_data = spec.get("stdin")
        proc = subprocess.Popen(
            spec["argv"], cwd=str(run_dir),
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), bufsize=1,
        )
        if job_handle and not assign_pid_to_job(job_handle, proc.pid):
            close_job_handle(job_handle)
            job_handle = None
        proc_token = process_start_token(proc.pid)

        def _write_stdin():
            try:
                text = str(stdin_data)
                if not text.endswith("\n"):
                    text += "\n"
                proc.stdin.write(text)
                proc.stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        output_limit = int((cfg.get("output") or {}).get("tool_bytes", OUTPUT_DEFAULTS["tool_bytes"]))
        truncated = [False, False]

        def _read_stream(stream, sink, index):
            try:
                total = 0
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    size = len(chunk.encode("utf-8"))
                    remaining = output_limit - total
                    if remaining > 0:
                        if size <= remaining:
                            sink.append(chunk)
                            total += size
                        else:
                            sink.append(chunk.encode("utf-8")[:remaining].decode("utf-8", errors="ignore"))
                            total = output_limit
                            truncated[index] = True
                    else:
                        truncated[index] = True
            except Exception:
                pass

        if stdin_data is not None:
            thread = threading.Thread(target=_write_stdin, daemon=True)
            thread.start()
            threads.append(thread)
        for index, (stream, sink) in enumerate(((proc.stdout, stdout_lines), (proc.stderr, stderr_lines))):
            thread = threading.Thread(target=_read_stream, args=(stream, sink, index), daemon=True)
            thread.start()
            threads.append(thread)

        while proc.poll() is None:
            if time.monotonic() - start >= timeout:
                timed_out = True
                _terminate_proc()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _terminate_proc()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
                break
            time.sleep(0.05)
        exit_code = proc.returncode if proc.returncode is not None else -1
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        _terminate_proc()
    finally:
        join_deadline = time.monotonic() + 5.0
        for thread in threads:
            thread.join(timeout=max(0.0, join_deadline - time.monotonic()))
        if job_handle:
            close_job_handle(job_handle)
            job_handle = None
        close_process_handles(proc)
    stdout_text = "".join(stdout_lines)
    stderr_text = error_text if error_text is not None else "".join(stderr_lines)
    if truncated[0]:
        stdout_text += "\n...[output_truncated]\n"
    if truncated[1]:
        stderr_text += "\n...[output_truncated]\n"
    if timed_out:
        label = int(timeout) if timeout.is_integer() else timeout
        suffix = f"timeout after {label}s"
        if stderr_text.strip():
            if not stderr_text.endswith("\n"):
                stderr_text += "\n"
            stderr_text += suffix + "\n"
        else:
            stderr_text = suffix + "\n"
    duration_ms = int((time.monotonic() - start) * 1000)
    safe_lines = [redact(line) for line in stdout_text.splitlines()]
    events_text = "\n".join(safe_lines) + ("\n" if safe_lines else "")
    write_text(run_dir / "events.jsonl", events_text)
    write_text(run_dir / "stderr.log", redact(stderr_text))
    parsed = adapter.parse_stream(safe_lines)
    final_message = redact(parsed.get("final_message") or "")
    from .adapters.base import safe_session_id
    session_id = safe_session_id(parsed.get("session_id"))
    ok = exit_code == 0 and bool(final_message.strip()) and not timed_out
    write_text(run_dir / "result.md", final_message)
    write_text(run_dir / "meta.json", redact(json.dumps({
        "agent_id": agent_id, "exit_code": exit_code, "duration_ms": duration_ms,
        "session_id": session_id, "ok": ok, "timed_out": timed_out,
        "created_at": now_iso(),
        "output_truncated": any(truncated),
    }, ensure_ascii=False, indent=2, sort_keys=True)))
    return {
        "agent_id": agent_id,
        "ok": ok,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "final_message": final_message,
        "session_id": session_id,
        "duration_ms": duration_ms,
        "artifacts_dir": str(run_dir),
    }


def doctor(cfg, home):
    checks = {}
    checks["python"] = {
        "ok": sys.version_info >= MIN_PYTHON,
        "detail": platform.python_version(),
    }
    try:
        probe = Path(home) / f".write_probe_{uuid.uuid4().hex[:8]}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        checks["home_writable"] = {"ok": True, "detail": str(home)}
    except Exception as exc:
        checks["home_writable"] = {"ok": False, "detail": str(exc)[:200]}
    sqlite_ok = False
    try:
        conn = db.connect(home)
        try:
            conn.execute("SELECT 1").fetchone()
            sqlite_ok = True
        finally:
            conn.close()
    except Exception:
        sqlite_ok = False
    checks["sqlite"] = {"ok": sqlite_ok, "detail": str(Path(home) / "state.db")}
    try:
        git_proc = run_git(["--version"], timeout=15)
        checks["git"] = {
            "ok": git_proc.returncode == 0,
            "detail": (git_proc.stdout or git_proc.stderr or "").strip()[:120],
        }
    except Exception as exc:
        checks["git"] = {"ok": False, "detail": str(exc)[:120]}
    try:
        load_config(home)
        checks["config"] = {"ok": True, "detail": "config.toml readable"}
    except Exception as exc:
        checks["config"] = {"ok": False, "detail": str(exc)[:200]}
    loaded_agents, agent_errors = load_agents_report(home)
    checks["agent_configs"] = {
        "ok": not agent_errors,
        "detail": "ok" if not agent_errors else "; ".join(agent_errors)[:1200],
        "errors": agent_errors,
    }
    agents = []
    for agent_id, agent_cfg in loaded_agents.items():
        enabled = bool(agent_cfg.get("enabled", True))
        if not enabled:
            agents.append({
                "id": agent_id, "enabled": False, "available": False,
                "version": None, "error": "disabled",
            })
            continue
        try:
            adapter = create_adapter(agent_cfg, cfg, home=home)
            probed = adapter.probe()
            entry = {
                "id": agent_id, "enabled": True,
                "available": bool(probed.get("available")),
                "version": probed.get("version"), "error": probed.get("error"),
            }
            if not entry["available"]:
                hint = _unavailable_hint(agent_id, agent_cfg)
                if hint:
                    entry["hint"] = hint
            agents.append(entry)
        except Exception as exc:
            entry = {
                "id": agent_id, "enabled": True, "available": False,
                "version": None, "error": str(exc)[:200],
            }
            hint = _unavailable_hint(agent_id, agent_cfg)
            if hint:
                entry["hint"] = hint
            agents.append(entry)
    fallback_count = 0
    try:
        conn = db.connect(home)
        try:
            fallback_count = conn.execute(
                "SELECT COUNT(*) AS c FROM advisor_decisions WHERE fallback_used = 1"
            ).fetchone()["c"]
        finally:
            conn.close()
    except Exception:
        fallback_count = 0
    advisor_cfg = cfg.get("advisor") or {}
    advisor = {
        "provider": advisor_cfg.get("provider", "rule"),
        "mode": advisor_cfg.get("mode", "shadow"),
        "fallback_count": fallback_count,
    }
    core_keys = ("python", "home_writable", "sqlite", "git", "config", "agent_configs")
    ok = all(checks[key]["ok"] for key in core_keys)
    return {
        "ok": ok,
        "checks": checks,
        "agents": agents,
        "advisor": advisor,
        "home": str(home),
    }
