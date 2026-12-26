import fnmatch
import hashlib
import json
import ntpath
import os
import shutil
import stat
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .errors import OrchError
from .util import rmtree_readonly

_PARALLEL_MIN_FILES = 32
_MAX_HASH_WORKERS = 8
_CHUNK_SIZE = 1024 * 1024
_MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def _snapshot_failed(message):
    return OrchError("snapshot_failed", message)


def _file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def normalize_exclude_rule(raw):
    if not isinstance(raw, str):
        return None
    core = raw.strip()
    dir_only = core.endswith("/")
    while core.endswith("/"):
        core = core[:-1].rstrip()
    if not core:
        return None
    return core, dir_only


def _exclude_rules(exclude):
    if not exclude:
        return ()
    if isinstance(exclude, str):
        exclude = [exclude]
    elif not isinstance(exclude, (list, tuple, set)):
        return ()
    rules = []
    for raw in exclude:
        normalized = normalize_exclude_rule(raw)
        if normalized is None:
            continue
        rules.append(normalized)
    return tuple(rules)


def _is_excluded(rel_posix, name, is_dir, rules):
    if not rules:
        return False
    for pattern, dir_only in rules:
        if dir_only and not is_dir:
            continue
        if fnmatch.fnmatchcase(rel_posix, pattern) or fnmatch.fnmatchcase(name, pattern):
            return True
    return False


def _assert_safe_symlink(root, link_path, target, rel, exclude=()):
    """Reject links that are absolute, escape root, or resolve into excludes."""
    rules = exclude if all(
        isinstance(item, tuple) and len(item) == 2 for item in (exclude or ())
    ) else _exclude_rules(exclude)
    if os.path.isabs(target) or ntpath.isabs(target) or target.startswith(("\\\\?\\", "//?/")):
        raise _snapshot_failed(f"unsafe symlink (absolute): {rel}")
    root_real = os.path.realpath(root)
    try:
        resolved = os.path.realpath(os.path.join(os.path.dirname(link_path), target))
        if os.path.commonpath((root_real, resolved)) != root_real:
            raise _snapshot_failed(f"unsafe symlink (escapes root): {rel}")
    except ValueError as exc:
        raise _snapshot_failed(f"unsafe symlink (escapes root): {rel}") from exc
    target_rel = os.path.relpath(resolved, root_real).replace("\\", "/")
    parts = target_rel.split("/") if target_rel not in ("", ".") else []
    target_is_dir = os.path.isdir(resolved)
    target_is_missing = not os.path.exists(resolved)
    for index in range(1, len(parts) + 1):
        candidate = "/".join(parts[:index])
        is_dir = index < len(parts) or (index == len(parts) and (target_is_dir or target_is_missing))
        if _is_excluded(candidate, parts[index - 1], is_dir, rules):
            raise _snapshot_failed(f"unsafe symlink (excluded target): {rel}")
    return resolved


def assert_safe_symlinks(root, exclude=()):
    root = Path(root)
    rules = _exclude_rules(exclude)
    def walk(directory, prefix=""):
        try:
            children = list(os.scandir(directory))
        except OSError as exc:
            raise _snapshot_failed(f"cannot read directory {directory}: {exc}") from exc
        for entry in children:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            rel = rel.replace("\\", "/")
            try:
                kind = _entry_kind(entry)
                if _is_excluded(rel, entry.name, kind == "dir", rules):
                    continue
                if kind == "symlink":
                    _assert_safe_symlink(root, entry.path, os.readlink(entry.path), rel, rules)
                elif kind == "dir":
                    walk(entry.path, rel)
            except OrchError:
                raise
            except OSError as exc:
                raise _snapshot_failed(f"cannot read {rel}: {exc}") from exc
    walk(root)
    return True


def _entry_kind(entry):
    if entry.is_symlink():
        if os.name == "nt":
            try:
                lstat = entry.stat(follow_symlinks=False)
            except OSError:
                return "symlink"
            if getattr(lstat, "st_reparse_tag", None) == _MOUNT_POINT_TAG:
                return "dir"
        return "symlink"
    if entry.is_dir(follow_symlinks=False):
        return "dir"
    if entry.is_file(follow_symlinks=False):
        return "file"
    return "other"


def _digest_for_rel(rel, path):
    try:
        return _file_digest(path)
    except OrchError:
        raise
    except OSError as exc:
        raise _snapshot_failed(f"cannot read {rel}: {exc}") from exc


def _hash_workers(file_count):
    if file_count < _PARALLEL_MIN_FILES:
        return 1
    return max(1, min(_MAX_HASH_WORKERS, os.cpu_count() or 1))


def _directory_identity(path):
    info = os.stat(path)
    if info.st_ino:
        return ("inode", info.st_dev, info.st_ino)
    return ("path", os.path.normcase(os.path.realpath(path)))


def _fill_digests(files):
    workers = _hash_workers(len(files))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                (record, executor.submit(_digest_for_rel, record["path"], fs_path))
                for record, fs_path in files
            ]
            try:
                for record, future in futures:
                    record["sha256"] = future.result()
            except BaseException:
                for _, future in futures:
                    future.cancel()
                raise
    else:
        for record, fs_path in files:
            record["sha256"] = _digest_for_rel(record["path"], fs_path)


def _collect_manifest(root, rules):
    entries = []
    files = []

    def walk(current, prefix, ancestors):
        try:
            children = list(os.scandir(current))
        except OSError as exc:
            raise _snapshot_failed(f"cannot read directory {current}: {exc}") from exc
        for entry in children:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            rel_posix = rel.replace("\\", "/")
            try:
                kind = _entry_kind(entry)
                if _is_excluded(rel_posix, entry.name, kind == "dir", rules):
                    continue
                if kind == "symlink":
                    target = os.readlink(entry.path)
                    _assert_safe_symlink(root, entry.path, target, rel_posix, rules)
                    entries.append({
                        "path": rel_posix,
                        "type": "symlink",
                        "target": target,
                    })
                elif kind == "dir":
                    identity = _directory_identity(entry.path)
                    if identity in ancestors:
                        raise _snapshot_failed(
                            f"directory cycle detected: {rel_posix}",
                        )
                    entries.append({"path": rel_posix, "type": "dir"})
                    walk(entry.path, rel, ancestors | {identity})
                elif kind == "file":
                    stat = entry.stat(follow_symlinks=False)
                    record = {
                        "path": rel_posix,
                        "type": "file",
                        "sha256": None,
                        "size": stat.st_size,
                    }
                    entries.append(record)
                    files.append((record, entry.path))
                else:
                    raise _snapshot_failed(f"unsupported entry type: {rel}")
            except OrchError:
                raise
            except OSError as exc:
                raise _snapshot_failed(f"cannot read {rel}: {exc}") from exc

    try:
        root_identity = _directory_identity(root)
    except OSError as exc:
        raise _snapshot_failed(f"cannot read directory {root}: {exc}") from exc
    walk(root, "", frozenset((root_identity,)))
    _fill_digests(files)
    entries.sort(key=lambda item: item["path"])
    return entries


def _manifest_payload(manifest):
    payload = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return payload


def _manifest_hash(manifest):
    return hashlib.sha256(_manifest_payload(manifest)).hexdigest()


def tree_manifest(path, exclude=None):
    root = Path(path)
    if not root.exists() or not root.is_dir():
        raise _snapshot_failed(f"snapshot source is not a directory: {root}")
    return _collect_manifest(root, _exclude_rules(exclude))


def tree_hash(path, exclude=None):
    return _manifest_hash(tree_manifest(path, exclude=exclude))


def _copy_file(src_path, dst_path, rel):
    try:
        shutil.copy2(src_path, dst_path)
    except OrchError:
        raise
    except OSError as exc:
        raise _snapshot_failed(f"cannot copy {rel}: {exc}") from exc
    except Exception as exc:
        raise _snapshot_failed(f"cannot copy {rel}: {type(exc).__name__}: {exc}") from exc


def _copy_tree(src_root, dst_root, rules, with_hash):
    entries = []
    files = []
    source_meta = []

    def walk(src_dir, dst_dir, prefix, ancestors):
        try:
            children = list(os.scandir(src_dir))
        except OSError as exc:
            raise _snapshot_failed(f"cannot read directory {src_dir}: {exc}") from exc
        for entry in children:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            rel_posix = rel.replace("\\", "/")
            dst_path = os.path.join(dst_dir, entry.name)
            try:
                kind = _entry_kind(entry)
                if _is_excluded(rel_posix, entry.name, kind == "dir", rules):
                    continue
                if kind == "symlink":
                    target = os.readlink(entry.path)
                    _assert_safe_symlink(src_root, entry.path, target, rel_posix, rules)
                    os.symlink(target, dst_path)
                    if with_hash:
                        entries.append({
                            "path": rel_posix,
                            "type": "symlink",
                            "target": target,
                        })
                elif kind == "dir":
                    identity = _directory_identity(entry.path)
                    if identity in ancestors:
                        raise _snapshot_failed(
                            f"directory cycle detected: {rel_posix}",
                        )
                    os.mkdir(dst_path)
                    if with_hash:
                        entries.append({"path": rel_posix, "type": "dir"})
                    walk(entry.path, dst_path, rel, ancestors | {identity})
                    shutil.copystat(entry.path, dst_path)
                elif kind == "file":
                    if with_hash:
                        stat = entry.stat(follow_symlinks=False)
                        _copy_file(entry.path, dst_path, rel)
                        record = {
                            "path": rel_posix,
                            "type": "file",
                            "sha256": None,
                            "size": stat.st_size,
                        }
                        entries.append(record)
                        files.append((record, entry.path))
                        source_meta.append((
                            rel_posix, entry.path, stat.st_size, stat.st_mtime_ns,
                        ))
                    else:
                        _copy_file(entry.path, dst_path, rel)
                else:
                    raise _snapshot_failed(f"unsupported entry type: {rel}")
            except OrchError:
                raise
            except OSError as exc:
                raise _snapshot_failed(f"cannot copy {rel}: {exc}") from exc

    try:
        root_identity = _directory_identity(src_root)
    except OSError as exc:
        raise _snapshot_failed(f"cannot read directory {src_root}: {exc}") from exc
    walk(src_root, dst_root, "", frozenset((root_identity,)))
    if not with_hash:
        return None
    _fill_digests(files)
    for rel_posix, src_path, size, mtime_ns in source_meta:
        try:
            current = os.stat(src_path)
        except OSError as exc:
            raise _snapshot_failed(
                f"source changed during snapshot: {rel_posix}: {exc}",
            ) from exc
        if (current.st_size, current.st_mtime_ns) != (size, mtime_ns):
            raise _snapshot_failed(f"source changed during snapshot: {rel_posix}")
    entries.sort(key=lambda item: item["path"])
    return entries


def create_snapshot(source, target, *, exclude=None, with_hash=False):
    src = Path(source).resolve()
    dst = Path(target).resolve()
    if dst == src or src in dst.parents:
        raise _snapshot_failed(f"snapshot target must be outside source: {dst}")
    if dst.exists() or dst.is_symlink():
        raise _snapshot_failed(f"snapshot target already exists: {dst}")
    if not src.is_dir():
        raise _snapshot_failed(f"snapshot source is not a directory: {src}")
    rules = _exclude_rules(exclude)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.snapshot-{uuid.uuid4().hex[:10]}"
    baseline = None
    try:
        os.makedirs(tmp, exist_ok=False)
        entries = _copy_tree(src, tmp, rules, with_hash)
        shutil.copystat(src, tmp)
        if with_hash:
            baseline = _manifest_hash(entries)
        os.replace(tmp, dst)
    except Exception as exc:
        try:
            rmtree_readonly(tmp)
        except OSError:
            pass
        if isinstance(exc, OrchError):
            raise
        raise _snapshot_failed(f"snapshot copy failed: {type(exc).__name__}: {exc}") from exc
    if with_hash:
        return dst, baseline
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
        rmtree_readonly(target)
    except OSError:
        pass
    try:
        target.parent.rmdir()
    except OSError:
        pass
    return not target.exists()
