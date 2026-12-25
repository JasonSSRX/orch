import json
import re
import shutil
from pathlib import Path

from ..errors import OrchError
from ..security import agent_env
from ..util import run_process
from .base import AgentAdapter, PERMISSION_CAPABILITY, validate_session_id

GENERIC_CAPABILITIES = ("exec_json", "resume", "read_only", "workspace_write", "full_access")
PERMISSION_KEYS = ("read-only", "workspace-write", "full-access")
ALLOWED_OUTPUT_MODES = ("jsonl", "json", "text")
PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
NEW_PLACEHOLDERS = ("cwd", "permission")
RESUME_PLACEHOLDERS = ("cwd", "permission", "session_id")


def _is_str_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _check_placeholders(item, allowed, field):
    for name in PLACEHOLDER_RE.findall(item):
        if name not in allowed:
            raise ValueError(f"{field} contains unknown placeholder {{{name}}}")


def _validate_permission_map(config, capabilities):
    declared = {
        permission for permission, capability in PERMISSION_CAPABILITY.items()
        if capability in capabilities
    }
    mapping = config.get("permission_map")
    if mapping is None:
        mapping = {}
    if not isinstance(mapping, dict):
        raise ValueError("permission_map must be a table")
    for key, value in mapping.items():
        if key not in PERMISSION_KEYS:
            raise ValueError(f"permission_map has unknown key: {key}")
        if isinstance(value, str):
            if not value.strip():
                raise ValueError(f"permission_map.{key} must be a non-empty string or list")
        elif isinstance(value, list):
            if not value or not all(isinstance(item, str) and item.strip() for item in value):
                raise ValueError(
                    f"permission_map.{key} must be a non-empty list of non-empty strings"
                )
        else:
            raise ValueError(f"permission_map.{key} must be a non-empty string or list")
    missing = sorted(declared - set(mapping))
    if missing:
        raise ValueError(
            f"permission_map missing entries for capabilities: {', '.join(missing)}"
        )
    extra = sorted(set(mapping) - declared)
    if extra:
        raise ValueError(
            f"permission_map entries without capability: {', '.join(extra)}"
        )
    return mapping


def validate_generic_config(config):
    if not isinstance(config, dict):
        raise ValueError("generic agent config must be a table")
    command = config.get("command")
    if isinstance(command, str):
        if not command.strip():
            raise ValueError("command must be a non-empty string or list")
        command_items = [command]
    elif isinstance(command, list):
        if not command or not all(isinstance(item, str) for item in command):
            raise ValueError("command must be a non-empty string or list")
        if not command[0].strip():
            raise ValueError("command must be a non-empty string or list")
        command_items = command
    else:
        raise ValueError("command must be a non-empty string or list")
    for item in command_items:
        if PLACEHOLDER_RE.search(item):
            raise ValueError("command must not contain {placeholder} tokens")

    prompt_mode = config.get("prompt_mode", "stdin")
    if prompt_mode != "stdin":
        raise ValueError('prompt_mode must be "stdin"')

    capabilities = config.get("capabilities")
    if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
        raise ValueError("capabilities must be a list of strings")
    for capability in capabilities:
        if capability not in GENERIC_CAPABILITIES:
            raise ValueError(f"unknown capability: {capability}")
    if "exec_json" not in capabilities:
        raise ValueError('generic capabilities must include "exec_json"')

    mapping = _validate_permission_map(config, capabilities)
    has_list_mapping = any(isinstance(value, list) for value in mapping.values())

    args_new = config.get("args_new")
    if not _is_str_list(args_new):
        raise ValueError("args_new must be a list of strings")
    for item in args_new:
        _check_placeholders(item, NEW_PLACEHOLDERS, "args_new")
        if item != "{permission}" and "{permission}" in item and has_list_mapping:
            raise ValueError(
                "args_new embeds {permission} in a string but a permission_map value is a list"
            )

    args_resume = config.get("args_resume")
    has_resume = "resume" in capabilities
    if args_resume is not None:
        if not _is_str_list(args_resume):
            raise ValueError("args_resume must be a list of strings")
        for item in args_resume:
            _check_placeholders(item, RESUME_PLACEHOLDERS, "args_resume")
            if item != "{permission}" and "{permission}" in item and has_list_mapping:
                raise ValueError(
                    "args_resume embeds {permission} in a string but a permission_map value is a list"
                )
    if has_resume:
        if not isinstance(args_resume, list) or not any(
            "{session_id}" in item for item in args_resume
        ):
            raise ValueError("resume capability requires args_resume with a {session_id} placeholder")

    probe_args = config.get("probe_args")
    if probe_args is not None and not _is_str_list(probe_args):
        raise ValueError("probe_args must be a list of strings")

    output_mode = config.get("output_mode", "jsonl")
    if output_mode not in ALLOWED_OUTPUT_MODES:
        raise ValueError("output_mode must be one of jsonl, json, text")

    session_id_json = config.get("session_id_json")
    final_message_json = config.get("final_message_json")
    for field, value in (
        ("session_id_json", session_id_json), ("final_message_json", final_message_json),
    ):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{field} must be a non-empty dot path string")
    session_id_regex = config.get("session_id_regex")
    if session_id_regex is not None:
        if not isinstance(session_id_regex, str) or not session_id_regex:
            raise ValueError("session_id_regex must be a non-empty regex string")
        try:
            re.compile(session_id_regex)
        except re.error as exc:
            raise ValueError(f"session_id_regex is invalid: {exc}") from exc
    if has_resume and not (session_id_json or session_id_regex):
        raise ValueError("resume capability requires session_id_json or session_id_regex")
    return config


def _extract_path(obj, path):
    if not isinstance(path, str) or not path.strip():
        return None
    node = obj
    for part in path.strip().split("."):
        if isinstance(node, dict):
            if part not in node:
                return None
            node = node[part]
        elif isinstance(node, list):
            if not part.isdigit():
                return None
            index = int(part)
            if index < 0 or index >= len(node):
                return None
            node = node[index]
        else:
            return None
    return node


def _safe_session_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    try:
        validate_session_id(value)
    except OrchError:
        return None
    return value


def _pick_group(match):
    if match.lastindex and match.group(1) is not None:
        return match.group(1)
    return match.group(0)


class GenericAdapter(AgentAdapter):
    kind = "generic"

    def __init__(self, config, cfg=None):
        data = dict(config or {})
        try:
            validate_generic_config(data)
        except ValueError as exc:
            raise OrchError("config_invalid", str(exc)) from exc
        super().__init__(data, cfg)

    def map_permissions(self, permission):
        mapping = self.config.get("permission_map") or {}
        if permission not in mapping:
            raise OrchError(
                "unsupported_permission",
                f"{self.id} has no mapping for permission {permission}",
            )
        value = mapping[permission]
        return list(value) if isinstance(value, list) else value

    def _expand(self, template, cwd, mapped, session_id, allow_session_id):
        result = []
        for item in template or []:
            if not isinstance(item, str):
                raise OrchError("config_invalid", "generic args must be strings")
            if item == "{permission}":
                if isinstance(mapped, list):
                    result.extend(str(value) for value in mapped)
                else:
                    result.append(str(mapped))
                continue

            def replace(match):
                name = match.group(1)
                if name == "cwd":
                    return "" if cwd is None else str(cwd)
                if name == "permission":
                    if isinstance(mapped, list):
                        raise OrchError(
                            "config_invalid",
                            "{permission} embedded in a string requires a scalar mapping",
                        )
                    return str(mapped)
                if name == "session_id" and allow_session_id:
                    return "" if session_id is None else str(session_id)
                raise OrchError("config_invalid", f"unknown placeholder {{{name}}}")

            result.append(PLACEHOLDER_RE.sub(replace, item))
        return result

    def build_new(self, task, turn, prompt, cwd):
        permission = task.get("permission") or "workspace-write"
        mapped = self.map_permissions(permission)
        args = self._expand(self.config.get("args_new") or [], cwd, mapped, None, False)
        return self._spec(list(self.command) + args, stdin=prompt)

    def build_resume(self, task, turn, prompt, cwd, session_id):
        permission = task.get("permission") or "workspace-write"
        mapped = self.map_permissions(permission)
        template = self.config.get("args_resume")
        if not isinstance(template, list):
            raise OrchError("unsupported_resume", f"agent {self.id} does not support resume")
        args = self._expand(template, cwd, mapped, session_id, True)
        return self._spec(list(self.command) + args, stdin=prompt)

    def _executable_exists(self, exe):
        if not isinstance(exe, str) or not exe.strip():
            return False
        if "/" in exe or "\\" in exe:
            return Path(exe).is_file()
        return shutil.which(exe) is not None

    def probe(self):
        if not self.command:
            return {"available": False, "version": None, "error": "command_not_found"}
        if not self._executable_exists(self.command[0]):
            return {"available": False, "version": None, "error": "command_not_found"}
        probe_args = self.config.get("probe_args")
        if probe_args is None:
            probe_args = ["--version"]
        if not isinstance(probe_args, list):
            probe_args = ["--version"]
        if not probe_args:
            return {"available": True, "version": None, "error": None}
        try:
            code, stdout, stderr, timed_out = run_process(
                list(self.command) + [str(arg) for arg in probe_args],
                timeout=10, env=agent_env(self.config), text=True,
            )
        except Exception as exc:
            return {"available": False, "version": None, "error": str(exc)[:300]}
        if timed_out:
            return {"available": False, "version": None, "error": "timeout"}
        if code != 0:
            detail = (stderr or stdout or "").strip()
            error = f"exit_{code}"
            if detail:
                error = f"{error}: {detail[:200]}"
            return {"available": False, "version": None, "error": error[:300]}
        out = (stdout or "").strip() or (stderr or "").strip()
        version = out.splitlines()[0].strip()[:160] if out else None
        return {"available": True, "version": version, "error": None}

    def _regex_session(self, pattern, texts):
        try:
            compiled = re.compile(pattern)
        except re.error:
            return None
        for text in texts:
            match = compiled.search(text)
            if match:
                return _safe_session_id(_pick_group(match))
        return None

    def _apply_extractors(self, base, objs, raw_lines, raw_text):
        final_message = base.get("final_message") or ""
        final_path = self.config.get("final_message_json")
        if final_path:
            for obj in reversed(objs):
                value = _extract_path(obj, final_path)
                if isinstance(value, str) and value.strip():
                    final_message = value
                    break
        session_path = self.config.get("session_id_json")
        session_regex = self.config.get("session_id_regex")
        if session_path:
            found = None
            for obj in objs:
                value = _extract_path(obj, session_path)
                if isinstance(value, str) and value.strip():
                    found = value
                    break
            if found is not None:
                session_id = _safe_session_id(found)
            elif session_regex:
                session_id = self._regex_session(session_regex, raw_lines)
            else:
                session_id = None
        elif session_regex:
            session_id = self._regex_session(session_regex, raw_lines)
        else:
            session_id = _safe_session_id(base.get("session_id"))
        return {
            "events": base.get("events") or [],
            "session_id": session_id,
            "final_message": final_message,
            "raw_text": raw_text,
        }

    def _parse_jsonl(self, lines):
        base = super().parse_stream(lines)
        objs = []
        for line in lines:
            text = line.rstrip("\r\n")
            if not text.strip():
                continue
            try:
                objs.append(json.loads(text))
            except Exception:
                continue
        return self._apply_extractors(base, objs, lines, base.get("raw_text") or "")

    def _parse_json(self, lines):
        text = "\n".join(line.rstrip("\r\n") for line in lines).strip()
        obj = None
        if text:
            try:
                obj = json.loads(text)
            except Exception:
                obj = None
        if obj is None:
            base = super().parse_stream(lines)
            objs = []
            for line in lines:
                chunk = line.rstrip("\r\n")
                if not chunk.strip():
                    continue
                try:
                    objs.append(json.loads(chunk))
                except Exception:
                    continue
            return self._apply_extractors(base, objs, lines, base.get("raw_text") or "")
        base = super().parse_stream([text])
        return self._apply_extractors(base, [obj], [text], text)

    def _parse_text(self, lines):
        final_message = "\n".join(line.rstrip("\r\n") for line in lines).strip()
        events = [{"event": "message", "text": final_message}] if final_message else []
        session_id = None
        pattern = self.config.get("session_id_regex")
        if pattern:
            session_id = self._regex_session(pattern, [final_message])
        return {
            "events": events,
            "session_id": session_id,
            "final_message": final_message,
            "raw_text": final_message,
        }

    def parse_stream(self, raw_lines):
        lines = [str(line) for line in (raw_lines or []) if line is not None]
        mode = self.config.get("output_mode") or "jsonl"
        if mode == "text":
            parsed = self._parse_text(lines)
        elif mode == "json":
            parsed = self._parse_json(lines)
        else:
            parsed = self._parse_jsonl(lines)
        return self._finalize(parsed)

    def _finalize(self, parsed):
        session_id = _safe_session_id(parsed.get("session_id"))
        events = [
            event for event in (parsed.get("events") or [])
            if not (isinstance(event, dict) and event.get("event") == "session")
        ]
        return {
            "events": events,
            "session_id": session_id,
            "final_message": parsed.get("final_message") or "",
            "raw_text": parsed.get("raw_text") or "",
        }

    def extract_session_id(self, events):
        return None
