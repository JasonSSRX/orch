import json
import codecs
import threading
import traceback
from pathlib import Path

from . import db
from .errors import OrchError
from .security import minimal_env, redact
from .state_machine import transition
from .adapters.base import SESSION_KEYS, safe_session_id
from .util import append_text_safe, now_iso, run_process, write_text

LOG_FLUSH_INTERVAL = 0.2
LOG_FLUSH_THRESHOLD = 64 * 1024


def collect_invalid_session_values(value, found=None):
    found = found if found is not None else set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in SESSION_KEYS and isinstance(item, str) and safe_session_id(item) is None:
                found.add(item)
            collect_invalid_session_values(item, found)
    elif isinstance(value, list):
        for item in value:
            collect_invalid_session_values(item, found)
    return found


def _scrub_session_object(value, invalid):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if key in SESSION_KEYS and safe_session_id(item) is None:
                continue
            clean_key = _scrub_session_text(key, invalid) if isinstance(key, str) else key
            cleaned[clean_key] = _scrub_session_object(item, invalid)
        return cleaned
    if isinstance(value, list):
        return [_scrub_session_object(item, invalid) for item in value]
    if isinstance(value, str):
        return _scrub_session_text(value, invalid)
    return value


def _scrub_session_text(text, invalid):
    result = text
    for value in invalid:
        result = result.replace(value, "")
    return result


def sanitize_session_lines(lines, extra_invalid=(), return_changed=False):
    parsed = []
    invalid = set(extra_invalid)
    for line in lines:
        text = str(line)
        ending = "\n" if text.endswith(("\n", "\r")) else ""
        try:
            value = json.loads(text.rstrip("\r\n"))
        except Exception:
            parsed.append((None, text, ending))
            continue
        collect_invalid_session_values(value, invalid)
        parsed.append((value, text, ending))
    cleaned = []
    changed = False
    for value, text, ending in parsed:
        if value is None:
            clean_text = _scrub_session_text(text, invalid)
            changed = changed or clean_text != text
            cleaned.append(clean_text)
        else:
            clean_value = _scrub_session_object(value, invalid)
            changed = changed or clean_value != value
            cleaned.append(json.dumps(clean_value, ensure_ascii=False) + ending)
    result = (cleaned, tuple(sorted(invalid)))
    return (*result, changed) if return_changed else result


def sanitize_session_value(value, invalid):
    return _scrub_session_object(value, invalid)


def sanitize_session_text(text, invalid):
    return _scrub_session_text(str(text), invalid)


class BufferedLogWriter:
    def __init__(self, path, flush_interval=LOG_FLUSH_INTERVAL,
                 flush_threshold=LOG_FLUSH_THRESHOLD, max_bytes=None):
        self.path = Path(path)
        self.flush_interval = float(flush_interval)
        self.flush_threshold = int(flush_threshold)
        self.max_bytes = None if max_bytes is None else max(1, int(max_bytes))
        self._written = 0
        self._full = False
        self.truncated = False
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
                return False
            if self._full:
                self.truncated = True
                return False
            if self.max_bytes is not None and self._written + len(data) > self.max_bytes:
                self._full = True
                self.truncated = True
                return False
            self._buffer.append(data)
            self._pending += len(data)
            self._written += len(data)
            if self.max_bytes is not None and self._written >= self.max_bytes:
                self._full = True
            if self._pending >= self.flush_threshold:
                self._flush_locked()
            return True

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
                 flush_threshold=LOG_FLUSH_THRESHOLD, max_log_bytes=None,
                 max_capture_bytes=None, max_line_chars=1_048_576):
        self._stream = stream
        self._collected = collected
        self._lock = threading.Lock()
        self._closed = False
        self._error = None
        self.max_capture_bytes = None if max_capture_bytes is None else max(1, int(max_capture_bytes))
        self.max_line_chars = max(1, int(max_line_chars))
        self._capture_bytes = 0
        self._capture_truncated = False
        self._line_truncated = False
        self._writer = BufferedLogWriter(
            path, flush_interval=flush_interval, flush_threshold=flush_threshold,
            max_bytes=max_log_bytes,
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
        pending = ""
        decoder = None
        pending_cr = False
        try:
            def normalize_newlines(chunk, final=False):
                nonlocal pending_cr
                if pending_cr:
                    if chunk.startswith("\n"):
                        chunk = chunk[1:]
                    chunk = "\n" + chunk
                    pending_cr = False
                if chunk.endswith("\r") and not final:
                    chunk = chunk[:-1]
                    pending_cr = True
                return chunk.replace("\r\n", "\n").replace("\r", "\n")

            def consume(chunk):
                nonlocal pending
                nonlocal decoder
                if isinstance(chunk, bytes):
                    if decoder is None:
                        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    chunk = decoder.decode(chunk, final=False)
                chunk = normalize_newlines(chunk)
                pending += chunk
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    while len(line) > self.max_line_chars:
                        self._line_truncated = True
                        self._emit(redact(line[:self.max_line_chars]))
                        line = line[self.max_line_chars:]
                    self._emit(redact(line + "\n"))
                while len(pending) > self.max_line_chars:
                    self._line_truncated = True
                    self._emit(redact(pending[:self.max_line_chars]))
                    pending = pending[self.max_line_chars:]
            buffer = getattr(self._stream, "buffer", None)
            reader = getattr(buffer, "read1", None) if buffer is not None else None
            if reader is None:
                reader = getattr(self._stream, "read", None)
            if callable(reader):
                while True:
                    chunk = reader(65536)
                    if not chunk:
                        break
                    consume(chunk)
            else:
                for chunk in self._stream:
                    consume(chunk)
                    if "\n" not in str(chunk) and pending:
                        self._emit(redact(pending))
                        pending = ""
            if decoder is not None:
                tail = normalize_newlines(decoder.decode(b"", final=True), final=True)
                if tail:
                    pending += tail
            if pending_cr:
                pending += "\n"
                pending_cr = False
            if pending:
                self._emit(redact(pending))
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
                data_size = len(safe.encode("utf-8"))
                if self.max_capture_bytes is None or self._capture_bytes < self.max_capture_bytes:
                    remaining = (self.max_capture_bytes - self._capture_bytes
                                 if self.max_capture_bytes is not None else data_size)
                    if data_size <= remaining:
                        self._collected.append(safe)
                        self._capture_bytes += data_size
                    else:
                        encoded = safe.encode("utf-8")[:remaining]
                        self._collected.append(encoded.decode("utf-8", errors="ignore"))
                        self._capture_bytes = self.max_capture_bytes
                        self._capture_truncated = True
                else:
                    self._capture_truncated = True
            self._writer.write_line(safe)
            return True

    def _stop_collecting(self):
        with self._lock:
            self._closed = True

    @property
    def error(self):
        return self._error

    @property
    def truncated(self):
        return bool(self._line_truncated or self._capture_truncated or self._writer.truncated)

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
            max_output_bytes=(cfg.get("output") or {}).get("tool_bytes"),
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
            path = run_dir / "worker.log"
            try:
                current = path.read_text(encoding="utf-8", errors="replace")
                if current and not current.endswith("\n"):
                    append_text_safe(path, "")
            except Exception:
                pass
            append_text_safe(path, summary)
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
            cur_turn = transition(
                conn, "turn", turn_id, "failed", from_statuses=("queued", "running"),
                fields={"error_code": error_code, "finished_at": now},
            )
            cur_task = transition(
                conn, "task", task_id, "failed", from_statuses=("queued", "running"),
                fields={"error_code": error_code, "updated_at": now},
                extra_where="active_turn_id = ?", extra_params=(turn_id,),
            )
            if cur_turn != 1 or cur_task != 1:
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
