import os
import re

SENSITIVE_NAME_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)", re.IGNORECASE)
REDACT_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{8,}", re.IGNORECASE),
    re.compile(r"api[_-]?key\s*[:=]\s*\S{8,}", re.IGNORECASE),
]
REDACTED = "[REDACTED]"
MINIMAL_ENV_KEYS = (
    "PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "TEMP", "TMP",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "PROGRAMDATA", "OS", "USERNAME", "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL", "PYTHONIOENCODING", "PYTHONUTF8",
    "PYTHONNOUSERSITE",
)


def secret_values():
    found = set()
    for name, value in os.environ.items():
        if isinstance(value, str) and len(value) >= 8 and SENSITIVE_NAME_RE.search(name):
            found.add(value)
    return sorted(found, key=len, reverse=True)


def redact(text):
    if text is None:
        return text
    if not isinstance(text, str):
        text = str(text)
    out = text
    for value in secret_values():
        if value and value in out:
            out = out.replace(value, REDACTED)
    for pattern in REDACT_PATTERNS:
        out = pattern.sub(REDACTED, out)
    return out


def redact_obj(obj):
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


def minimal_env():
    env = {}
    lowered = {key.lower(): value for key, value in os.environ.items()}
    for key in MINIMAL_ENV_KEYS:
        value = lowered.get(key.lower())
        if value is not None:
            env[key] = value
    return env


def agent_env(agent_cfg=None):
    env = minimal_env()
    allow = (agent_cfg or {}).get("env_allowlist")
    if isinstance(allow, list):
        lowered = {key.lower(): value for key, value in os.environ.items()}
        for name in allow:
            if isinstance(name, str) and name:
                value = lowered.get(name.lower())
                if value is not None:
                    env[name] = value
    if not env.get("PYTHONUTF8"):
        env["PYTHONUTF8"] = "1"
    if not env.get("PYTHONIOENCODING"):
        env["PYTHONIOENCODING"] = "utf-8"
    return env
