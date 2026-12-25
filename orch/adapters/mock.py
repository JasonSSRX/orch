import sys

from ..util import app_root
from .base import AgentAdapter


class MockAdapter(AgentAdapter):
    kind = "mock"

    def map_permissions(self, permission):
        return permission

    def probe(self):
        return {"available": True, "version": "0.1.0", "error": None}

    def _spec(self, argv, stdin=None, extra_env=None):
        root = str(app_root())
        spec = super()._spec(argv, stdin=stdin, extra_env=extra_env)
        spec["env"]["PYTHONPATH"] = root
        return spec

    def build_new(self, task, turn, prompt, cwd):
        argv = [
            sys.executable, "-m", "orch.mock_exec",
            "--permission", str(task.get("permission")),
            "--resume", "",
        ]
        return self._spec(argv, stdin=prompt)

    def build_resume(self, task, turn, prompt, cwd, session_id):
        argv = [
            sys.executable, "-m", "orch.mock_exec",
            "--permission", str(task.get("permission")),
            "--resume", str(session_id),
        ]
        return self._spec(argv, stdin=prompt)
