"""Read-only, stable snapshots of an orch state database."""

import hashlib
import os
import shutil
import sqlite3
import stat
import tempfile
import time
from pathlib import Path

from . import db
from .errors import OrchError


_TASK_COLUMNS = (
    "id, project_id, parent_task_id, kind, agent_id, task_type, permission, "
    "status, error_code, branch, worktree_path, worktree_cleaned, created_at, updated_at"
)
_TURN_COLUMNS = "task_id, turn_no, status, finished_at"
_PROJECT_COLUMNS = "id, kind, path"


def _resolved(path):
    try:
        return Path(path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _is_within(path, parent):
    try:
        child = os.path.normcase(os.path.normpath(str(path)))
        base = os.path.normcase(os.path.normpath(str(parent)))
        return child == base or Path(child).is_relative_to(Path(base))
    except (OSError, RuntimeError, ValueError):
        return True


def _temp_candidates(home_abs, reports_dir):
    home_abs = _resolved(home_abs) or Path(home_abs)
    reports_dir = _resolved(reports_dir) or Path(reports_dir)
    try:
        values = [os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")]
        if os.name == "nt":
            system_root = os.environ.get("SYSTEMROOT")
            system_temp = None
            if isinstance(system_root, str) and system_root.strip():
                root_path = Path(system_root)
                if root_path.is_absolute():
                    system_temp = str(root_path / "Temp")
            values.extend([
                str(Path.home() / "AppData" / "Local" / "Temp"),
                system_temp,
                r"C:\temp", r"C:\tmp", r"\temp", r"\tmp",
            ])
        else:
            values.extend(["/tmp", "/var/tmp", "/usr/tmp"])
    except (OSError, RuntimeError, ValueError) as exc:
        raise OrchError("inbox_read_failed", f"cannot resolve temporary directory: {exc}") from exc
    result = []
    seen = set()
    for value in values:
        if not value:
            continue
        candidate = _resolved(value)
        if candidate is None:
            continue
        key = os.path.normcase(os.path.normpath(str(candidate)))
        if key in seen:
            continue
        seen.add(key)
        if _is_within(candidate, home_abs) or _is_within(candidate, reports_dir):
            continue
        result.append(candidate)
    return result


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _file_signature(path):
    first = path.stat()
    digest = _sha256(path)
    second = path.stat()
    if (first.st_size, first.st_mtime_ns) != (second.st_size, second.st_mtime_ns):
        raise _SourceChanged()
    return first.st_size, first.st_mtime_ns, digest


class _SourceChanged(Exception):
    pass


def _source_signature(home_abs):
    db_path = home_abs / "state.db"
    values = [("state.db",) + _file_signature(db_path)]
    wal_path = home_abs / "state.db-wal"
    try:
        wal_stat = wal_path.stat()
    except FileNotFoundError:
        wal_stat = None
    except (OSError, ValueError):
        raise
    if wal_stat is not None:
        try:
            values.append(("state.db-wal",) + _file_signature(wal_path))
        except FileNotFoundError:
            raise _SourceChanged()
    journal_path = home_abs / "state.db-journal"
    try:
        journal_nonempty = journal_path.stat().st_size > 0
    except FileNotFoundError:
        journal_nonempty = False
    return tuple(values), journal_nonempty


def _copy_sources(home_abs, attempt_dir, signature):
    names = {entry[0] for entry in signature}
    for entry in signature:
        name = entry[0]
        source = home_abs / name
        target = attempt_dir / name
        try:
            src = source.open("rb")
        except FileNotFoundError:
            raise _SourceChanged()
        with src:
            try:
                dst = target.open("wb")
            except FileNotFoundError as exc:
                raise _SourceChanged() from exc
            with dst:
                try:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                except FileNotFoundError:
                    raise _SourceChanged()
        try:
            copied_digest = _sha256(target)
        except FileNotFoundError as exc:
            raise _SourceChanged() from exc
        if copied_digest != entry[3]:
            raise _SourceChanged()
    actual = {item.name for item in attempt_dir.iterdir()}
    if actual != names:
        raise _SourceChanged()


def _read_copy(copy_path):
    conn = None
    error = None
    try:
        try:
            conn = sqlite3.connect(str(copy_path), timeout=10, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version != db.SCHEMA_VERSION:
                raise OrchError(
                    "inbox_db_version",
                    f"database version {version} does not match supported {db.SCHEMA_VERSION}",
                )
            conn.execute("BEGIN")
            cursors = []
            try:
                cursors.append(conn.execute(f"SELECT {_TASK_COLUMNS} FROM tasks"))
                tasks = [dict(row) for row in cursors[-1].fetchall()]
                cursors.append(conn.execute(f"SELECT {_TURN_COLUMNS} FROM task_turns"))
                turns = [dict(row) for row in cursors[-1].fetchall()]
                cursors.append(conn.execute(f"SELECT {_PROJECT_COLUMNS} FROM projects"))
                projects = [dict(row) for row in cursors[-1].fetchall()]
            finally:
                for cursor in cursors:
                    try:
                        cursor.close()
                    except Exception:
                        pass
            return {"tasks": tasks, "turns": turns, "projects": projects}
        except OrchError as exc:
            # A cleanup failure must not replace an already meaningful inbox
            # error such as a schema mismatch.
            error = exc
            raise
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            error = exc
            raise OrchError("inbox_read_failed", f"failed to read database snapshot: {exc}") from exc
    finally:
        if conn is not None:
            cleanup_error = None
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                conn.close()
            except Exception as exc:
                if cleanup_error is None:
                    cleanup_error = exc
            if error is None and cleanup_error is not None:
                raise OrchError(
                    "inbox_read_failed", f"failed to close database snapshot: {cleanup_error}",
                ) from cleanup_error


def snapshot_database(home_abs, reports_dir):
    """Return selected rows from a stable temporary copy of ``state.db``."""
    home_abs = Path(home_abs)
    reports_dir = Path(reports_dir)
    state_path = home_abs / "state.db"
    try:
        state_info = state_path.stat()
        if not stat.S_ISREG(state_info.st_mode):
            raise OrchError("db_missing", f"state database not found: {state_path}")
    except FileNotFoundError:
        raise OrchError("db_missing", f"state database not found: {state_path}")
    except (OSError, ValueError) as exc:
        raise OrchError("inbox_read_failed", f"cannot inspect state database: {exc}") from exc

    candidates = _temp_candidates(home_abs, reports_dir)
    if not candidates:
        raise OrchError("inbox_read_failed", "no usable temporary directory")
    last_error = None
    for candidate in candidates:
        temp_obj = None
        try:
            temp_obj = tempfile.TemporaryDirectory(prefix="orch-inbox-", dir=str(candidate))
        except OSError as exc:
            last_error = exc
            continue
        except Exception as exc:
            raise OrchError("inbox_read_failed", f"failed to create temporary snapshot: {exc}") from exc
        result = None
        body_error = None
        try:
            root = Path(temp_obj.name)
            for attempt_no in range(1, 4):
                attempt_dir = root / f"attempt_{attempt_no}"
                attempt_error = None
                attempt_created = False
                retry_attempt = False
                try:
                    attempt_dir.mkdir()
                    attempt_created = True
                    if any(attempt_dir.iterdir()):
                        raise OrchError("inbox_read_failed", "temporary snapshot directory was not empty")
                    try:
                        first, first_journal = _source_signature(home_abs)
                        _copy_sources(home_abs, attempt_dir, first)
                        second, second_journal = _source_signature(home_abs)
                    except (_SourceChanged, FileNotFoundError):
                        if attempt_no < 3:
                            retry_attempt = True
                        else:
                            raise OrchError("inbox_read_failed", "state database changed during snapshot")
                    else:
                        if first != second or first_journal or second_journal:
                            if attempt_no < 3:
                                retry_attempt = True
                            else:
                                raise OrchError("inbox_read_failed", "state database did not stabilize")
                        else:
                            result = _read_copy(attempt_dir / "state.db")
                except OrchError as exc:
                    attempt_error = exc
                except Exception as exc:
                    attempt_error = OrchError("inbox_read_failed", f"failed to snapshot database: {exc}")
                finally:
                    if attempt_created:
                        try:
                            shutil.rmtree(attempt_dir)
                        except Exception as exc:
                            if attempt_error is None:
                                attempt_error = OrchError(
                                    "inbox_read_failed", f"failed to clean snapshot attempt: {exc}",
                                )
                if attempt_error is not None:
                    raise attempt_error
                if result is not None:
                    break
                if retry_attempt:
                    time.sleep(0.05)
            if result is None:
                raise OrchError("inbox_read_failed", "state database did not stabilize")
        except OrchError as exc:
            body_error = exc
        except Exception as exc:
            body_error = OrchError("inbox_read_failed", f"failed to snapshot database: {exc}")
        finally:
            try:
                temp_obj.cleanup()
            except Exception as exc:
                if body_error is None:
                    body_error = OrchError("inbox_read_failed", f"failed to clean snapshot: {exc}")
        if body_error is not None:
            raise body_error
        return result
    raise OrchError("inbox_read_failed", f"failed to create temporary snapshot: {last_error}")
