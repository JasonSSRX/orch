import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from .errors import OrchError
from .process import process_alive_token, process_start_token

MAX_LOCK_ATTEMPTS = 16
FRESH_LOCK_MS = 2000
REQUIRED_OWNER_KEYS = ("pid", "token")


def lock_dir_for(home, group_id):
    return Path(home) / "locks" / f"group_{group_id}.lock"


def _read_owner(lock_dir):
    try:
        raw = (Path(lock_dir) / "owner.json").read_text(encoding="utf-8")
        owner = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(owner, dict):
        return None
    if any(key not in owner for key in REQUIRED_OWNER_KEYS):
        return None
    try:
        pid = int(owner.get("pid"))
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    token = owner.get("token")
    if token is not None and not isinstance(token, str):
        return None
    owner = dict(owner)
    owner["pid"] = pid
    return owner


def _owner_alive(owner):
    return process_alive_token(owner.get("pid"), owner.get("token"))


def _guard_path(lock_dir):
    return lock_dir.with_name(lock_dir.name + ".guard")


def _try_acquire_guard(lock_dir):
    path = str(_guard_path(lock_dir))
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        if os.name == "nt":
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _release_guard(fd):
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _acquire_guard_retry(lock_dir, attempts=100, delay=0.002):
    for _ in range(attempts):
        fd = _try_acquire_guard(lock_dir)
        if fd is not None:
            return fd
        time.sleep(delay)
    return None


def _lock_age_ms(lock_dir):
    try:
        return max(0.0, time.time() * 1000.0 - Path(lock_dir).stat().st_mtime * 1000.0)
    except OSError:
        return None


def _write_owner(path, owner):
    (Path(path) / "owner.json").write_text(
        json.dumps(owner, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


class GroupLock:
    def __init__(self, home, group_id, run_id, pid, token):
        self.home = Path(home)
        self.group_id = str(group_id)
        self.run_id = str(run_id)
        self.pid = int(pid)
        self.token = token
        self.lock_dir = lock_dir_for(self.home, self.group_id)
        self.owner = {
            "pid": self.pid,
            "token": self.token,
            "run_id": self.run_id,
            "created_ms": int(time.time() * 1000),
            "group_id": self.group_id,
        }

    def release(self):
        guard = _acquire_guard_retry(self.lock_dir)
        if guard is None:
            return False
        try:
            owner = _read_owner(self.lock_dir)
            if owner is None:
                return False
            if owner.get("run_id") != self.run_id:
                return False
            if owner.get("pid") != self.pid or owner.get("token") != self.token:
                return False
            try:
                shutil.rmtree(self.lock_dir)
            except OSError:
                return False
            return not self.lock_dir.exists()
        finally:
            _release_guard(guard)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def _try_rename_into_place(lock_dir, owner):
    tmp_dir = tempfile.mkdtemp(
        prefix=f".{lock_dir.name}.tmp-", dir=str(lock_dir.parent),
    )
    try:
        _write_owner(tmp_dir, owner)
        os.rename(tmp_dir, lock_dir)
        return True
    except OSError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False


def _reclaim_stale(lock_dir):
    stale_dir = lock_dir.with_name(
        f"{lock_dir.name}.stale.{os.getpid()}.{uuid.uuid4().hex[:8]}",
    )
    try:
        os.rename(lock_dir, stale_dir)
    except OSError:
        return False
    shutil.rmtree(stale_dir, ignore_errors=True)
    return True


def _busy(group_id):
    return OrchError("group_busy", f"group is busy: {group_id}")


def group_lock_busy(home, group_id):
    """Check the lock without creating a guard or reclaiming stale owners."""
    lock_dir = lock_dir_for(home, group_id)
    if not lock_dir.exists():
        return False
    owner = _read_owner(lock_dir)
    if owner is not None:
        # A dead owner can be reclaimed even if the lock is fresh.
        return _owner_alive(owner)
    age = _lock_age_ms(lock_dir)
    return age is None or age < FRESH_LOCK_MS


def acquire_group_lock(home, group_id, run_id):
    lock_dir = lock_dir_for(home, group_id)
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    token = process_start_token(pid)
    candidate = GroupLock(home, group_id, run_id, pid, token)

    for _ in range(MAX_LOCK_ATTEMPTS):
        if not lock_dir.exists():
            if _try_rename_into_place(lock_dir, candidate.owner):
                return candidate
            if not lock_dir.exists():
                continue

        owner = _read_owner(lock_dir)
        if owner is None:
            age = _lock_age_ms(lock_dir)
            if age is None:
                continue
            if age < FRESH_LOCK_MS:
                raise _busy(group_id)
        elif _owner_alive(owner):
            raise _busy(group_id)

        guard = _try_acquire_guard(lock_dir)
        if guard is None:
            time.sleep(0.005)
            continue
        try:
            if not lock_dir.exists():
                continue
            owner = _read_owner(lock_dir)
            if owner is None:
                age = _lock_age_ms(lock_dir)
                if age is None:
                    continue
                if age < FRESH_LOCK_MS:
                    raise _busy(group_id)
            elif _owner_alive(owner):
                raise _busy(group_id)
            _reclaim_stale(lock_dir)
        finally:
            _release_guard(guard)

    raise _busy(group_id)
