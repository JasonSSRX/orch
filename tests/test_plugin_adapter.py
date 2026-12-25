import json
import os
import unittest
from pathlib import Path

from helpers import PYTHON, create_project, orch_json, submit, temp_dir, wait_task, write_file
from orch.adapters import adapter_source, create_adapter
from orch.errors import OrchError

PLUG_COMMAND = json.dumps(str(PYTHON))
PLUG_AGENT_TOML = (
    'id = "{id}"\n'
    'kind = "{kind}"\n'
    "command = {command}\n"
    'enabled = true\n'
    'capabilities = ["exec_json", "read_only", "workspace_write"]\n'
)


def minimal_plugin(kind="myplug", api_line="ADAPTER_API_VERSION = 1", class_kind=None):
    cls_kind = kind if class_kind is None else class_kind
    lines = [
        "import sys",
        "from orch.adapters.base import AgentAdapter",
    ]
    if api_line:
        lines.append(api_line)
    lines += [
        "",
        "class PlugAdapter(AgentAdapter):",
    ]
    if cls_kind != "":
        lines.append(f"    kind = {cls_kind!r}")
    lines += [
        "    def map_permissions(self, permission):",
        "        return permission",
        "",
        "    def probe(self):",
        '        return {"available": True, "version": "plug 0.1", "error": None}',
        "",
        "    def build_new(self, task, turn, prompt, cwd):",
        '        argv = [sys.executable, "-c", "import sys; print(sys.stdin.read().strip())"]',
        "        return self._spec(argv, stdin=prompt)",
        "",
        "    def parse_stream(self, raw_lines):",
        '        return {"events": [{"event": "message", "text": "PLUGIN_OK"}],',
        '                "session_id": "plug-sess-1", "final_message": "PLUGIN_OK",',
        '                "raw_text": ""}',
        "",
        "ADAPTER_CLASS = PlugAdapter",
        "",
    ]
    return "\n".join(lines)


def plugin_cfg(kind, agent_id=None):
    return {
        "id": agent_id or kind,
        "kind": kind,
        "command": "unused",
        "capabilities": ["exec_json", "read_only", "workspace_write"],
    }


class PluginAdapterTest(unittest.TestCase):
    def test_plugin_loads_without_orch_home_and_runs_task(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "adapters").mkdir(parents=True)
            (home / "agents").mkdir(parents=True)
            write_file(home / "adapters" / "myplug.py", minimal_plugin())
            write_file(
                home / "agents" / "myplug.toml",
                PLUG_AGENT_TOML.format(id="myplug", kind="myplug", command=PLUG_COMMAND),
            )
            saved = os.environ.pop("ORCH_HOME", None)
            try:
                adapter = create_adapter(plugin_cfg("myplug"), home=home)
            finally:
                if saved is not None:
                    os.environ["ORCH_HOME"] = saved
            self.assertEqual(adapter.kind, "myplug")
            self.assertEqual(adapter.probe()["version"], "plug 0.1")
            listed, _ = orch_json(home, ["agent", "list"])
            info = {a["id"]: a for a in listed["agents"]}["myplug"]
            self.assertEqual(info["source"], "plugin")
            self.assertEqual(info["kind"], "myplug")

            project = create_project(home, tmp_path, "pplug", "git")
            prompt = write_file(tmp_path / "p.md", "PLUGIN_PROMPT\n")
            resp, _ = submit(
                home, project["id"], "plugin task", prompt, agent="myplug",
                extra=["--permission", "read-only"],
            )
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "done", status)
            result, _ = orch_json(home, ["task", "result", resp["task_id"]])
            self.assertEqual(result["final_message"].strip(), "PLUGIN_OK")
            self.assertEqual(result["agent_session_id"], "plug-sess-1")

    def test_plugin_without_class_kind_uses_config_kind(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            write_file(home / "adapters" / "myplug.py", minimal_plugin(class_kind=""))
            adapter = create_adapter(plugin_cfg("myplug"), home=home)
            self.assertEqual(type(adapter).__name__, "PlugAdapter")
            self.assertEqual(adapter.config["kind"], "myplug")

    def test_plugin_with_unused_missing_command_probe_and_submit(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "adapters").mkdir(parents=True)
            (home / "agents").mkdir(parents=True)
            write_file(home / "adapters" / "myplug.py", minimal_plugin())
            write_file(
                home / "agents" / "myplug.toml",
                PLUG_AGENT_TOML.format(
                    id="myplug", kind="myplug", command=json.dumps("unused"),
                ),
            )
            probe, proc = orch_json(home, ["agent", "probe", "myplug"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(probe["available"])
            self.assertEqual(probe["version"], "plug 0.1")
            project = create_project(home, tmp_path, "punused", "git")
            prompt = write_file(tmp_path / "p.md", "PLUGIN_PROMPT\n")
            resp, _ = submit(
                home, project["id"], "plugin missing cmd", prompt, agent="myplug",
                extra=["--permission", "read-only"],
            )
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "done", status)
            result, _ = orch_json(home, ["task", "result", resp["task_id"]])
            self.assertEqual(result["final_message"].strip(), "PLUGIN_OK")
            self.assertEqual(result["agent_session_id"], "plug-sess-1")

    def test_missing_or_mismatched_api_version(self):
        variants = [
            ("missing", None),
            ("wrong_int", "ADAPTER_API_VERSION = 2"),
            ("wrong_type", 'ADAPTER_API_VERSION = "1"'),
            ("bool_value", "ADAPTER_API_VERSION = True"),
        ]
        for name, api_line in variants:
            with self.subTest(case=name), temp_dir() as tmp:
                home = Path(tmp)
                (home / "adapters").mkdir(parents=True)
                write_file(home / "adapters" / "myplug.py", minimal_plugin(api_line=api_line))
                with self.assertRaises(OrchError) as ctx:
                    create_adapter(plugin_cfg("myplug"), home=home)
                self.assertEqual(ctx.exception.code, "adapter_api_incompatible")

    def test_broken_plugin_wrapped_and_isolated(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            (home / "agents").mkdir(parents=True)
            write_file(home / "adapters" / "syntaxbad.py", "def broken(:\n")
            write_file(
                home / "adapters" / "importbad.py",
                "raise RuntimeError('boom sk-secret-1234567890')\n",
            )
            write_file(home / "adapters" / "good.py", minimal_plugin(kind="good"))
            write_file(
                home / "agents" / "good.toml",
                PLUG_AGENT_TOML.format(id="good", kind="good", command=PLUG_COMMAND),
            )
            for kind, expected_type in (("syntaxbad", "SyntaxError"), ("importbad", "RuntimeError")):
                with self.subTest(kind=kind):
                    with self.assertRaises(OrchError) as ctx:
                        create_adapter(plugin_cfg(kind), home=home)
                    self.assertEqual(ctx.exception.code, "adapter_error")
                    self.assertIn("failed to load plugin adapter", ctx.exception.message)
                    self.assertIn(expected_type, ctx.exception.message)
                    self.assertNotIn("sk-secret-1234567890", ctx.exception.message)
            good = create_adapter(plugin_cfg("good"), home=home)
            self.assertEqual(good.kind, "good")
            mock_adapter = create_adapter({"id": "mock", "kind": "mock", "capabilities": ["exec_json"]}, home=home)
            self.assertEqual(mock_adapter.kind, "mock")
            listed, proc = orch_json(home, ["agent", "list"])
            self.assertEqual(proc.returncode, 0)
            by_id = {a["id"]: a for a in listed["agents"]}
            self.assertEqual(by_id["good"]["source"], "plugin")
            self.assertNotIn("syntaxbad", by_id)

    def test_adapter_class_validation_and_unknown_kind(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            write_file(
                home / "adapters" / "noclass.py",
                "from orch.adapters.base import AgentAdapter\nADAPTER_API_VERSION = 1\n",
            )
            write_file(home / "adapters" / "notsub.py", "ADAPTER_API_VERSION = 1\nADAPTER_CLASS = int\n")
            write_file(home / "adapters" / "mismatch.py", minimal_plugin(kind="other"))
            for kind in ("noclass", "notsub", "mismatch"):
                with self.subTest(kind=kind):
                    with self.assertRaises(OrchError) as ctx:
                        create_adapter(plugin_cfg(kind), home=home)
                    self.assertEqual(ctx.exception.code, "adapter_error")
            with self.assertRaises(OrchError) as ctx:
                create_adapter(plugin_cfg("nope"), home=home)
            self.assertEqual(ctx.exception.code, "adapter_error")
            self.assertIn("unknown adapter kind: nope", ctx.exception.message)

    def test_builtin_and_generic_take_priority_over_plugin_files(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            for name in ("codex", "mock", "generic"):
                write_file(
                    home / "adapters" / f"{name}.py",
                    "raise RuntimeError('builtin must not load plugin file')\n",
                )
            codex_cfg = {
                "id": "codex", "kind": "codex", "command": ["codex.cmd"],
                "capabilities": ["exec_json", "read_only"],
            }
            adapter = create_adapter(codex_cfg, home=home)
            self.assertEqual(type(adapter).__name__, "CodexAdapter")
            self.assertEqual(adapter_source(codex_cfg, home), "builtin")
            mock_adapter = create_adapter({"id": "mock", "kind": "mock", "capabilities": ["exec_json"]}, home=home)
            self.assertEqual(mock_adapter.kind, "mock")
            generic_cfg = {
                "id": "gen", "kind": "generic", "command": ["gen-cli"],
                "capabilities": ["exec_json"], "args_new": [], "permission_map": {},
            }
            generic_adapter = create_adapter(generic_cfg, home=home)
            self.assertEqual(generic_adapter.kind, "generic")
            self.assertEqual(adapter_source(generic_cfg, home), "generic")

    def test_bad_plugin_not_requested_does_not_affect_commands(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            (home / "agents").mkdir(parents=True)
            write_file(home / "adapters" / "broken.py", "def nope(:\n")
            write_file(home / "adapters" / "myplug.py", minimal_plugin())
            write_file(
                home / "agents" / "myplug.toml",
                PLUG_AGENT_TOML.format(id="myplug", kind="myplug", command=PLUG_COMMAND),
            )
            listed, proc = orch_json(home, ["agent", "list"])
            self.assertEqual(proc.returncode, 0)
            sources = {a["id"]: a["source"] for a in listed["agents"]}
            self.assertEqual(sources, {"mock": "builtin", "myplug": "plugin"})
            probe, _ = orch_json(home, ["agent", "probe", "myplug"])
            self.assertTrue(probe["available"])
            doctor, proc2 = orch_json(home, ["doctor"])
            self.assertEqual(proc2.returncode, 0)
            self.assertTrue(doctor["ok"])
            self.assertEqual(adapter_source(plugin_cfg("broken"), home), "plugin")

    def test_illegal_kind_rejected(self):
        with temp_dir() as tmp:
            home = Path(tmp)
            (home / "adapters").mkdir(parents=True)
            for kind in ("../x", "a/b", "a\\b", "a b", ""):
                with self.subTest(kind=kind):
                    with self.assertRaises(OrchError) as ctx:
                        create_adapter(
                            {"id": "x", "kind": kind, "command": "x", "capabilities": ["exec_json"]},
                            home=home,
                        )
                    self.assertEqual(ctx.exception.code, "adapter_error")
                    self.assertEqual(adapter_source({"kind": kind}, home), "unknown")


if __name__ == "__main__":
    unittest.main()
