import re
import time
from pathlib import Path

from . import db
from .task_ops import reconcile_dead_workers
from .worker_state import _try_claim, fail_queued_turn

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_ALLOWED_LOG_FILES = {"worker.log", "worker_boot.log"}


def append_run_log(home, task_id, filename, line, run_dir=None):
    try:
        if filename not in _ALLOWED_LOG_FILES:
            return None
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            return None
        base = Path(home) / "runs" / task_id
        if filename == "worker_boot.log":
            if run_dir is not None or not base.is_dir():
                return None
            path = base / filename
        else:
            if run_dir is None:
                return None
            target = Path(run_dir)
            base_resolved = base.resolve()
            target_resolved = target.resolve()
            if target_resolved.parent != base_resolved or not target_resolved.is_dir():
                return None
            path = target / filename
        data = "" if line is None else str(line)
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(data if data.endswith("\n") else data + "\n")
        return path
    except Exception:
        return None


def wait_for_rows(conn, task_id, turn_id, timeout_sec=10.0,
                  clock=time.monotonic, sleep_fn=time.sleep):
    deadline = clock() + timeout_sec
    while True:
        task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", (task_id,))
        turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", (turn_id,))
        if task and turn:
            return task, turn
        remaining = deadline - clock()
        if remaining <= 0:
            return None
        sleep_fn(min(0.05, max(0.0, remaining)))


def wait_for_claim(conn, cfg, home, task_id, turn_id,
                   clock=time.monotonic, sleep_fn=time.sleep):
    try:
        timeouts = cfg.get("timeouts") or {}
        queue_wait_sec = float(timeouts.get("queue_wait_sec", 0))
        poll = max(0.05, float(timeouts.get("queue_poll_sec", 0.2)))
    except Exception:
        return "wait_db_error"
    deadline = clock() + queue_wait_sec if queue_wait_sec > 0 else None
    while True:
        try:
            task = db.fetchone(conn, "SELECT * FROM tasks WHERE id = ?", (task_id,))
            turn = db.fetchone(conn, "SELECT * FROM task_turns WHERE id = ?", (turn_id,))
            if not task or not turn:
                return "stopped"
            if task["status"] == "cancelled" or turn["status"] == "cancelled":
                return "stopped"
            if task["status"] != "queued" or turn["status"] != "queued":
                return "stopped"
            try:
                reconcile_dead_workers(conn)
            except Exception:
                pass
            if _try_claim(conn, cfg, task_id, turn_id):
                return "claimed"
        except Exception:
            return "wait_db_error"
        if deadline is None:
            sleep_fn(poll)
            continue
        remaining = deadline - clock()
        if remaining <= 0:
            try:
                outcome, turn_run_dir = fail_queued_turn(
                    conn, task_id, turn_id, "queue_timeout",
                )
            except Exception:
                return "wait_db_error"
            if outcome != "applied":
                return "stopped"
            append_run_log(
                home, task_id, "worker.log",
                f"queue_timeout task_id={task_id} turn_id={turn_id}"
                f" wait_sec={queue_wait_sec}",
                run_dir=turn_run_dir,
            )
            return "queue_timeout"
        delay = min(poll, remaining)
        sleep_fn(delay)
