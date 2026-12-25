from ..errors import OrchError
from .base import AgentAdapter


class OpencodeAdapter(AgentAdapter):
    kind = "opencode"

    def map_permissions(self, permission):
        mapping = {
            "read-only": ["--agent", "plan"],
            "workspace-write": ["--auto"],
        }
        if permission not in mapping:
            raise OrchError("unsupported_permission", f"opencode cannot map permission {permission}")
        return list(mapping[permission])

    def _base_args(self, permission):
        args = list(self.command) + ["run", "--format", "json"]
        model = self.config.get("model")
        if isinstance(model, str) and model.strip():
            args += ["--model", model.strip()]
        args += self.map_permissions(permission)
        return args

    def build_new(self, task, turn, prompt, cwd):
        argv = self._base_args(task.get("permission"))
        return self._spec(argv, stdin=prompt)

    def build_resume(self, task, turn, prompt, cwd, session_id):
        args = list(self.command) + ["run", "--format", "json", "--session", session_id]
        model = self.config.get("model")
        if isinstance(model, str) and model.strip():
            args += ["--model", model.strip()]
        args += self.map_permissions(task.get("permission"))
        return self._spec(args, stdin=prompt)
