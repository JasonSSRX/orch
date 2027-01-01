import math
import os
import re
import shutil
import tomllib
from pathlib import Path

from .adapters import (
    BUILTIN_AGENT_ORDER,
    default_initial_agent,
    default_limits,
    validate_agent_config,
)
from .errors import OrchError
from .folder_ops import normalize_exclude_rule

MIN_PYTHON = (3, 11)
OUTPUT_DEFAULTS = {
    "capture_bytes": 8 * 1024 * 1024,
    "log_bytes": 32 * 1024 * 1024,
    "tool_bytes": 4 * 1024 * 1024,
}


def _default_home():
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "orch-data"
    return Path.home() / ".orch-data"


DEFAULT_HOME = _default_home()

DEFAULT_CONFIG = {
    "limits": default_limits(),
    "timeouts": {
        "task_sec": 1800,
        "setup_sec": 600,
        "verify_sec": 1200,
        "queue_poll_sec": 0.2,
        "queue_wait_sec": 0,
    },
    "advisor": {
        "provider": "rule",
        "mode": "shadow",
        "timeout_ms": 1500,
        "max_response_bytes": 4096,
        "active_fields": ["timeout_hint_sec"],
    },
    "git": {
        "snapshot_no_verify": True,
        "snapshot_no_gpg_sign": True,
    },
    "folders": {"readonly_mode": "copy", "exclude": []},
    "output": dict(OUTPUT_DEFAULTS),
    "cli": {"preview_chars": 6000},
    "retention": {
        "keep_days": 14,
        "keep_latest": 10,
        "auto_prune": True,
    },
}

CONFIG_TEMPLATE = """[limits]
{limits}

[timeouts]
task_sec = 1800
setup_sec = 600
verify_sec = 1200
queue_poll_sec = 0.2
queue_wait_sec = 0

[advisor]
provider = "rule"
mode = "shadow"
timeout_ms = 1500
max_response_bytes = 4096
active_fields = ["timeout_hint_sec"]

[git]
snapshot_no_verify = true
snapshot_no_gpg_sign = true

[folders]
readonly_mode = "copy"
exclude = []

[output]
capture_bytes = 8388608
log_bytes = 33554432
tool_bytes = 4194304

[cli]
preview_chars = 6000

[retention]
keep_days = 14
keep_latest = 10
auto_prune = true
""".format(limits="\n".join(
    f"{key} = {value}" for key, value in default_limits().items()
))


def _toml_str(value):
    return "'" + str(value).replace("'", "''") + "'"


def _toml_list(values):
    return "[" + ", ".join('"' + str(v) + '"' for v in values) + "]"


def agent_template(agent):
    lines = [
        f"id = \"{agent['id']}\"",
        f"kind = \"{agent['kind']}\"",
    ]
    if "command" in agent:
        lines.append(f"command = {_toml_str(agent['command'])}")
    if agent.get("builtin"):
        lines.append("builtin = true")
    lines.append(f"enabled = {'true' if agent.get('enabled', True) else 'false'}")
    lines.append(f"capabilities = {_toml_list(agent.get('capabilities', []))}")
    lines.append(f"env_allowlist = {_toml_list(agent.get('env_allowlist', []))}")
    if agent.get("ephemeral"):
        lines.append("ephemeral = true")
    if "permission_map" in agent:
        lines.append("")
        lines.append("[permission_map]")
        for key, value in agent["permission_map"].items():
            lines.append(f"{key} = \"{value}\"")
    return "\n".join(lines) + "\n"


def orch_home():
    raw = os.environ.get("ORCH_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return _default_home()


def _deep_merge(base, override):
    result = {}
    for key, value in base.items():
        if isinstance(value, dict):
            result[key] = _deep_merge(value, {})
        else:
            result[key] = value
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def ensure_home():
    home = orch_home()
    home.mkdir(parents=True, exist_ok=True)
    for sub in ("agents", "advisors", "models", "datasets", "runs", "worktrees"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    config_path = home / "config.toml"
    if not config_path.exists():
        config_path.write_text(CONFIG_TEMPLATE, encoding="utf-8", newline="\n")
    agents_dir = home / "agents"
    initial_agent = default_initial_agent()
    initial_agent_path = agents_dir / f"{initial_agent['id']}.toml"
    if not initial_agent_path.exists():
        initial_agent_path.write_text(
            agent_template(initial_agent), encoding="utf-8", newline="\n",
        )
    from . import db
    db.init_db(home)
    return home


def load_config(home=None):
    home = Path(home) if home else orch_home()
    path = home / "config.toml"
    data = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise OrchError("config_invalid", f"invalid config.toml: {exc}")
    cfg = _deep_merge(DEFAULT_CONFIG, data)
    _validate_config(cfg)
    return cfg


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _config_error(field, detail):
    raise OrchError("config_invalid", f"config field {field} {detail}")


def _validate_config(cfg):
    limits = cfg.get("limits")
    if not isinstance(limits, dict):
        _config_error("limits", "must be a table")
    for key, value in limits.items():
        if not _is_int(value) or value < 1:
            _config_error(f"limits.{key}", "must be an integer >= 1")
    timeouts = cfg.get("timeouts")
    if not isinstance(timeouts, dict):
        _config_error("timeouts", "must be a table")
    for key in ("task_sec", "setup_sec", "verify_sec"):
        value = timeouts.get(key)
        if not _is_number(value) or value <= 0:
            _config_error(f"timeouts.{key}", "must be a number > 0")
    poll = timeouts.get("queue_poll_sec")
    if not _is_number(poll) or poll <= 0:
        _config_error("timeouts.queue_poll_sec", "must be a number > 0")
    queue_wait = timeouts.get("queue_wait_sec", 0)
    if not _is_number(queue_wait):
        _config_error("timeouts.queue_wait_sec", "must be a finite number >= 0")
    try:
        queue_wait_value = float(queue_wait)
    except (OverflowError, TypeError, ValueError):
        _config_error("timeouts.queue_wait_sec", "must be a finite number >= 0")
    if not math.isfinite(queue_wait_value) or queue_wait_value < 0:
        _config_error("timeouts.queue_wait_sec", "must be a finite number >= 0")
    advisor = cfg.get("advisor")
    if not isinstance(advisor, dict):
        _config_error("advisor", "must be a table")
    provider = advisor.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        _config_error("advisor.provider", "must be a non-empty string")
    if advisor.get("mode") not in ("off", "shadow", "active"):
        _config_error("advisor.mode", 'must be one of "off", "shadow", "active"')
    for key in ("timeout_ms", "max_response_bytes"):
        value = advisor.get(key)
        if not _is_int(value) or value <= 0:
            _config_error(f"advisor.{key}", "must be an integer > 0")
    active_fields = advisor.get("active_fields")
    if not isinstance(active_fields, list) or not all(isinstance(x, str) for x in active_fields):
        _config_error("advisor.active_fields", "must be a list of strings")
    git_cfg = cfg.get("git")
    if not isinstance(git_cfg, dict):
        _config_error("git", "must be a table")
    for key in ("snapshot_no_verify", "snapshot_no_gpg_sign"):
        if not isinstance(git_cfg.get(key), bool):
            _config_error(f"git.{key}", "must be a boolean")
    folders = cfg.get("folders")
    if not isinstance(folders, dict):
        _config_error("folders", "must be a table")
    if folders.get("readonly_mode") not in ("copy", "hash"):
        _config_error("folders.readonly_mode", 'must be "copy" or "hash"')
    exclude = folders.get("exclude")
    if not isinstance(exclude, list) or not all(isinstance(x, str) for x in exclude):
        _config_error("folders.exclude", "must be a list of strings")
    for item in exclude:
        if normalize_exclude_rule(item) is None:
            _config_error("folders.exclude", "items must be non-empty strings")
    output = cfg.get("output")
    if not isinstance(output, dict):
        _config_error("output", "must be a table")
    for key in ("capture_bytes", "log_bytes", "tool_bytes"):
        value = output.get(key)
        if not _is_int(value) or value <= 0:
            _config_error(f"output.{key}", "must be a positive integer")
    cli = cfg.get("cli")
    if not isinstance(cli, dict):
        _config_error("cli", "must be a table")
    preview = cli.get("preview_chars")
    if not _is_int(preview) or preview < 1:
        _config_error("cli.preview_chars", "must be an integer >= 1")
    retention = cfg.get("retention")
    if not isinstance(retention, dict):
        _config_error("retention", "must be a table")
    keep_days = retention.get("keep_days")
    if not _is_int(keep_days) or keep_days < 1:
        _config_error("retention.keep_days", "must be an integer >= 1")
    keep_latest = retention.get("keep_latest")
    if not _is_int(keep_latest) or keep_latest < 0:
        _config_error("retention.keep_latest", "must be an integer >= 0")
    if not isinstance(retention.get("auto_prune"), bool):
        _config_error("retention.auto_prune", "must be a boolean")


def _valid_agent_id(agent_id):
    return (
        isinstance(agent_id, str) and bool(agent_id)
        and not agent_id.startswith(".")
        and all(c.isalnum() or c in "_-." for c in agent_id)
        and ".." not in agent_id
    )


def _read_agent_file(path):
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"invalid TOML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("agent config must be a table")
    agent_id = data.get("id", path.stem)
    if not _valid_agent_id(agent_id):
        raise ValueError(f"invalid agent id: {agent_id!r}")
    kind = data.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("kind must be a non-empty string")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(
        isinstance(item, str) for item in capabilities
    ):
        raise ValueError("capabilities must be a list of strings")
    if "env_allowlist" in data:
        allowlist = data["env_allowlist"]
        if not isinstance(allowlist, list) or not all(
            isinstance(item, str) for item in allowlist
        ):
            raise ValueError("env_allowlist must be a list of strings")
    if "builtin" in data and not isinstance(data["builtin"], bool):
        raise ValueError("builtin must be a boolean")
    command = data.get("command")
    if command is not None:
        valid_command = (
            (isinstance(command, str) and bool(command.strip()))
            or (
                isinstance(command, list) and bool(command)
                and all(isinstance(item, str) for item in command)
            )
        )
        if not valid_command:
            raise ValueError("command must be a non-empty string or list")
    elif not data.get("builtin", False):
        raise ValueError("command is required for non-builtin agents")
    data["id"] = agent_id
    data["enabled"] = enabled
    data["capabilities"] = list(capabilities)
    validate_agent_config(kind, data)
    data["_path"] = str(path)
    return data


_ENV_TOKEN_RE = re.compile(r"[^A-Za-z0-9_]+")


def env_token(value):
    return _ENV_TOKEN_RE.sub("_", str(value or "")).upper()


def _agent_cmd_env_names(agent_cfg):
    names = []
    for raw in (agent_cfg.get("id"), agent_cfg.get("kind")):
        if not isinstance(raw, str) or not raw.strip():
            continue
        token = env_token(raw)
        name = f"ORCH_{token}_CMD"
        if name not in names:
            names.append(name)
    return names


def _which_bare(token):
    if not isinstance(token, str) or not token.strip():
        return None
    if "/" in token or "\\" in token:
        return None
    try:
        return shutil.which(token)
    except Exception:
        return None


def resolve_agent_command(data):
    command = data.get("command")
    if command is None:
        return data
    override = None
    for name in _agent_cmd_env_names(data):
        value = os.environ.get(name)
        if isinstance(value, str) and value.strip():
            override = value.strip()
            break
    if override:
        if isinstance(command, list):
            data["command"] = [override] + [str(item) for item in command[1:]]
        else:
            data["command"] = override
        return data
    if isinstance(command, list) and command:
        resolved = _which_bare(str(command[0]))
        if resolved:
            data["command"] = [resolved] + [str(item) for item in command[1:]]
    elif isinstance(command, str):
        resolved = _which_bare(command)
        if resolved:
            data["command"] = resolved
    return data


def _order_agents(loaded):
    ordered = {}
    for agent_id in BUILTIN_AGENT_ORDER:
        if agent_id in loaded:
            ordered[agent_id] = loaded[agent_id]
    for agent_id in sorted(loaded):
        if agent_id not in ordered:
            ordered[agent_id] = loaded[agent_id]
    return ordered


def load_agents_report(home=None):
    home = Path(home) if home else orch_home()
    agents_dir = home / "agents"
    loaded = {}
    errors = []
    if agents_dir.is_dir():
        for path in sorted(agents_dir.glob("*.toml")):
            try:
                data = _read_agent_file(path)
            except ValueError as exc:
                errors.append(f"{path.name}: {exc}")
                continue
            data = resolve_agent_command(data)
            loaded[data["id"]] = data
    return _order_agents(loaded), errors


def load_agents(home=None):
    return load_agents_report(home)[0]


def load_agent(agent_id, home=None):
    if not _valid_agent_id(agent_id):
        raise OrchError("not_found", f"agent not found: {agent_id}")
    home = Path(home) if home else orch_home()
    path = home / "agents" / f"{agent_id}.toml"
    if path.is_file():
        try:
            data = _read_agent_file(path)
        except ValueError as exc:
            raise OrchError("config_invalid", f"{path.name}: {exc}") from exc
        if data["id"] == agent_id:
            return resolve_agent_command(data)
    agents = load_agents(home)
    if agent_id not in agents:
        raise OrchError("not_found", f"agent not found: {agent_id}")
    return agents[agent_id]


def enabled_agent_ids(home=None):
    return [
        agent_id for agent_id, cfg in load_agents(home).items()
        if cfg.get("enabled", True) and "exec_json" in (cfg.get("capabilities") or [])
    ]
