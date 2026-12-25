import copy

from .generic import validate_generic_config

COMMON_ENV_ALLOWLIST = [
    "DEEPSEEK_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
]
PROXY_ENV_ALLOWLIST = [
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
]

BUILTIN_AGENT_ORDER = ["codex", "trae", "opencode", "dsh", "mock"]

BASE_LIMITS = {"global": 3, "default_agent_concurrency": 1}
AGENT_DEFAULT_LIMITS = {"codex": 3, "trae": 1, "opencode": 1, "dsh": 1, "mock": 3}

BUILTIN_AGENT_DEFAULTS = {
    "codex": {
        "id": "codex",
        "kind": "codex",
        "command": "codex",
        "enabled": True,
        "capabilities": ["exec_json", "resume", "read_only", "workspace_write", "full_access"],
        "env_allowlist": list(COMMON_ENV_ALLOWLIST),
    },
    "trae": {
        "id": "trae",
        "kind": "trae",
        "command": "traecli",
        "enabled": True,
        "capabilities": ["exec_json", "resume", "read_only", "workspace_write"],
        "env_allowlist": list(PROXY_ENV_ALLOWLIST),
        "ephemeral": True,
    },
    "opencode": {
        "id": "opencode",
        "kind": "opencode",
        "command": "opencode",
        "enabled": True,
        "capabilities": ["exec_json", "resume", "read_only", "workspace_write"],
        "env_allowlist": list(COMMON_ENV_ALLOWLIST),
    },
    "dsh": {
        "id": "dsh",
        "kind": "dsh",
        "command": "dsh",
        "enabled": True,
        "capabilities": ["exec_json", "resume", "read_only", "workspace_write"],
        "env_allowlist": list(COMMON_ENV_ALLOWLIST),
        "permission_map": {"read-only": "read-only", "workspace-write": "workspace-write"},
    },
    "mock": {
        "id": "mock",
        "kind": "mock",
        "builtin": True,
        "enabled": True,
        "capabilities": ["exec_json", "resume", "read_only", "workspace_write"],
        "env_allowlist": [],
    },
}

INITIAL_AGENT_ID = "mock"

AGENT_CONFIG_VALIDATORS = {
    "generic": validate_generic_config,
}

COMMAND_PREFLIGHT_SOURCES = frozenset({"builtin", "generic"})


def default_limits():
    limits = dict(BASE_LIMITS)
    for agent_id in BUILTIN_AGENT_ORDER:
        if agent_id in AGENT_DEFAULT_LIMITS:
            limits[agent_id] = AGENT_DEFAULT_LIMITS[agent_id]
    return limits


def default_initial_agent():
    return copy.deepcopy(BUILTIN_AGENT_DEFAULTS[INITIAL_AGENT_ID])


def validate_agent_config(kind, data):
    validator = AGENT_CONFIG_VALIDATORS.get(kind)
    if validator is not None:
        validator(data)


def source_needs_command_preflight(source):
    return source in COMMAND_PREFLIGHT_SOURCES
