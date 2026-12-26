import json
import re

from ..errors import OrchError
from ..security import agent_env
from ..util import run_process, wrap_command

SESSION_KEYS = (
    "session_id", "sessionId", "sessionID", "thread_id", "threadId", "threadID",
    "conversation_id", "conversationId", "conversationID", "run_id", "runId",
)
ASSISTANT_TYPES = {
    "assistant", "agent", "agent_message", "final", "result", "message", "text", "output_text",
}
PERMISSION_CAPABILITY = {
    "read-only": "read_only",
    "workspace-write": "workspace_write",
    "full-access": "full_access",
}
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
ADAPTER_API_VERSION = 1


def safe_session_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if SESSION_ID_RE.fullmatch(value) else None


def validate_session_id(session_id):
    normalized = safe_session_id(session_id)
    if normalized is None:
        raise OrchError("invalid_session_id", "invalid agent session id")
    return normalized


class AgentAdapter:
    kind = ""
    adapter_version = "0.1.0"

    def __init__(self, config, cfg=None):
        self.config = dict(config or {})
        self.cfg = cfg or {}
        self.id = str(self.config.get("id") or self.kind)
        command = self.config.get("command")
        if isinstance(command, str):
            self.command = [command]
        elif isinstance(command, list):
            self.command = [str(c) for c in command]
        else:
            self.command = []
        self.capabilities = list(self.config.get("capabilities") or [])

    def supports_permission(self, permission):
        capability = PERMISSION_CAPABILITY.get(permission)
        return bool(capability and capability in self.capabilities)

    def map_permissions(self, permission):
        raise OrchError("unsupported_permission", f"{self.kind} cannot map permission {permission}")

    def probe(self):
        if not self.command:
            return {"available": False, "version": None, "error": "command_not_configured"}
        try:
            code, stdout, stderr, timed_out = run_process(
                list(self.command) + ["--version"], timeout=10,
                env=agent_env(self.config), text=True,
            )
        except Exception as exc:
            return {"available": False, "version": None, "error": str(exc)[:300]}
        if timed_out:
            return {"available": False, "version": None, "error": "timeout"}
        if code != 0:
            return {"available": False, "version": None, "error": f"exit_{code}"}
        out = (stdout or "").strip() or (stderr or "").strip()
        version = out.splitlines()[0].strip()[:160] if out else None
        return {"available": True, "version": version, "error": None}

    def build_new(self, task, turn, prompt, cwd):
        raise OrchError("adapter_error", f"{self.kind} does not implement build_new")

    def build_resume(self, task, turn, prompt, cwd, session_id):
        raise OrchError("unsupported_resume", f"agent {self.id} does not support resume")

    def validate_resume(self, task):
        return None

    def build_exec(self, task, turn, prompt, cwd, resume=False):
        permission = task.get("permission") or "workspace-write"
        if not self.supports_permission(permission):
            raise OrchError(
                "unsupported_permission",
                f"agent {self.id} does not support permission {permission}",
            )
        if resume:
            session_id = task.get("agent_session_id") or turn.get("session_id")
            if not session_id:
                raise OrchError("session_missing", "task has no agent session id to resume")
            validate_session_id(session_id)
            spec = self.build_resume(task, turn, prompt, cwd, session_id)
        else:
            existing = task.get("agent_session_id") or turn.get("session_id")
            if existing:
                validate_session_id(existing)
            spec = self.build_new(task, turn, prompt, cwd)
        spec.setdefault("env", {})
        return spec

    def _spec(self, argv, stdin=None, extra_env=None):
        env = agent_env(self.config)
        if extra_env:
            env.update({k: str(v) for k, v in extra_env.items()})
        return {"argv": wrap_command(argv), "stdin": stdin, "env": env}

    def parse_stream(self, raw_lines):
        session_box = [None]
        all_texts = []
        assistant_texts = []
        raw_texts = []
        events = []
        session_emitted = False

        def walk(node, assistant_ctx=False, line_texts=None):
            if isinstance(node, dict):
                for key in SESSION_KEYS:
                    value = node.get(key)
                    if session_box[0] is None:
                        session_box[0] = safe_session_id(value)
                marker = node.get("type") or node.get("role") or node.get("event") or ""
                is_assistant = assistant_ctx or (
                    isinstance(marker, str) and marker.lower() in ASSISTANT_TYPES
                )
                local = []
                for key in ("text", "output_text", "delta", "result"):
                    value = node.get(key)
                    if isinstance(value, str) and value.strip():
                        local.append(value)
                content = node.get("content")
                if isinstance(content, str) and content.strip():
                    local.append(content)
                elif isinstance(content, list):
                    for item in content:
                        if isinstance(item, str) and item.strip():
                            local.append(item)
                message = node.get("message")
                if isinstance(message, str) and message.strip():
                    local.append(message)
                for text in local:
                    all_texts.append(text)
                    if is_assistant:
                        assistant_texts.append(text)
                    if line_texts is not None:
                        line_texts.append((text, is_assistant))
                for key, value in node.items():
                    if key in ("text", "output_text", "delta", "result", "content", "message") and isinstance(value, str):
                        continue
                    walk(value, is_assistant, line_texts)
            elif isinstance(node, list):
                for item in node:
                    walk(item, assistant_ctx, line_texts)

        for line in raw_lines:
            if line is None:
                continue
            text = str(line).rstrip("\r\n")
            if not text.strip():
                continue
            try:
                obj = json.loads(text)
            except Exception:
                raw_texts.append(text)
                events.append({"event": "raw", "text": text})
                continue
            line_texts = []
            walk(obj, False, line_texts)
            if session_box[0] and not session_emitted:
                events.append({"event": "session", "session_id": session_box[0]})
                session_emitted = True
            seen = set()
            for msg, _is_assistant in line_texts:
                if msg in seen:
                    continue
                seen.add(msg)
                events.append({"event": "message", "text": msg})

        if assistant_texts:
            final_message = assistant_texts[-1]
        elif all_texts:
            final_message = all_texts[-1]
        elif raw_texts:
            final_message = raw_texts[-1]
        else:
            final_message = ""
        return {
            "events": events,
            "session_id": session_box[0],
            "final_message": final_message,
            "raw_text": "\n".join(raw_texts),
        }

    def extract_session_id(self, events):
        box = [None]

        def walk(node):
            if box[0]:
                return
            if isinstance(node, dict):
                for key in SESSION_KEYS:
                    value = node.get(key)
                    candidate = safe_session_id(value)
                    if candidate is not None:
                        box[0] = candidate
                        return
                for value in node.values():
                    walk(value)
                    if box[0]:
                        return
            elif isinstance(node, list):
                for item in node:
                    walk(item)
                    if box[0]:
                        return

        walk(events)
        return box[0]

    def normalize_result(self, raw, exit_code):
        if isinstance(raw, dict):
            final = raw.get("final_message", "")
            session_id = raw.get("session_id")
        else:
            final = str(raw or "")
            session_id = None
        return {
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "final_message": final,
            "session_id": session_id,
        }
