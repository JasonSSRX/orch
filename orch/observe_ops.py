import json
import os
import time
from pathlib import Path

from . import db
from .errors import OrchError
from .security import redact, redact_obj
from .task_ops import task_result, task_status
from .tasks import TERMINAL_STATUSES, get_task, latest_turn
from .util import now_iso, parse_duration

TAIL_CHUNK_SIZE = 64 * 1024


def _watch_event(event_type, payload, home, task_id):
    turn = payload.get("latest_turn") or {}
    event = {
        "event": event_type,
        "task_id": task_id,
        "kind": payload["kind"],
        "status": payload.get("status"),
        "error_code": payload.get("error_code"),
        "turn_id": turn.get("id"),
        "turn_no": turn.get("turn_no"),
        "heartbeat_at": payload.get("heartbeat_at"),
        "elapsed_sec": payload.get("elapsed_sec"),
        "observed_at": now_iso(),
    }
    if event_type == "terminal":
        for key in ("exit_code", "duration_ms"):
            event[key] = turn[key] if turn.get(key) is not None else payload.get(key)
        run_dir = turn.get("run_dir") or Path(home) / "runs" / task_id
        event["artifacts_dir"] = str(run_dir)
        event["result_path"] = str(Path(run_dir) / "result.md")
        event["diff_path"] = str(Path(run_dir) / "diff.patch")
    return event


def format_watch_event(event, json_mode=True):
    if json_mode:
        return json.dumps(redact_obj(event), ensure_ascii=False)
    summary = (
        f"event task={event['task_id']} status={event['status']} type={event['event']} "
        f"error={event['error_code']} turn={event['turn_id']} elapsed={event['elapsed_sec']}"
    )
    if event["event"] == "terminal":
        summary += f" exit_code={event['exit_code']} result_path={event['result_path']}"
    return redact(summary)


def watch_task(conn, cfg, home, task_id, interval="1s", timeout="30m", terminal_only=False):
    try:
        interval_sec = parse_duration(interval)
        timeout_sec = parse_duration(timeout)
        if interval_sec <= 0 or timeout_sec <= 0:
            raise ValueError("duration must be positive")
    except (ValueError, OverflowError) as exc:
        raise OrchError("invalid_argument", str(exc))

    started = time.monotonic()
    last_fingerprint = None
    last_heartbeat = None
    while True:
        payload = task_status(conn, cfg, home, task_id)
        if payload.get("kind") != "task":
            raise OrchError(
                "invalid_argument",
                "only normal tasks can be watched; use 'task list' to view subtasks",
            )
        # The task and latest turn are separate reads. A retry can fall between them.
        latest = payload.get("latest_turn")
        status = payload.get("status")
        if latest is None or (
            latest.get("status") == status and latest.get("turn_no") == payload.get("turn_count")
        ):
            if status in TERMINAL_STATUSES:
                yield _watch_event("terminal", payload, home, task_id)
                return
            turn = latest or {}
            fingerprint = (status, payload.get("error_code"), turn.get("id"), turn.get("status"))
            heartbeat = payload.get("heartbeat_at")
            if not terminal_only:
                if fingerprint != last_fingerprint:
                    yield _watch_event("status", payload, home, task_id)
                elif status == "running" and heartbeat != last_heartbeat:
                    yield _watch_event("heartbeat", payload, home, task_id)
            last_fingerprint = fingerprint
            last_heartbeat = heartbeat

        remaining = timeout_sec - (time.monotonic() - started)
        if remaining <= 0:
            last_status = last_fingerprint[0] if last_fingerprint is not None else status
            raise OrchError(
                "wait_timeout",
                f"timed out waiting for task: {task_id}",
                data={"task_id": task_id, "status": last_status, "timeout_sec": timeout_sec},
            )
        time.sleep(min(interval_sec, remaining))


def wait_task(conn, cfg, home, task_id, timeout="30m"):
    try:
        timeout_sec = parse_duration(timeout)
    except ValueError as exc:
        raise OrchError("invalid_argument", str(exc))
    started = time.monotonic()
    while True:
        status = task_status(conn, cfg, home, task_id)
        if status["kind"] != "task":
            raise OrchError(
                "invalid_argument",
                "only normal tasks can be waited on; use 'task list' to view subtasks",
            )
        if status["status"] in TERMINAL_STATUSES:
            result = task_result(conn, cfg, home, task_id, full=False)
            result["ok"] = True
            return result
        remaining = timeout_sec - (time.monotonic() - started)
        if remaining <= 0:
            raise OrchError(
                "wait_timeout",
                f"timed out waiting for task: {task_id}",
                data={
                    "task_id": task_id,
                    "status": status["status"],
                    "timeout_sec": timeout_sec,
                },
            )
        time.sleep(min(0.5, remaining))


def _tail_file(path, tail):
    try:
        with open(Path(path), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size == 0:
                return "", False
            handle.seek(size - 1)
            ends_with_newline = handle.read(1) == b"\n"
            needed_newlines = tail + 1 if ends_with_newline else tail
            chunks = []
            newlines = 0
            position = size
            while position > 0 and newlines < needed_newlines:
                read_size = min(TAIL_CHUNK_SIZE, position)
                position -= read_size
                handle.seek(position)
                chunk = handle.read(read_size)
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
            raw = b"".join(reversed(chunks))
    except OSError:
        return "", False
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    truncated = position > 0 or len(lines) > tail
    kept = lines[-tail:]
    return redact("\n".join(kept)), truncated


def task_logs(conn, cfg, home, task_id, turn_no=None, tail=100):
    try:
        tail_int = int(tail)
    except (TypeError, ValueError):
        raise OrchError("invalid_argument", "tail must be a positive integer")
    if isinstance(tail, bool) or tail_int <= 0:
        raise OrchError("invalid_argument", "tail must be a positive integer")
    task = get_task(conn, task_id)
    if task["kind"] != "task":
        raise OrchError(
            "invalid_argument",
            "only normal tasks have logs; use 'task list' to view subtasks",
        )
    if turn_no is None:
        turn = latest_turn(conn, task_id)
    else:
        turn = db.fetchone(
            conn,
            "SELECT * FROM task_turns WHERE task_id = ? AND turn_no = ?",
            (task_id, turn_no),
        )
    if not turn:
        raise OrchError("not_found", f"turn not found for task: {task_id}")
    run_dir = Path(turn["run_dir"])
    events, events_truncated = _tail_file(run_dir / "events.jsonl", tail_int)
    stderr, stderr_truncated = _tail_file(run_dir / "stderr.log", tail_int)
    result, result_truncated = _tail_file(run_dir / "result.md", tail_int)
    return {
        "task_id": task_id,
        "turn_id": turn["id"],
        "turn_no": turn["turn_no"],
        "status": turn["status"],
        "run_dir": turn["run_dir"],
        "events": events,
        "stderr": stderr,
        "result": result,
        "events_truncated": events_truncated,
        "stderr_truncated": stderr_truncated,
        "result_truncated": result_truncated,
        "ok": True,
    }
