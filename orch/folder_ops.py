import hashlib
import json
import os
import shutil
import stat
import uuid
from pathlib import Path

from .errors import OrchError


def _snapshot_failed(message):
    return OrchError("snapshot_failed", message)


def _retry_remove_readonly(func, path, exc):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc


def _file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def tree_manifest(path):
    root = Path(path)
    entries = []

    def walk(current, prefix=""):
        try:
            children = list(os.scandir(current))
        except OSError as exc:
            raise _snapshot_failed(f"cannot read directory {current}: {exc}") from exc
        for entry in children:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                if entry.is_symlink():
                    entries.append({
                        "path": rel.replace("\\", "/"),
                        "type": "symlink",
                        "target": os.readlink(entry.path),
                    })
                elif entry.is_dir(follow_symlinks=False):
                    entries.append({"path": rel.replace("\\", "/"), "type": "dir"})
                    walk(entry.path, rel)
                elif entry.is_file(follow_symlinks=False):
                    stat = entry.stat(follow_symlinks=False)
                    entries.append({
                        "path": rel.replace("\\", "/"),
                        "type": "file",
                        "sha256": _file_digest(entry.path),
                        "size": stat.st_size,
                    })
                else:
                    raise _snapshot_failed(f"unsupported entry type: {rel}")
            except OrchError:
                raise
            except OSError as exc:
                raise _snapshot_failed(f"cannot read {rel}: {exc}") from exc

    if not root.exists() or not root.is_dir():
        raise _snapshot_failed(f"snapshot source is not a directory: {root}")
    walk(root)
    entries.sort(key=lambda item: item["path"])
    return entries


def tree_hash(path):
    manifest = tree_manifest(path)
    payload = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def create_snapshot(source, target):
    src = Path(source).resolve()
    dst = Path(target).resolve()
    if dst == src or src in dst.parents:
        raise _snapshot_failed(f"snapshot target must be outside source: {dst}")
    if dst.exists() or dst.is_symlink():
        raise _snapshot_failed(f"snapshot target already exists: {dst}")
    if not src.is_dir():
        raise _snapshot_failed(f"snapshot source is not a directory: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.snapshot-{uuid.uuid4().hex[:10]}"
    try:
        shutil.copytree(src, tmp, symlinks=True)
        os.replace(tmp, dst)
    except Exception as exc:
        try:
            shutil.rmtree(tmp, onexc=_retry_remove_readonly)
        except OSError:
            pass
        if isinstance(exc, OrchError):
            raise
        raise _snapshot_failed(f"snapshot copy failed: {type(exc).__name__}: {exc}") from exc
    return dst


def remove_snapshot(path, home=None):
    target = Path(path).resolve()
    if home is not None:
        root = (Path(home).resolve() / "worktrees").resolve()
    else:
        root = None
        for candidate in target.parents:
            if candidate.name.lower() == "worktrees":
                root = candidate.resolve()
                break
    if root is None or target == root:
        return False
    try:
        target.relative_to(root)
    except ValueError:
        return False
    try:
        shutil.rmtree(target, onexc=_retry_remove_readonly)
    except OSError:
        pass
    try:
        target.parent.rmdir()
    except OSError:
        pass
    return not target.exists()
