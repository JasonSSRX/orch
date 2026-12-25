from ..errors import OrchError
from .base import AgentAdapter


class TraeAdapter(AgentAdapter):
    kind = "trae"

    def map_permissions(self, permission):
        mapping = {"read-only": "read-only", "workspace-write": "workspace-write"}
        if permission not in mapping:
            raise OrchError("unsupported_permission", f"trae cannot map permission {permission}")
        return mapping[permission]

    def build_new(self, task, turn, prompt, cwd):
        mapped = self.map_permissions(task.get("permission"))
        args = ["exec"]
        if self.config.get("ephemeral"):
            args.append("--ephemeral")
        if mapped == "workspace-write":
            args += ["--permission-mode", "auto"]
        else:
            args += ["-s", mapped]
        args += [
            "--json", "--skip-git-repo-check", "--color", "never",
            "-C", cwd, "-",
        ]
        argv = list(self.command) + args
        return self._spec(argv, stdin=prompt)

    def build_resume(self, task, turn, prompt, cwd, session_id):
        permission = task.get("permission") or "workspace-write"
        mapped = self.map_permissions(permission)
        if mapped == "read-only":
            raise OrchError("unsupported_resume", "trae read-only resume is not supported")
        argv = list(self.command) + [
            "exec", "resume", "--json", "--skip-git-repo-check",
            "--permission-mode", "auto", session_id, "-",
        ]
        return self._spec(argv, stdin=prompt)

    def validate_resume(self, task):
        permission = task.get("permission") or "workspace-write"
        mapped = self.map_permissions(permission)
        if mapped == "read-only":
            raise OrchError("unsupported_resume", "trae read-only resume is not supported")
