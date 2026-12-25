import hashlib
import os
import subprocess
import sys
from pathlib import Path

from .errors import OrchError
from .process import process_start_token, terminate_process_token
from .util import app_root, now_iso, write_text


def read_prompt_file(prompt_file):
    path = Path(prompt_file)
    if not path.is_file():
        raise OrchError("invalid_argument", f"prompt file not found: {prompt_file}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise OrchError("invalid_argument", "prompt file must be valid UTF-8")
    if not text.strip():
        raise OrchError("invalid_argument", "prompt file is empty")
    return str(path.resolve()), text


def turn_run_dir(home, task_id, turn_no):
    return Path(home) / "runs" / task_id / f"turn_{turn_no}"


def prepare_turn_files(home, task_id, turn_no, prompt_text):
    run_dir = turn_run_dir(home, task_id, turn_no)
    run_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = run_dir / "prompt.md"
    text = "" if prompt_text is None else str(prompt_text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    write_text(
        prompt_path,
        f"prompt_chars: {len(text)}\n"
        f"prompt_sha256: {digest}\n"
        "storage: delivered_via_worker_stdin\n"
        f"created_at: {now_iso()}\n",
    )
    return run_dir, prompt_path


def spawn_worker(home, task_id, turn_id, prompt_text):
    env = os.environ.copy()
    env["ORCH_HOME"] = str(Path(home).resolve())
    root = str(app_root())
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = root + (os.pathsep + existing if existing else "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(
        [sys.executable, "-m", "orch", "_worker", task_id, turn_id],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=root,
        creationflags=flags,
        close_fds=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    proc_token = process_start_token(proc.pid)
    try:
        data = "" if prompt_text is None else str(prompt_text)
        if not data.endswith("\n"):
            data += "\n"
        proc.stdin.write(data)
        proc.stdin.flush()
    except Exception:
        if not (proc_token and terminate_process_token(proc.pid, proc_token)):
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        raise
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
    return proc.pid
