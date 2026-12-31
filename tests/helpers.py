import ctypes
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORCH_CMD = ROOT / "bin" / "orch.cmd"
PYTHON = Path(sys.executable)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TERMINAL = {"done", "failed", "cancelled", "timeout"}


@contextlib.contextmanager
def temp_dir(prefix="orchtest_"):
    path = tempfile.mkdtemp(prefix=prefix)
    try:
        yield path
    finally:
        for attempt in range(10):
            try:
                shutil.rmtree(path)
                break
            except FileNotFoundError:
                break
            except OSError:
                if attempt == 9:
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    time.sleep(0.1)


def make_env(home, extra=None, drop_secret=True):
    env = os.environ.copy()
    if home is not None:
        env["ORCH_HOME"] = str(home)
    else:
        env.pop("ORCH_HOME", None)
    env["ORCH_PYTHON"] = str(PYTHON)
    if drop_secret:
        for key in list(env):
            if key.upper() == "DEEPSEEK_API_KEY":
                env.pop(key, None)
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def run_orch(home, args, extra_env=None, timeout=90, drop_secret=True):
    env = make_env(home, extra_env, drop_secret=drop_secret)
    return subprocess.run(
        [str(ORCH_CMD)] + [str(a) for a in args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def orch_json(home, args, extra_env=None, timeout=90, expect_ok=True):
    proc = run_orch(home, list(args) + ["--json"], extra_env=extra_env, timeout=timeout)
    text = proc.stdout.strip()
    if expect_ok is True and proc.returncode != 0:
        raise AssertionError(f"command failed rc={proc.returncode}: {text} {proc.stderr}")
    if expect_ok is False and proc.returncode == 0:
        raise AssertionError(f"command unexpectedly succeeded: {text}")
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        raise AssertionError(f"stdout not a single JSON object: {text!r}")
    return json.loads(lines[0]), proc


def write_file(path, content):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")
    return p


def init_home(home):
    run_orch(home, ["agent", "list", "--json"])
    return Path(home)


def write_config(home, text):
    init_home(home)
    return write_file(Path(home) / "config.toml", text)


def wait_task(home, task_id, timeout=40, extra_env=None):
    if timeout <= 0:
        raise AssertionError(f"task {task_id} did not reach terminal state: None")
    deadline = time.monotonic() + timeout
    data, _ = orch_json(home, ["task", "status", task_id], extra_env=extra_env)
    last = None
    last = data
    last_cli_at = time.monotonic()
    if data.get("status") in TERMINAL:
        return data
    if last_cli_at >= deadline:
        raise AssertionError(f"task {task_id} did not reach terminal state: {last}")

    db_path = None
    if extra_env and extra_env.get("ORCH_HOME") is not None:
        db_path = Path(os.path.expanduser(str(extra_env["ORCH_HOME"]))).resolve() / "state.db"
    elif home is not None:
        db_path = Path(home) / "state.db"

    def refresh_cli():
        nonlocal last, last_cli_at
        payload, _ = orch_json(home, ["task", "status", task_id], extra_env=extra_env)
        last = payload
        last_cli_at = time.monotonic()
        return payload

    while True:
        now = time.monotonic()
        if now >= deadline:
            if last_cli_at < deadline:
                payload = refresh_cli()
                if payload.get("status") in TERMINAL:
                    return payload
            raise AssertionError(f"task {task_id} did not reach terminal state: {last}")

        if now - last_cli_at >= 1.0:
            payload = refresh_cli()
            if payload.get("status") in TERMINAL:
                return payload
            now = time.monotonic()
            if now >= deadline:
                raise AssertionError(f"task {task_id} did not reach terminal state: {last}")

        db_status = None
        db_error = False
        if db_path is not None:
            try:
                db_exists = db_path.exists()
            except OSError:
                db_exists = False
                db_error = True
            if not db_exists:
                db_error = True
            if db_exists:
                try:
                    with contextlib.closing(
                        sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
                    ) as conn:
                        row = conn.execute(
                            "SELECT status FROM tasks WHERE id = ?", (task_id,)
                        ).fetchone()
                    db_status = row[0] if row else None
                except (sqlite3.Error, OSError):
                    db_error = True

        if db_status in TERMINAL:
            payload = refresh_cli()
            if payload.get("status") in TERMINAL:
                return payload
            if time.monotonic() >= deadline:
                raise AssertionError(f"task {task_id} did not reach terminal state: {last}")
        elif db_error and time.monotonic() - last_cli_at >= 0.15:
            payload = refresh_cli()
            if payload.get("status") in TERMINAL:
                return payload
            if time.monotonic() >= deadline:
                raise AssertionError(f"task {task_id} did not reach terminal state: {last}")

        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.05, remaining))


def wait_until(predicate, timeout=15, interval=0.1, message="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timeout waiting for {message}")


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            kernel32.CloseHandle(handle)
            return bool(ok) and code.value == 259
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def wait_dead(pid, timeout=6):
    return wait_until(lambda: not pid_alive(pid), timeout=timeout, message=f"pid {pid} to exit")


def create_project(home, parent, name="proj", kind="git", extra=None):
    args = ["project", "create", "--parent", str(parent), "--name", name, "--kind", kind]
    args += list(extra or [])
    data, _ = orch_json(home, args)
    return data["project"]


def submit(home, project_id, title, prompt_path, agent="mock", extra=None, extra_env=None, expect_ok=True):
    args = ["task", "submit", "--project", project_id, "--title", title,
            "--agent", agent, "--prompt-file", str(prompt_path)]
    args += list(extra or [])
    return orch_json(home, args, extra_env=extra_env, expect_ok=expect_ok)


def query_rows(home, sql, params=()):
    conn = sqlite3.connect(str(Path(home) / "state.db"), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def execute_sql(home, sql, params=()):
    conn = sqlite3.connect(str(Path(home) / "state.db"), timeout=10)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def write_fake_cli(directory):
    script = Path(directory) / "fake_cli.py"
    script.write_text(
        "import json, sys\n"
        "argv = sys.argv[1:]\n"
        "if '--version' in argv:\n"
        "    print('fake-cli 1.2.3')\n"
        "    sys.exit(0)\n"
        "prompt = '' if sys.stdin.isatty() else sys.stdin.read()\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'sess-fake-123'}))\n"
        "print('{not-json-line')\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'FINAL:' + prompt.strip()[:60]}]}}))\n",
        encoding="utf-8",
    )
    return script


def write_no_session_cli(directory):
    script = Path(directory) / "no_session_cli.py"
    script.write_text(
        "import json, sys\n"
        "if '--version' in sys.argv[1:]:\n"
        "    print('no-session 1.0.0')\n"
        "    sys.exit(0)\n"
        "if not sys.stdin.isatty():\n"
        "    sys.stdin.read()\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'NO_SESSION_OK'}]}}))\n",
        encoding="utf-8",
    )
    return script


def write_cmd_hang_agent(directory, name="hang", marker_delay=6):
    base = Path(directory)
    script = base / f"{name}.py"
    pid_file = base / f"{name}.pid"
    marker = base / f"{name}.marker"
    script.write_text(
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "pid_file, marker = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "pid_file.write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(float(sys.argv[3]))\n"
        "marker.write_text('late-marker', encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
        newline="\n",
    )
    cmd = base / f"{name}.cmd"
    cmd.write_text(
        "@echo off\r\n"
        "@ping -n 2 127.0.0.1 >nul\r\n"
        f'"{PYTHON}" "{script}" "{pid_file}" "{marker}" {float(marker_delay)}\r\n',
        encoding="utf-8",
        newline="",
    )
    return cmd, pid_file, marker


def kill_pid(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x0001, False, pid)
        if not handle:
            return False
        ok = kernel32.TerminateProcess(handle, 1)
        kernel32.CloseHandle(handle)
        return bool(ok)
    except Exception:
        return False
