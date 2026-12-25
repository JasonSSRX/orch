from ..errors import OrchError
from .base import AgentAdapter

DEFAULT_PERMISSION_MAP = {
    "read-only": "read-only",
    "workspace-write": "workspace-write",
}


class DshAdapter(AgentAdapter):
    kind = "dsh"

    def map_permissions(self, permission):
        mapping = self.config.get("permission_map") or DEFAULT_PERMISSION_MAP
        if permission not in mapping:
            raise OrchError("unsupported_permission", f"dsh has no preset for permission {permission}")
        return str(mapping[permission])

    def build_new(self, task, turn, prompt, cwd):
        preset = self.map_permissions(task.get("permission"))
        argv = list(self.command) + [
            "--profile", "headless", "--json",
            "--permission-mode", preset, "--approval-policy", "never",
        ]
        return self._spec(argv, stdin=prompt)

    def build_resume(self, task, turn, prompt, cwd, session_id):
        preset = self.map_permissions(task.get("permission"))
        argv = list(self.command) + [
            "--profile", "headless", "--json",
            "--permission-mode", preset, "--approval-policy", "never",
            "--session-id", session_id,
        ]
        return self._spec(argv, stdin=prompt)
