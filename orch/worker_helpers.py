import threading
import traceback
from pathlib import Path

from . import db
from .errors import OrchError
from .security import minimal_env, redact
from .util import now_iso, run_process, write_text

LOG_FLUSH_INTERVAL = 0.2
LOG_FLUSH_THRESHOLD = 64 * 1024


class BufferedLogWriter:
    def __init__(self, path, flush_interval=LOG_FLUSH_INTERVAL,
                 flush_threshold=LOG_FLUSH_THRESHOLD):
        self.path = Path(path)
        self.flush_interval = float(flush_interval)
        self.flush_threshold = int(flush_threshold)
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._buffer = []
        self._pending = 0
        self._closed = False
        self._handle = open(self.path, "wb")
        self._stop = threading.Event()
        self._flusher = threading.Thread(
            target=self._flush_loop,
            name=f"orch-log-flush-{self.path.name}",
            daemon=True,
        )
        try:
            self._flusher.start()
        except Exception:
            self._handle.close()
            self._handle = None
            raise

    def _flush_loop(self):
        while not self._stop.wait(self.flush_interval):
            try:
                self.flush()
            except Exception:
                pass

    def write_line(self, line):
        text = line if line.endswith("\n") else line + "\n"
        data = text.encode("utf-8")
        with self._lock:
            if self._closed or self._handle is None:
                return
            self._buffer.append(data)
            self._pending += len(data)
            if self._pending >= self.flush_threshold:
                self._flush_locked()

    def _flush_locked(self):
        if self._handle is None:
            return
        if not self._buffer:
            return
        self._handle.write(b"".join(self._buffer))
        self._buffer.clear()
        self._pending = 0
        self._handle.flush()

    def flush(self):
        with self._lock:
            if self._closed:
                return
            self._flush_locked()

    def close(self):
        with self._close_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                flush_error = None
                try:
                    self._flush_locked()
                except Exception as exc:
                    flush_error = exc
            self._stop.set()
            self._flusher.join(timeout=max(1.0, min(5.0, self.flush_interval * 10)))
            with self._lock:
                handle = self._handle
                self._handle = None
            if handle is not None:
                try:
                    handle.close()
                except Exception as exc:
                    if flush_error is None:
                        flush_error = exc
            if flush_error is not None:
                raise flush_error


class StreamLogPump:
    def __init__(self, stream, path, collected=None,
                 flush_interval=LOG_FLUSH_INTERVAL,
                 flush_threshold=LOG_FLUSH_THRESHOLD):
        self._stream = stream
        self._collected = collected
        self._lock = threading.Lock()
        self._closed = False
        self._error = None
        self._writer = BufferedLogWriter(
            path, flush_interval=flush_interval, flush_threshold=flush_threshold,
        )
        self._thread = threading.Thread(
            target=self._run,
            name=f"orch-log-read-{Path(path).name}",
            daemon=True,
        )
        try:
            self._thread.start()
        except Exception:
            self._writer.close()
            raise

    def _run(self):
        try:
            for line in self._stream:
                safe = redact(line)
                if not self._emit(safe):
                    break
        except (OSError, ValueError):
            pass
        except Exception as exc:
            self._error = exc
        finally:
            try:
                self._writer.close()
            except Exception as exc:
                if self._error is None:
                    self._error = exc

    def _emit(self, safe):
        with self._lock:
            if self._closed:
                return False
            if self._collected is not None:
                self._collected.append(safe)
            self._writer.write_line(safe)
            return True

    def _stop_collecting(self):
        with self._lock:
            self._closed = True

    @property
    def error(self):
        return self._error

    def join(self, timeout=None):
        self._thread.join(timeout=timeout)
        joined = not self._thread.is_alive()
        if not joined:
            self._stop_collecting()
        return joined

    def close(self, timeout=None):
        joined = self.join(timeout=timeout)
        if not joined:
            self._stop_collecting()
            self._writer.close()
        return joined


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
