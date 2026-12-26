import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ORCH_CMD = ROOT / "bin" / "orch.cmd"
FAKE_SECRET = "sk-e2e-fake-secret-1234567890"
PROMPT_MARKER = "E2E_PROMPT_BODY_MARKER"
TERMINAL = {"done", "failed", "cancelled", "timeout"}


def fail(message, proc=None):
    print(f"E2E FAILED: {message}")
    if proc is not None:
        print(f"  rc={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr!r}")
    raise SystemExit(1)


def read_package_version():
    init_path = ROOT / "orch" / "__init__.py"
    try:
        text = init_path.read_text(encoding="utf-8")
    except OSError as exc:
        fail(f"could not read package version from {init_path}: {exc}")
    match = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
    if not match or not match.group(1).strip():
        fail(f"could not parse __version__ from {init_path}")
    return match.group(1).strip()


def run_orch(home, args, timeout=120, expect_ok=True):
    env = os.environ.copy()
    for key in list(env):
        if key.upper() == "DEEPSEEK_API_KEY":
            env.pop(key, None)
    env["ORCH_HOME"] = str(home)
    env["ORCH_PYTHON"] = sys.executable
    env["DEEPSEEK_API_KEY"] = FAKE_SECRET
    proc = subprocess.run(
        [str(ORCH_CMD)] + [str(a) for a in args] + ["--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env,
    )
    if expect_ok and proc.returncode != 0:
        fail(f"command failed: {args}", proc)
    if not expect_ok and proc.returncode == 0:
        fail(f"command unexpectedly succeeded: {args}", proc)
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    if len(lines) != 1:
        fail(f"stdout is not a single JSON object for {args}", proc)
    data = json.loads(lines[0])
    if data.get("ok") is not True:
        fail(f"JSON ok is not true for {args}: {data}", proc)
    return data, proc


def run_raw(home, args, timeout=60):
    env = os.environ.copy()
    env["ORCH_HOME"] = str(home)
    env["ORCH_PYTHON"] = sys.executable
    return subprocess.run(
        [str(ORCH_CMD)] + [str(a) for a in args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env,
    )


def write_prompt(tmp, name, text):
    path = tmp / name
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def wait_task(home, task_id, timeout=45):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        data, _ = run_orch(home, ["task", "status", task_id], timeout=30)
        last = data
        if data.get("status") in TERMINAL:
            return data
        time.sleep(0.2)
    fail(f"task {task_id} did not finish: {last}")
