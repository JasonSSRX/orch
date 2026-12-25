import traceback
from pathlib import Path

from . import db
from .errors import OrchError
from .security import minimal_env, redact
from .util import now_iso, run_process, write_text


def setup_env():
    env = minimal_env()
    if not env.get("PYTHONUTF8"):
        env["PYTHONUTF8"] = "1"
    if not env.get("PYTHONIOENCODING"):
        env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_setup(project, task, turn, run_dir, cfg):
    cmd = project.get("setup_cmd")
    if (not cmd or not task.get("worktree_path") or int(turn["turn_no"]) != 1
            or task.get("permission") == "read-only"):
        return True, None
    timeout = float(cfg.get("timeouts", {}).get("setup_sec", 600))
    try:
        code, stdout, stderr, timed_out = run_process(
            cmd, shell=True, cwd=task["worktree_path"], env=setup_env(),
            timeout=timeout, text=True,
        )
        if timed_out:
            write_text(Path(run_dir) / "setup.log", redact(f"$ {cmd}\nTIMEOUT after {timeout}s\n"))
            return False, "setup timeout"
        log = (
            f"$ {cmd}\nexit={code}\n--- stdout ---\n{stdout}\n"
            f"--- stderr ---\n{stderr}\n"
        )
        write_text(Path(run_dir) / "setup.log", redact(log))
        if code != 0:
            return False, f"setup failed with exit {code}"
        return True, None
    except Exception as exc:
        write_text(Path(run_dir) / "setup.log", redact(f"$ {cmd}\nERROR {exc}\n"))
        return False, f"setup error: {exc}"


def fail_worker_error(conn, home, task_id, turn_id, exc, error_code=None):
    if error_code is None:
        error_code = exc.code if isinstance(exc, OrchError) else "worker_error"
    error_code = str(error_code or "worker_error")
    try:
        summary = redact(f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", (turn_id,))
        run_dir = Path(turn["run_dir"]) if turn else Path(home) / "runs" / task_id / "turn_unknown"
        try:
            write_text(run_dir / "worker.log", summary)
        except Exception:
            pass
    except Exception:
        pass
    try:
        now = now_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
            task = db.fetchone(
                conn, "SELECT status, active_turn_id FROM tasks WHERE id = ?", (task_id,),
            )
            turn = db.fetchone(
                conn, "SELECT status FROM task_turns WHERE id = ?", (turn_id,),
            )
            if (not task or not turn or task["active_turn_id"] != turn_id
                    or task["status"] not in ("queued", "running")
                    or turn["status"] not in ("queued", "running")):
                conn.execute("ROLLBACK")
                return
            cur_turn = conn.execute(
                "UPDATE task_turns SET status = 'failed', error_code = ?,"
                " finished_at = ? WHERE id = ? AND status IN ('queued', 'running')",
                (error_code, now, turn_id),
            )
            cur_task = conn.execute(
                "UPDATE tasks SET status = 'failed', error_code = ?, updated_at = ?"
                " WHERE id = ? AND active_turn_id = ? AND status IN ('queued', 'running')",
                (error_code, now, task_id, turn_id),
            )
            if cur_turn.rowcount != 1 or cur_task.rowcount != 1:
                conn.execute("ROLLBACK")
                return
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
    except Exception:
        pass
