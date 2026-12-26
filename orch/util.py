import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .errors import OrchError


def app_root():
    return Path(__file__).resolve().parent.parent


def new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_ms():
    return int(time.time() * 1000)


def slugify(title, max_len=24):
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    slug = slug[:max_len].strip("-")
    return slug or "task"


def parse_duration(value):
    if value is None:
        raise ValueError("empty duration")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
    else:
        text = str(value).strip().lower()
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
        if not match:
            raise ValueError(f"invalid duration: {value}")
        seconds = float(match.group(1))
        unit = match.group(2)
        seconds *= {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if seconds <= 0:
        raise ValueError(f"duration must be positive: {value}")
    return int(seconds) if seconds >= 1 else 1


_CMD_UNSAFE = ('"', '%', '!', '\r', '\n')


def list2cmdline(argv):
    return subprocess.list2cmdline([str(a) for a in argv])


def encode_cmd_command(argv):
    tokens = [str(a) for a in argv]
    if not tokens:
        raise OrchError("unsafe_command_argument", "empty command cannot be encoded")
    quoted = []
    for token in tokens:
        if any(ch in token for ch in _CMD_UNSAFE):
            raise OrchError("unsafe_command_argument", "unsafe character in command argument")
        quoted.append('"' + token + '"')
    inner = " ".join(quoted)
    return f'cmd.exe /d /s /c "{inner}"'


def wrap_command(argv):
    argv = [str(a) for a in argv]
    if not argv:
        return argv
    program = argv[0].lower()
    if program.endswith(".cmd") or program.endswith(".bat"):
        return encode_cmd_command(argv)
    return argv


def _clean_git_env():
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git(args, cwd=None, timeout=120, check=False):
    cmd = ["git"] + [str(a) for a in args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=_clean_git_env(),
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(str(a) for a in args)} failed: {proc.stderr.strip()}")
    return proc


GIT_IDENTITY = [
    "-c", "user.name=orch", "-c", "user.email=orch@local", "-c", "core.quotepath=false",
]
DEFAULT_TOOL_OUTPUT_BYTES = 4 * 1024 * 1024


def pid_alive(pid):
    from .process import pid_alive as process_pid_alive
    return process_pid_alive(pid)


def kill_tree(pid, token=None, job_name=None):
    from .process import kill_tree as process_kill_tree
    return process_kill_tree(pid, token=token, job_name=job_name)


def run_process(argv, cwd=None, env=None, stdin_data=None, timeout=None, shell=False,
                text=True, encoding="utf-8", errors="replace", max_output_bytes=None):
    if shell:
        cmd = argv
    else:
        cmd = wrap_command(list(argv))
    kwargs = {
        "cwd": str(cwd) if cwd else None,
        "env": env,
        "stdin": subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    if text:
        kwargs.update(text=True, encoding=encoding, errors=errors)
    proc = subprocess.Popen(cmd, shell=shell, **kwargs)
    from .process import (
        assign_pid_to_job, close_job_handle, create_anonymous_job,
        process_start_token, terminate_job_handle, terminate_process_tree_token,
    )
    token = process_start_token(proc.pid)
    job_handle = create_anonymous_job()
    if job_handle and not assign_pid_to_job(job_handle, proc.pid):
        close_job_handle(job_handle)
        job_handle = None
    limit = DEFAULT_TOOL_OUTPUT_BYTES if max_output_bytes is None else int(max_output_bytes)
    limit = max(1, limit)
    out_chunks = []
    err_chunks = []
    truncated = [False, False]

    def _pump(stream, chunks, index):
        try:
            total = 0
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if text:
                    size = len(chunk.encode(encoding, errors=errors))
                else:
                    size = len(chunk)
                remaining = limit - total
                if remaining > 0:
                    if size <= remaining:
                        chunks.append(chunk)
                        total += size
                    else:
                        if text:
                            encoded = chunk.encode(encoding, errors=errors)[:remaining]
                            chunks.append(encoded.decode(encoding, errors="ignore"))
                        else:
                            chunks.append(chunk[:remaining])
                        total = limit
                        truncated[index] = True
                else:
                    truncated[index] = True
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _feed():
        try:
            data = stdin_data
            if text and isinstance(data, bytes):
                data = data.decode(encoding, errors="replace")
            elif not text and isinstance(data, str):
                data = data.encode(encoding)
            proc.stdin.write(data)
            proc.stdin.flush()
        except Exception:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    threads = [
        threading.Thread(target=_pump, args=(proc.stdout, out_chunks, 0), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, err_chunks, 1), daemon=True),
    ]
    if stdin_data is not None:
        threads.append(threading.Thread(target=_feed, daemon=True))
    for thread in threads:
        thread.start()
    timed_out = False
    deadline = None if timeout is None else time.monotonic() + float(timeout)
    while proc.poll() is None:
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            if job_handle and terminate_job_handle(job_handle):
                pass
            elif token and terminate_process_tree_token(proc.pid, token):
                pass
            elif proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                terminated = bool(token and terminate_process_tree_token(proc.pid, token))
                if not terminated and proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            break
        time.sleep(0.05)
    for thread in threads:
        thread.join(timeout=5)
    if job_handle:
        close_job_handle(job_handle)
    exit_code = proc.returncode if proc.returncode is not None else -1
    join = "".join if text else b"".join
    stdout = join(out_chunks)
    stderr = join(err_chunks)
    marker = b"\n...[output_truncated]\n" if not text else "\n...[output_truncated]\n"
    if truncated[0]:
        stdout += marker
    if truncated[1]:
        stderr += marker
    return exit_code, stdout, stderr, timed_out


def read_text(path, default=None):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default


def write_text(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")
    return p


def append_text(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = "" if text is None else str(text)
    with open(p, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(data if data.endswith("\n") else data + "\n")
    return p


def append_text_safe(path, text):
    try:
        return append_text(path, text)
    except Exception:
        return None


def cleanup_run_dir(run_dir):
    if run_dir is None:
        return
    path = Path(run_dir)
    shutil.rmtree(path, ignore_errors=True)
    try:
        path.parent.rmdir()
    except OSError:
        pass


def _rmtree_supports_onexc():
    return sys.version_info >= (3, 12)


def rmtree_readonly(path):
    def _retry(func, target, exc):
        if isinstance(exc, tuple):
            exc = exc[1]
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            raise exc

    if _rmtree_supports_onexc():
        shutil.rmtree(path, onexc=_retry)
    else:
        shutil.rmtree(path, onerror=_retry)


def json_dumps(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def truncate(text, limit):
    text = text or ""
    if limit is None or limit <= 0 or len(text) <= limit:
        return text
    suffix = "...[truncated]"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def which_git():
    return shutil.which("git")


def python_exe():
    return sys.executable
