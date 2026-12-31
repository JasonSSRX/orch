import os
import json
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT, temp_dir
from orch.adapters import create_adapter
from orch.config import load_agent


class WorkBuddyExampleTest(unittest.TestCase):
    example_path = ROOT / "examples" / "agents" / "workbuddy.toml"

    def test_example_toml_contract(self):
        text = self.example_path.read_text(encoding="utf-8")
        self.assertNotIn("E:\\", text)
        self.assertNotIn("E:/", text)
        self.assertNotIn("_" + "handoff", text)
        raw = tomllib.loads(text)

        self.assertEqual(raw["id"], "workbuddy")
        self.assertEqual(raw["kind"], "generic")
        self.assertEqual(raw["command"], "codebuddy")
        self.assertTrue(raw["enabled"])
        self.assertEqual(
            raw["capabilities"],
            ["exec_json", "resume", "read_only", "workspace_write", "full_access"],
        )
        self.assertEqual(raw["prompt_mode"], "stdin")
        self.assertEqual(
            raw["args_new"],
            ["-p", "--output-format", "json", "{permission}"],
        )
        self.assertEqual(
            raw["args_resume"],
            [
                "-p", "--output-format", "json", "{permission}",
                "--resume", "{session_id}",
            ],
        )
        self.assertEqual(raw["probe_args"], ["--version"])
        self.assertEqual(raw["output_mode"], "json")
        self.assertEqual(raw["session_id_json"], "session_id")
        self.assertEqual(
            raw["session_id_regex"], r'"session_id"\s*:\s*"([^"]+)"'
        )
        self.assertEqual(raw["final_message_json"], "result")
        self.assertEqual(
            raw["env_allowlist"],
            [
                "CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_BASE_URL",
                "CODEBUDDY_CONFIG_DIR", "CODEBUDDY_MODEL", "CODEBUDDY_BIG_SLOW_MODEL",
                "CODEBUDDY_SMALL_FAST_MODEL", "CODEBUDDY_INTERNET_ENVIRONMENT",
                "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
                "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
            ],
        )
        self.assertNotIn("CODEBUDDY_IS_SANDBOX", raw["env_allowlist"])
        self.assertEqual(
            raw["permission_map"],
            {
                "read-only": ["--permission-mode", "plan"],
                "workspace-write": [
                    "--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read"
                ],
                "full-access": ["--permission-mode", "bypassPermissions"],
            },
        )

    def test_load_without_path_and_build_exec_specs(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            agents = home / "agents"
            agents.mkdir(parents=True)
            agents.joinpath("workbuddy.toml").write_text(
                self.example_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"PATH": ""}):
                os.environ.pop("ORCH_WORKBUDDY_CMD", None)
                os.environ.pop("ORCH_GENERIC_CMD", None)
                loaded = load_agent("workbuddy", home)

            self.assertEqual(loaded["command"], "codebuddy")
            adapter = create_adapter(loaded, home=home)
            cwd = str(tmp_path)
            read_only = adapter.build_exec(
                {"id": "workbuddy-test", "permission": "read-only"},
                {"turn_no": 1},
                "READ ONLY PROMPT",
                cwd,
            )
            self.assertEqual(read_only["stdin"], "READ ONLY PROMPT")
            self.assertEqual(
                read_only["argv"],
                [
                    "codebuddy", "-p", "--output-format", "json",
                    "--permission-mode", "plan",
                ],
            )

            task = {"id": "workbuddy-test", "permission": "workspace-write"}
            first = adapter.build_exec(task, {"turn_no": 1}, "FIRST PROMPT", cwd)
            self.assertEqual(first["stdin"], "FIRST PROMPT")
            self.assertEqual(
                first["argv"],
                [
                    "codebuddy", "-p", "--output-format", "json",
                    "--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read",
                ],
            )

            resumed = adapter.build_exec(
                {**task, "agent_session_id": "session-1"},
                {"turn_no": 2},
                "RESUME PROMPT",
                cwd,
                resume=True,
            )
            self.assertEqual(resumed["stdin"], "RESUME PROMPT")
            self.assertEqual(
                resumed["argv"],
                [
                    "codebuddy", "-p", "--output-format", "json",
                    "--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read",
                    "--resume", "session-1",
                ],
            )

            full = adapter.build_exec(
                {**task, "permission": "full-access"}, {"turn_no": 1}, "FULL PROMPT", cwd
            )
            self.assertEqual(full["stdin"], "FULL PROMPT")
            self.assertEqual(
                full["argv"],
                [
                    "codebuddy", "-p", "--output-format", "json",
                    "--permission-mode", "bypassPermissions",
                ],
            )

    def test_parse_stream_supports_object_and_array_json(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            agents = home / "agents"
            agents.mkdir(parents=True)
            agents.joinpath("workbuddy.toml").write_text(
                self.example_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
            loaded = load_agent("workbuddy", home)
            adapter = create_adapter(loaded, home=home)

            parsed_object = adapter.parse_stream([
                json.dumps({"type": "result", "session_id": "sess-obj", "result": "OK"})
            ])
            self.assertEqual(parsed_object["session_id"], "sess-obj")
            self.assertEqual(parsed_object["final_message"], "OK")

            parsed_array = adapter.parse_stream([
                json.dumps([
                    {"type": "assistant", "content": "working"},
                    {"type": "result", "session_id": "sess-arr", "result": "DONE"},
                ])
            ])
            self.assertEqual(parsed_array["session_id"], "sess-arr")
            self.assertEqual(parsed_array["final_message"], "DONE")

    def test_command_override_precedence(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            agents = home / "agents"
            agents.mkdir(parents=True)
            agents.joinpath("workbuddy.toml").write_text(
                self.example_path.read_text(encoding="utf-8"), encoding="utf-8"
            )

            with mock.patch.dict(
                os.environ,
                {
                    "PATH": "",
                    "ORCH_WORKBUDDY_CMD": "workbuddy-override",
                    "ORCH_GENERIC_CMD": "generic-override",
                },
                clear=True,
            ):
                loaded = load_agent("workbuddy", home)
            self.assertEqual(loaded["command"], "workbuddy-override")

            with mock.patch.dict(
                os.environ, {"PATH": "", "ORCH_GENERIC_CMD": "generic-override"}, clear=True
            ):
                loaded = load_agent("workbuddy", home)
            self.assertEqual(loaded["command"], "generic-override")

            with mock.patch.dict(
                os.environ, {"PATH": "", "ORCH_CODEBUDDY_CMD": "codebuddy-override"}, clear=True
            ):
                loaded = load_agent("workbuddy", home)
            self.assertEqual(loaded["command"], "codebuddy")

    def test_probe_reports_missing_command_without_path(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            agents = home / "agents"
            agents.mkdir(parents=True)
            agents.joinpath("workbuddy.toml").write_text(
                self.example_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"PATH": ""}, clear=True):
                loaded = load_agent("workbuddy", home)
                adapter = create_adapter(loaded, home=home)
                result = adapter.probe()
            self.assertFalse(result["available"])
            self.assertEqual(result["error"], "command_not_found")


if __name__ == "__main__":
    unittest.main()
