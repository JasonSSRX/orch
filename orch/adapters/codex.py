from ..errors import OrchError
from .base import AgentAdapter


class CodexAdapter(AgentAdapter):
    kind = "codex"

    def map_permissions(self, permission):
        mapping = {
            "read-only": "read-only",
            "workspace-write": "workspace-write",
            "full-access": "danger-full-access",
        }
        if permission not in mapping:
            raise OrchError("unsupported_permission", f"codex cannot map permission {permission}")
        return mapping[permission]

    def build_new(self, task, turn, prompt, cwd):
        sandbox = self.map_permissions(task.get("permission"))
        argv = list(self.command) + [
            "exec", "--json", "--skip-git-repo-check", "--color", "never",
            "-c", "approval_policy=never", "-s", sandbox, "-C", cwd, "-",
        ]
        return self._spec(argv, stdin=prompt)

    def build_resume(self, task, turn, prompt, cwd, session_id):
        permission = task.get("permission") or "workspace-write"
        sandbox = self.map_permissions(permission)
        argv = list(self.command) + [
            "exec", "resume", "--json", "--skip-git-repo-check",
            "-c", f"sandbox_mode={sandbox}",
            "-c", "approval_policy=never",
            session_id, "-",
        ]
        return self._spec(argv, stdin=prompt)
