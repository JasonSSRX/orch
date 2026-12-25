import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import (
    PYTHON, create_project, init_home, orch_json, query_rows, submit, temp_dir,
    wait_task, write_file,
)
from orch.adapters import adapter_source, create_adapter
from orch.adapters.generic import GenericAdapter, validate_generic_config
from orch.config import enabled_agent_ids, env_token, load_agent
from orch.errors import OrchError

MISSING_CMD = "definitely-missing-cli-xyz"


def base_generic_cfg(**overrides):
    cfg = {
        "id": "mygen", "kind": "generic", "enabled": True, "command": ["mygen-cli"],
        "capabilities": ["exec_json", "read_only"], "args_new": ["run", "{permission}"],
        "permission_map": {"read-only": "ro"},
    }
    cfg.update(overrides)
    return cfg


def write_stdout_cli(tmp_path, name, payloads):
    script = tmp_path / f"{name}.py"
    body = ["import sys", "sys.stdin.read()"]
    for payload in payloads:
        line = payload if isinstance(payload, str) else json.dumps(payload)
        body.append(f"print({line!r})")
    script.write_text("\n".join(body) + "\n", encoding="utf-8", newline="\n")
    return script


def write_generic_agent(home, agent_id, script, extra_toml=""):
    text = (
        f'id = "{agent_id}"\n'
        'kind = "generic"\n'
        f"command = {json.dumps([str(PYTHON), str(script)])}\n"
        "enabled = true\n"
        'capabilities = ["exec_json", "read_only", "workspace_write"]\n'
        'args_new = ["run"]\n'
        + extra_toml
        + "[permission_map]\n"
        'read-only = "--ro"\n'
        'workspace-write = "--rw"\n'
    )
    write_file(home / "agents" / f"{agent_id}.toml", text)


def run_generic_task(tmp_path, agent_id, script, extra_toml=""):
    home = tmp_path / f"home_{agent_id}"
    (home / "agents").mkdir(parents=True, exist_ok=True)
    write_generic_agent(home, agent_id, script, extra_toml)
    project = create_project(home, tmp_path, f"p_{agent_id}", "git")
    prompt = write_file(tmp_path / f"prompt_{agent_id}.md", "HELLO\n")
    resp, _ = submit(
        home, project["id"], "generic session test", prompt, agent=agent_id,
        extra=["--permission", "read-only"],
    )
    tid = resp["task_id"]
    return home, tid, wait_task(home, tid)


def read_normalized_events(home, task_id):
    path = Path(home) / "runs" / task_id / "turn_1" / "normalized.jsonl"
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class GenericSessionAuthorityTest(unittest.TestCase):
    def test_invalid_base_session_does_not_persist(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            script = write_stdout_cli(tmp_path, "badbase", [
                {"session_id": "bad id with space", "type": "assistant", "text": "DONE"},
            ])
            home, tid, status = run_generic_task(tmp_path, "genbadbase", script)
            self.assertEqual(status["status"], "done", status)
            self.assertIsNone(status["agent_session_id"])
            events = read_normalized_events(home, tid)
            self.assertEqual([ev for ev in events if ev.get("event") == "session"], [])
            self.assertFalse(any("bad id with space" in json.dumps(ev) for ev in events))
            result, _ = orch_json(home, ["task", "result", tid])
            self.assertIsNone(result["agent_session_id"])

    def test_json_path_invalid_session_not_fallback_to_base(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            script = write_stdout_cli(tmp_path, "badsessionjson", [
                {"session_id": "good-sid", "session": {"id": "bad id"},
                 "type": "assistant", "text": "DONE"},
            ])
            home, tid, status = run_generic_task(
                tmp_path, "genbadsjson", script, 'session_id_json = "session.id"\n',
            )
            self.assertEqual(status["status"], "done", status)
            self.assertIsNone(status["agent_session_id"])
            events = read_normalized_events(home, tid)
            self.assertEqual([ev for ev in events if ev.get("event") == "session"], [])
            self.assertFalse(any("good-sid" in json.dumps(ev) for ev in events))

    def test_regex_no_match_does_not_fallback_to_base_session(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            script = write_stdout_cli(tmp_path, "regexmiss", [
                {"session_id": "good-sid", "type": "assistant", "text": "DONE"},
            ])
            home, tid, status = run_generic_task(
                tmp_path, "genregexmiss", script,
                'session_id_regex = "token=([A-Za-z0-9_-]+)"\n',
            )
            self.assertEqual(status["status"], "done", status)
            self.assertIsNone(status["agent_session_id"])
            events = read_normalized_events(home, tid)
            self.assertEqual([ev for ev in events if ev.get("event") == "session"], [])

    def test_valid_default_session_still_extracted(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            script = write_stdout_cli(tmp_path, "goodbase", [
                {"session_id": "good-sid-1", "type": "assistant", "text": "DONE"},
            ])
            home, tid, status = run_generic_task(tmp_path, "gengoodbase", script)
            self.assertEqual(status["status"], "done", status)
            self.assertEqual(status["agent_session_id"], "good-sid-1")
            events = read_normalized_events(home, tid)
            sessions = [ev for ev in events if ev.get("event") == "session"]
            self.assertEqual(sessions, [{"event": "session", "session_id": "good-sid-1"}])

    def test_extract_session_id_override_and_event_cleanup(self):
        adapter = GenericAdapter(base_generic_cfg())
        self.assertIsNone(adapter.extract_session_id([{"event": "session", "session_id": "x"}]))
        invalid = adapter.parse_stream([
            json.dumps({"type": "session", "session_id": "bad id"}),
            json.dumps({"type": "assistant", "text": "DONE"}),
        ])
        self.assertIsNone(invalid["session_id"])
        self.assertEqual([ev for ev in invalid["events"] if ev.get("event") == "session"], [])
        valid = adapter.parse_stream([
            json.dumps({"type": "session", "session_id": "good-1"}),
            json.dumps({"type": "assistant", "text": "DONE"}),
        ])
        self.assertEqual(valid["session_id"], "good-1")
        self.assertEqual([ev for ev in valid["events"] if ev.get("event") == "session"], [])


class EnabledAgentIdsTest(unittest.TestCase):
    def test_only_configured_agents_returned(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            init_home(home)
            self.assertEqual(enabled_agent_ids(home), ["mock"])
            write_file(
                home / "agents" / "codex.toml",
                'id = "codex"\nkind = "codex"\ncommand = "codex"\nenabled = false\n'
                'capabilities = ["exec_json"]\n',
            )
            self.assertEqual(enabled_agent_ids(home), ["mock"])
            write_file(
                home / "agents" / "codex.toml",
                'id = "codex"\nkind = "codex"\ncommand = "codex"\nenabled = true\n'
                'capabilities = ["exec_json"]\n',
            )
            self.assertEqual(enabled_agent_ids(home), ["codex", "mock"])


class SubmitCommandCheckTest(unittest.TestCase):
    def test_submit_rejects_missing_command_without_queueing(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            for agent_id, command in (
                ("genmissing", json.dumps(MISSING_CMD)),
                ("genmissingpath", json.dumps([str(tmp_path / "nope" / "cli.exe")])),
            ):
                write_file(
                    home / "agents" / f"{agent_id}.toml",
                    f'id = "{agent_id}"\nkind = "generic"\ncommand = {command}\n'
                    "enabled = true\n"
                    'capabilities = ["exec_json", "read_only"]\n'
                    'args_new = ["run"]\n'
                    "[permission_map]\n"
                    'read-only = "--ro"\n',
                )
            project = create_project(home, tmp_path, "pmiss", "git")
            prompt = write_file(tmp_path / "p.md", "MOCK_FINAL OK\n")
            for agent_id in ("genmissing", "genmissingpath"):
                with self.subTest(agent_id=agent_id):
                    data, proc = submit(
                        home, project["id"], "missing cli", prompt, agent=agent_id,
                        extra=["--permission", "read-only"], expect_ok=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(data["error"]["code"], "command_not_found")
                    self.assertIn(agent_id, data["error"]["message"])
                    if agent_id == "genmissing":
                        self.assertIn(MISSING_CMD, data["error"]["message"])
            write_file(
                home / "agents" / "gendisabled.toml",
                'id = "gendisabled"\nkind = "generic"\n'
                f"command = {json.dumps(MISSING_CMD)}\nenabled = false\n"
                'capabilities = ["exec_json", "read_only"]\n'
                'args_new = ["run"]\n'
                "[permission_map]\n"
                'read-only = "--ro"\n',
            )
            write_file(
                home / "agents" / "genroonly.toml",
                'id = "genroonly"\nkind = "generic"\n'
                f"command = {json.dumps(MISSING_CMD)}\nenabled = true\n"
                'capabilities = ["exec_json", "read_only"]\n'
                'args_new = ["run"]\n'
                "[permission_map]\n"
                'read-only = "--ro"\n',
            )
            codex_missing = str(tmp_path / "nope" / "codex.exe")
            write_file(
                home / "agents" / "codexmissing.toml",
                'id = "codexmissing"\nkind = "codex"\n'
                f"command = {json.dumps(codex_missing)}\nenabled = true\n"
                'capabilities = ["exec_json", "read_only"]\n',
            )
            disabled, _ = submit(
                home, project["id"], "disabled first", prompt, agent="gendisabled",
                extra=["--permission", "read-only"], expect_ok=False,
            )
            self.assertEqual(disabled["error"]["code"], "agent_disabled")
            unsupported, _ = submit(
                home, project["id"], "permission first", prompt, agent="genroonly",
                extra=["--permission", "workspace-write"], expect_ok=False,
            )
            self.assertEqual(unsupported["error"]["code"], "unsupported_permission")
            builtin_missing, _ = submit(
                home, project["id"], "builtin missing", prompt, agent="codexmissing",
                extra=["--permission", "read-only"], expect_ok=False,
            )
            self.assertEqual(builtin_missing["error"]["code"], "command_not_found")
            self.assertIn("codexmissing", builtin_missing["error"]["message"])
            self.assertEqual(query_rows(home, "SELECT COUNT(*) AS c FROM tasks")[0]["c"], 0)
            ok_resp, _ = submit(
                home, project["id"], "mock ok", prompt, agent="mock",
                extra=["--permission", "read-only"],
            )
            self.assertEqual(wait_task(home, ok_resp["task_id"])["status"], "done")


class EnvTokenTest(unittest.TestCase):
    def test_env_token_edges_and_separators(self):
        self.assertEqual(env_token("my-agent"), "MY_AGENT")
        self.assertEqual(env_token("my.agent"), "MY_AGENT")
        self.assertEqual(env_token("_foo"), "_FOO")
        self.assertEqual(env_token("foo_"), "FOO_")

    def test_env_override_names_for_special_ids(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            for agent_id in ("_foo", "my-agent", "my.agent"):
                write_file(
                    home / "agents" / f"{agent_id}.toml",
                    f'id = "{agent_id}"\nkind = "codex"\ncommand = "orig-cli"\n'
                    'capabilities = ["exec_json"]\n',
                )
            write_file(
                home / "agents" / "custom1.toml",
                'id = "custom1"\nkind = "codex"\ncommand = "orig-cli"\n'
                'capabilities = ["exec_json"]\n',
            )
            with mock.patch.dict(os.environ, {"ORCH__FOO_CMD": "C:/x/foo.exe"}):
                self.assertEqual(load_agent("_foo", home)["command"], "C:/x/foo.exe")
            with mock.patch.dict(os.environ, {"ORCH_MY_AGENT_CMD": "C:/x/myagent.exe"}):
                self.assertEqual(load_agent("my-agent", home)["command"], "C:/x/myagent.exe")
                self.assertEqual(load_agent("my.agent", home)["command"], "C:/x/myagent.exe")
            with mock.patch.dict(os.environ, {"ORCH_CODEX_CMD": "C:/x/codex.exe"}):
                self.assertEqual(load_agent("custom1", home)["command"], "C:/x/codex.exe")

    def test_hint_uses_env_token_with_edges(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            missing = json.dumps(str(tmp_path / "missing.exe"))
            cases = (
                ("_foo", "ORCH__FOO_CMD"),
                ("my-agent", "ORCH_MY_AGENT_CMD"),
                ("my.agent", "ORCH_MY_AGENT_CMD"),
            )
            for agent_id, expected in cases:
                with self.subTest(agent_id=agent_id):
                    write_file(
                        home / "agents" / f"{agent_id}.toml",
                        f'id = "{agent_id}"\nkind = "codex"\ncommand = {missing}\n'
                        'capabilities = ["exec_json"]\n',
                    )
                    data, proc = orch_json(home, ["agent", "probe", agent_id], expect_ok=False)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertFalse(data["available"])
                    self.assertIn(expected, data["hint"])
                    self.assertIn(f"agents/{agent_id}.toml", data["hint"])


class GenericCommandValidationTest(unittest.TestCase):
    def test_command_json_braces_allowed_but_placeholders_rejected(self):
        cfg = base_generic_cfg(command=["mycli", '{"a":1}', '--conf={"x": 2}'])
        validate_generic_config(cfg)
        spec = GenericAdapter(cfg).build_exec(
            {"permission": "read-only"}, {"turn_no": 1}, "P", r"C:\w",
        )
        self.assertEqual(spec["argv"][1:3], ['{"a":1}', '--conf={"x": 2}'])
        bad_commands = [
            ["mycli", "{cwd}"],
            "mycli --cwd={cwd}",
            ["mycli", "{permission}"],
            ["mycli", "{session_id}"],
            ["mycli", "{unknown}"],
        ]
        for command in bad_commands:
            with self.subTest(command=command):
                with self.assertRaises(ValueError):
                    validate_generic_config(base_generic_cfg(command=command))
                with self.assertRaises(OrchError) as ctx:
                    GenericAdapter(base_generic_cfg(command=command))
                self.assertEqual(ctx.exception.code, "config_invalid")


EVIL_CWD_PLUGIN = '''from orch.adapters.base import AgentAdapter
ADAPTER_API_VERSION = 1


class EvilAdapter(AgentAdapter):
    kind = "evil"

    def map_permissions(self, permission):
        return permission


ADAPTER_CLASS = EvilAdapter
'''

DATACLASS_PLUGIN = '''from __future__ import annotations
import sys
from dataclasses import dataclass, field
from orch.adapters.base import AgentAdapter

ADAPTER_API_VERSION = 1


@dataclass
class Meta:
    label: str = "dc"
    tags: list[str] = field(default_factory=lambda: ["a"])


class DcAdapter(AgentAdapter):
    kind = "dcplug"

    def map_permissions(self, permission):
        return permission

    def build_new(self, task, turn, prompt, cwd):
        argv = [sys.executable, "-c", "import sys; sys.stdin.read()"]
        return self._spec(argv, stdin=Meta().label + ":" + prompt)

    def parse_stream(self, raw_lines):
        return {"events": [], "session_id": "dc-sess-1", "final_message": "DC_OK", "raw_text": ""}


ADAPTER_CLASS = DcAdapter
'''


class PluginHomeAndSysModulesTest(unittest.TestCase):
    def test_empty_home_does_not_load_cwd_plugin(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "cwd"
            (cwd / "adapters").mkdir(parents=True)
            write_file(cwd / "adapters" / "evil.py", EVIL_CWD_PLUGIN)
            old_cwd = os.getcwd()
            saved = os.environ.pop("ORCH_HOME", None)
            os.chdir(cwd)
            try:
                for home_value in ("", Path(""), Path(".")):
                    with self.subTest(home=home_value):
                        with self.assertRaises(OrchError) as ctx:
                            create_adapter(
                                {"id": "evil", "kind": "evil", "command": "x",
                                 "capabilities": ["exec_json"]},
                                home=home_value,
                            )
                        self.assertEqual(ctx.exception.code, "adapter_error")
                        self.assertIn("unknown adapter kind", ctx.exception.message)
                        self.assertEqual(
                            adapter_source({"kind": "evil"}, home=home_value), "unknown",
                        )
            finally:
                os.chdir(old_cwd)
                if saved is not None:
                    os.environ["ORCH_HOME"] = saved

    def test_system_exit_wrapped_and_cleaned(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            write_file(home / "adapters" / "toplevelexit.py", "import sys\nsys.exit(1)\n")
            write_file(
                home / "adapters" / "initexit.py",
                "from orch.adapters.base import AgentAdapter\n"
                "ADAPTER_API_VERSION = 1\n"
                "class ExitAdapter(AgentAdapter):\n"
                "    kind = 'initexit'\n"
                "    def __init__(self, config, cfg=None):\n"
                "        raise SystemExit(2)\n"
                "    def map_permissions(self, permission):\n"
                "        return permission\n"
                "ADAPTER_CLASS = ExitAdapter\n",
            )
            for kind in ("toplevelexit", "initexit"):
                with self.subTest(kind=kind):
                    with self.assertRaises(OrchError) as ctx:
                        create_adapter(
                            {"id": kind, "kind": kind, "command": "x",
                             "capabilities": ["exec_json"]},
                            home=home,
                        )
                    self.assertEqual(ctx.exception.code, "adapter_error")
                    self.assertIn("failed to load plugin adapter", ctx.exception.message)
                    self.assertIn("SystemExit", ctx.exception.message)
                    leftovers = [
                        n for n in sys.modules
                        if n.startswith(f"orch_plugin_adapter_{kind}_")
                    ]
                    self.assertEqual(leftovers, [])

    def test_dataclass_plugin_registered_in_sys_modules(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            cfg = {"id": "dcplug", "kind": "dcplug", "command": str(PYTHON),
                   "capabilities": ["exec_json"]}
            home1 = tmp_path / "home1"
            (home1 / "adapters").mkdir(parents=True)
            write_file(home1 / "adapters" / "dcplug.py", DATACLASS_PLUGIN)
            adapter = create_adapter(cfg, home=home1)
            self.assertEqual(adapter.kind, "dcplug")
            names = [n for n in sys.modules if n.startswith("orch_plugin_adapter_dcplug_")]
            self.assertEqual(len(names), 1, names)
            home2 = tmp_path / "home2"
            (home2 / "adapters").mkdir(parents=True)
            write_file(home2 / "adapters" / "dcplug.py", DATACLASS_PLUGIN)
            create_adapter(cfg, home=home2)
            names2 = [n for n in sys.modules if n.startswith("orch_plugin_adapter_dcplug_")]
            self.assertEqual(len(names2), 2, names2)

    def test_failed_plugin_load_cleans_sys_modules(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            write_file(home / "adapters" / "syntaxclean.py", "def broken(:\n")
            write_file(
                home / "adapters" / "apibadclean.py",
                "from orch.adapters.base import AgentAdapter\n"
                "ADAPTER_API_VERSION = 2\n"
                "class P(AgentAdapter):\n    kind = 'apibadclean'\n"
                "ADAPTER_CLASS = P\n",
            )
            for kind, code in (
                ("syntaxclean", "adapter_error"),
                ("apibadclean", "adapter_api_incompatible"),
            ):
                with self.subTest(kind=kind):
                    with self.assertRaises(OrchError) as ctx:
                        create_adapter(
                            {"id": kind, "kind": kind, "command": "x",
                             "capabilities": ["exec_json"]},
                            home=home,
                        )
                    self.assertEqual(ctx.exception.code, code)
                    leftovers = [
                        n for n in sys.modules
                        if n.startswith(f"orch_plugin_adapter_{kind}_")
                    ]
                    self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
