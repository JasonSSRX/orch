from pathlib import Path

from . import db
from .config import load_agent
from .errors import OrchError
from .security import redact
from .util import new_id, now_iso, run_git


def validate_project_name(name):
    if not isinstance(name, str) or not name.strip():
        raise OrchError("invalid_argument", "project name must not be empty")
    name = name.strip()
    if name in (".", "..") or "/" in name or "\\" in name:
        raise OrchError("invalid_argument", f"invalid project name: {name}")
    return name


def get_project(conn, project_id):
    row = db.fetchone(conn, "SELECT * FROM projects WHERE id = ?", (project_id,))
    if not row:
        raise OrchError("not_found", f"project not found: {project_id}")
    return row


def _check_unique(conn, name, path, exclude_id=None):
    name_sql = "SELECT id FROM projects WHERE name = ?"
    name_params = [name]
    if exclude_id:
        name_sql += " AND id != ?"
        name_params.append(exclude_id)
    if db.fetchone(conn, name_sql, tuple(name_params)):
        raise OrchError("already_exists", f"project name already registered: {name}")
    norm = str(Path(path).resolve()).lower()
    for row in db.fetchall(conn, "SELECT id, path FROM projects"):
        if exclude_id and row["id"] == exclude_id:
            continue
        if str(Path(row["path"]).resolve()).lower() == norm:
            raise OrchError("already_exists", f"project path already registered: {path}")


def _check_default_agent(agent_id, home):
    if agent_id:
        load_agent(agent_id, home)


def _insert_project(conn, name, path, kind, base_ref, setup_cmd, verify_cmd, default_agent):
    project_id = new_id("proj")
    conn.execute(
        "INSERT INTO projects (id, name, path, kind, base_ref, setup_cmd, verify_cmd, default_agent, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            project_id, redact(name), str(Path(path).resolve()), kind, base_ref,
            redact(setup_cmd) if setup_cmd else None,
            redact(verify_cmd) if verify_cmd else None,
            default_agent, now_iso(),
        ),
    )
    return get_project(conn, project_id)


def _project_payload(project):
    payload = {"project": project}
    for key in ("id", "name", "path", "kind", "base_ref", "default_agent"):
        payload[key] = project[key]
    return payload


def add_project(conn, home, args):
    path = Path(args.path)
    if not path.exists() or not path.is_dir():
        raise OrchError("invalid_argument", f"path must be an existing directory: {args.path}")
    path = path.resolve()
    kind = args.kind
    if kind not in ("git", "folder"):
        raise OrchError("invalid_argument", f"invalid kind: {kind}")
    name = validate_project_name(args.name) if args.name else validate_project_name(path.name)
    base_ref = args.base_ref
    if kind == "folder":
        if base_ref:
            raise OrchError("invalid_argument", "folder project does not accept --base-ref")
    else:
        inside = run_git(["rev-parse", "--is-inside-work-tree"], cwd=path, timeout=30)
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            raise OrchError("invalid_argument", f"path is not a git work tree: {path}")
        top = run_git(["rev-parse", "--show-toplevel"], cwd=path, timeout=30)
        top_path = top.stdout.strip() if top.returncode == 0 else ""
        if not top_path or str(Path(top_path).resolve()).lower() != str(path).lower():
            raise OrchError(
                "invalid_argument", f"git project path must be repository root: {path}",
            )
        if not base_ref:
            head = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path, timeout=30)
            detected = head.stdout.strip() if head.returncode == 0 else ""
            if not detected or detected == "HEAD":
                raise OrchError("invalid_argument", "detached HEAD; pass --base-ref explicitly")
            base_ref = detected
        verify = run_git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], cwd=path, timeout=30)
        if verify.returncode != 0:
            raise OrchError("invalid_argument", f"base ref not found: {base_ref}")
    _check_unique(conn, name, path)
    _check_default_agent(args.default_agent, home)
    project = _insert_project(
        conn, name, path, kind, base_ref, args.setup_cmd, args.verify_cmd, args.default_agent,
    )
    return _project_payload(project)


def create_project(conn, home, args):
    name = validate_project_name(args.name)
    parent = Path(args.parent)
    if not parent.is_absolute():
        raise OrchError("invalid_argument", "parent must be an absolute path")
    if not parent.exists() or not parent.is_dir():
        raise OrchError("invalid_argument", f"parent directory does not exist: {parent}")
    target = parent / name
    if target.exists():
        if not target.is_dir() or any(target.iterdir()):
            raise OrchError("target_not_empty", f"target exists and is not an empty directory: {target}")
    kind = args.kind
    if kind not in ("git", "folder"):
        raise OrchError("invalid_argument", f"invalid kind: {kind}")
    _check_unique(conn, name, target)
    _check_default_agent(args.default_agent, home)
    target.mkdir(parents=True, exist_ok=True)
    base_ref = None
    if kind == "git":
        init = run_git(["init", "-b", "main"], cwd=target, timeout=60)
        if init.returncode != 0:
            raise OrchError("git_init_failed", init.stderr.strip() or "git init failed")
        commit = run_git(
            ["-c", "user.name=orch", "-c", "user.email=orch@local",
             "commit", "--allow-empty", "-m", "chore: initial commit"],
            cwd=target, timeout=60,
        )
        if commit.returncode != 0:
            raise OrchError("git_init_failed", commit.stderr.strip() or "initial commit failed")
        base_ref = "main"
    project = _insert_project(
        conn, name, target, kind, base_ref, args.setup_cmd, args.verify_cmd, args.default_agent,
    )
    return _project_payload(project)


def update_project(conn, home, args):
    name_opt = getattr(args, "name", None)
    base_ref_opt = getattr(args, "base_ref", None)
    setup_cmd_opt = getattr(args, "setup_cmd", None)
    verify_cmd_opt = getattr(args, "verify_cmd", None)
    default_agent_opt = getattr(args, "default_agent", None)
    if all(
        value is None
        for value in (name_opt, base_ref_opt, setup_cmd_opt, verify_cmd_opt, default_agent_opt)
    ):
        raise OrchError("invalid_argument", "at least one project field must be provided")
    project = get_project(conn, args.project_id)
    updates = {}
    if name_opt is not None:
        name = validate_project_name(name_opt)
        _check_unique(conn, name, project["path"], exclude_id=project["id"])
        updates["name"] = redact(name)
    if base_ref_opt is not None:
        if project["kind"] != "git":
            raise OrchError("invalid_argument", "folder project does not accept --base-ref")
        ref = base_ref_opt.strip()
        if not ref:
            raise OrchError("invalid_argument", "base ref must not be empty")
        try:
            verify = run_git(
                ["rev-parse", "--verify", f"{ref}^{{commit}}"],
                cwd=project["path"], timeout=30,
            )
        except OSError:
            verify = None
        if verify is None or verify.returncode != 0:
            raise OrchError("invalid_argument", f"base ref not found: {ref}")
        updates["base_ref"] = ref
    if setup_cmd_opt is not None:
        setup_cmd = setup_cmd_opt.strip()
        updates["setup_cmd"] = redact(setup_cmd) if setup_cmd else None
    if verify_cmd_opt is not None:
        verify_cmd = verify_cmd_opt.strip()
        updates["verify_cmd"] = redact(verify_cmd) if verify_cmd else None
    if default_agent_opt is not None:
        default_agent = default_agent_opt.strip()
        if not default_agent:
            updates["default_agent"] = None
        else:
            load_agent(default_agent, home)
            updates["default_agent"] = default_agent
    assignments = ", ".join(f"{column} = ?" for column in updates)
    conn.execute(
        f"UPDATE projects SET {assignments} WHERE id = ?",
        (*updates.values(), project["id"]),
    )
    return _project_payload(get_project(conn, project["id"]))


def remove_project(conn, project_id):
    conn.execute("BEGIN IMMEDIATE")
    try:
        project = get_project(conn, project_id)
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE project_id = ?", (project_id,),
        ).fetchone()["c"]
        if count:
            raise OrchError(
                "project_in_use",
                f"project still has {count} task(s): {project_id}",
            )
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    return {"removed": True, "id": project["id"], "name": project["name"], "ok": True}


def list_projects(conn):
    rows = db.fetchall(conn, "SELECT * FROM projects ORDER BY created_at, id")
    return {"projects": rows}
