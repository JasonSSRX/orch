import json
import re
import unittest
from pathlib import Path

from helpers import (
    PYTHON, orch_json, temp_dir, write_fake_cli, write_file,
)
from orch.adapters import create_adapter
from orch.adapters.base import AgentAdapter
from orch.errors import OrchError


def agent_cfg(kind, caps, command=None, **extra):
    cfg = {"id": kind, "kind": kind, "enabled": True, "capabilities": caps}
    if command is not None:
        cfg["command"] = command
    cfg.update(extra)
    return cfg


def cmd_tokens(command):
    prefix = 'cmd.exe /d /s /c "'
    if not (command.startswith(prefix) and command.endswith('"')):
        raise AssertionError(f"not a wrapped cmd command: {command!r}")
    inner = command[len(prefix):-1]
    return re.findall(r'"([^"]*)"', inner)


class AdapterBuildExecTest(unittest.TestCase):
    def test_codex_args_permissions_resume_stdin(self):
        cfg = agent_cfg(
            "codex", ["exec_json", "resume", "read_only", "workspace_write", "full_access"],
            ["codex.cmd"],
        )
        adapter = create_adapter(cfg)
        task = {"permission": "workspace-write", "agent_session_id": "sid-1", "id": "t"}
        spec = adapter.build_exec(task, {"turn_no": 1}, "PROMPT", r"C:\work", resume=False)
        self.assertEqual(spec["stdin"], "PROMPT")
        self.assertIsInstance(spec["argv"], str)
        self.assertTrue(spec["argv"].startswith('cmd.exe /d /s /c ""codex.cmd"'))
        inner = spec["argv"]
        tokens = cmd_tokens(inner)
        for token in ("exec", "--json", "--skip-git-repo-check", "--color", "never",
                      "-c", "approval_policy=never", "-s", "workspace-write",
                      "-C", r"C:\work", "-"):
            self.assertIn(token, tokens)
        full = adapter.build_exec({**task, "permission": "full-access"}, {"turn_no": 1}, "P", r"C:\w")
        self.assertIn("danger-full-access", cmd_tokens(full["argv"]))
        ro = adapter.build_exec({**task, "permission": "read-only"}, {"turn_no": 1}, "P", r"C:\w")
        self.assertIn('"-s" "read-only"', ro["argv"])
        resumed = adapter.build_exec(task, {"turn_no": 2}, "NEXT", r"C:\work", resume=True)
        self.assertEqual(resumed["stdin"], "NEXT")
        resumed_inner = resumed["argv"]
        resumed_tokens = cmd_tokens(resumed_inner)
        self.assertIn('"exec" "resume"', resumed_inner)
        for token in ("sid-1", "--json", "--skip-git-repo-check",
                      "-c", "sandbox_mode=workspace-write", "approval_policy=never"):
            self.assertIn(token, resumed_tokens)
        self.assertIn('"-c" "sandbox_mode=workspace-write"', resumed_inner)
        self.assertIn('"-c" "approval_policy=never"', resumed_inner)
        self.assertLess(
            resumed_inner.index("sandbox_mode=workspace-write"),
            resumed_inner.index("sid-1"),
        )
        for token in ("-s", "-C", "--color"):
            self.assertNotIn(token, resumed_tokens)
        self.assertNotIn("-s read-only", resumed_inner)

    def test_trae_args_and_capability_rejection(self):
        caps = ["exec_json", "resume", "read_only", "workspace_write"]
        adapter = create_adapter(agent_cfg("trae", caps, [r"E:\x\traecli.cmd"]))
        spec = adapter.build_exec({"permission": "read-only"}, {"turn_no": 1}, "P", r"C:\w")
        inner = spec["argv"]
        tokens = cmd_tokens(inner)
        self.assertIn("exec", inner)
        self.assertIn('"-s" "read-only"', inner)
        self.assertNotIn("--permission-mode", inner)
        self.assertIn("-C", tokens)
        self.assertIn('"--color" "never"', inner)
        self.assertNotIn("-a", tokens)
        self.assertNotIn("-a never", inner)
        self.assertNotIn("--ephemeral", inner)
        self.assertEqual(spec["stdin"], "P")
        ws = adapter.build_exec({"permission": "workspace-write"}, {"turn_no": 1}, "P", r"C:\w")
        ws_inner = ws["argv"]
        ws_tokens = cmd_tokens(ws_inner)
        self.assertIn('"--permission-mode" "auto"', ws_inner)
        self.assertNotIn("-s", ws_tokens)
        self.assertNotIn("-s workspace-write", ws_inner)
        self.assertIn("-C", ws_tokens)
        self.assertIn('"--color" "never"', ws_inner)
        self.assertNotIn("-a", ws_tokens)
        with self.assertRaises(OrchError) as ctx:
            adapter.build_exec({"permission": "full-access"}, {"turn_no": 1}, "P", r"C:\w")
        self.assertEqual(ctx.exception.code, "unsupported_permission")
        resumed = adapter.build_exec(
            {"permission": "workspace-write", "agent_session_id": "s9"},
            {"turn_no": 2}, "P", r"C:\w", resume=True,
        )
        resumed_inner = resumed["argv"]
        resumed_tokens = cmd_tokens(resumed_inner)
        self.assertIn('"exec" "resume"', resumed_inner)
        self.assertIn("--json", resumed_tokens)
        self.assertIn("--skip-git-repo-check", resumed_tokens)
        self.assertIn('"--permission-mode" "auto"', resumed_inner)
        self.assertIn("s9", resumed_tokens)
        for token in ("--color", "-s", "-C"):
            self.assertNotIn(token, resumed_tokens)
        self.assertEqual(resumed["stdin"], "P")
        with self.assertRaises(OrchError) as ro_resume:
            adapter.build_exec(
                {"permission": "read-only", "agent_session_id": "s9"},
                {"turn_no": 2}, "P", r"C:\w", resume=True,
            )
        self.assertEqual(ro_resume.exception.code, "unsupported_resume")
        with self.assertRaises(OrchError) as ro_validate:
            adapter.validate_resume({"permission": "read-only"})
        self.assertEqual(ro_validate.exception.code, "unsupported_resume")
        with self.assertRaises(OrchError) as full_validate:
            adapter.validate_resume({"permission": "full-access"})
        self.assertEqual(full_validate.exception.code, "unsupported_permission")
        adapter.validate_resume({"permission": "workspace-write"})
        eph = create_adapter(agent_cfg(
            "trae", caps, [r"E:\x\traecli.cmd"], ephemeral=True,
        ))
        eph_spec = eph.build_exec({"permission": "read-only"}, {"turn_no": 1}, "EPH", r"C:\w")
        eph_inner = eph_spec["argv"]
        self.assertIn("--ephemeral", eph_inner)
        self.assertIn("--json", eph_inner)
        self.assertIn('"-s" "read-only"', eph_inner)
        self.assertEqual(eph_spec["stdin"], "EPH")
        eph_ws = eph.build_exec({"permission": "workspace-write"}, {"turn_no": 1}, "EPH", r"C:\w")
        eph_ws_inner = eph_ws["argv"]
        self.assertIn("--ephemeral", eph_ws_inner)
        self.assertIn('"--permission-mode" "auto"', eph_ws_inner)
        self.assertNotIn("-s", cmd_tokens(eph_ws_inner))
        eph_resumed = eph.build_exec(
            {"permission": "workspace-write", "agent_session_id": "s9"},
            {"turn_no": 2}, "P", r"C:\w", resume=True,
        )
        eph_resumed_inner = eph_resumed["argv"]
        self.assertIn('"exec" "resume"', eph_resumed_inner)
        self.assertIn("--json", eph_resumed_inner)
        self.assertIn('"--permission-mode" "auto"', eph_resumed_inner)
        self.assertIn('"s9"', eph_resumed_inner)
        # capabilities without workspace_write must reject that permission
        limited = create_adapter(agent_cfg("trae", ["exec_json", "read_only"], [r"E:\x\t.cmd"]))
        with self.assertRaises(OrchError) as ctx2:
            limited.build_exec({"permission": "workspace-write"}, {"turn_no": 1}, "P", r"C:\w")
        self.assertEqual(ctx2.exception.code, "unsupported_permission")

    def test_opencode_args_prompt_via_stdin_and_resume(self):
        caps = ["exec_json", "resume", "read_only", "workspace_write"]
        adapter = create_adapter(agent_cfg("opencode", caps, [str(PYTHON), "fake.py"]))
        ro = adapter.build_exec({"permission": "read-only"}, {"turn_no": 1}, "HELLO", r"C:\w")
        self.assertEqual(ro["stdin"], "HELLO")
        self.assertNotIn("HELLO", ro["argv"])
        self.assertIn("--agent", ro["argv"])
        self.assertEqual(ro["argv"][ro["argv"].index("--agent") + 1], "plan")
        self.assertNotIn("--auto", ro["argv"])
        self.assertIn("run", ro["argv"])
        self.assertIn("--format", ro["argv"])
        ws = adapter.build_exec({"permission": "workspace-write"}, {"turn_no": 1}, "HELLO", r"C:\w")
        self.assertEqual(ws["stdin"], "HELLO")
        self.assertNotIn("HELLO", ws["argv"])
        self.assertIn("--auto", ws["argv"])
        self.assertNotIn("--agent", ws["argv"])
        self.assertNotIn("plan", ws["argv"])
        # read-only and workspace-write flags must never be swapped
        self.assertNotEqual(ro["argv"], ws["argv"])
        resumed = adapter.build_exec(
            {"permission": "workspace-write", "agent_session_id": "oc-123"},
            {"turn_no": 2}, "MORE", r"C:\w", resume=True,
        )
        self.assertEqual(resumed["stdin"], "MORE")
        self.assertNotIn("MORE", resumed["argv"])
        self.assertIn("--session", resumed["argv"])
        self.assertIn("oc-123", resumed["argv"])
        self.assertIn("--auto", resumed["argv"])
        self.assertNotIn("--agent", resumed["argv"])
        resumed_ro = adapter.build_exec(
            {"permission": "read-only", "agent_session_id": "oc-123"},
            {"turn_no": 2}, "MORE", r"C:\w", resume=True,
        )
        self.assertEqual(resumed_ro["stdin"], "MORE")
        self.assertNotIn("MORE", resumed_ro["argv"])
        self.assertIn("--agent", resumed_ro["argv"])
        self.assertIn("plan", resumed_ro["argv"])
        self.assertNotIn("--auto", resumed_ro["argv"])
        # .cmd wrapper must not carry prompt text (no cmd.exe injection surface)
        cmd_adapter = create_adapter(agent_cfg("opencode", caps, r"C:\x\opencode.cmd"))
        dangerous = "a&whoami | %PATH%\nsecond line"
        spec = cmd_adapter.build_exec({"permission": "read-only"}, {"turn_no": 1}, dangerous, r"C:\w")
        self.assertEqual(spec["stdin"], dangerous)
        self.assertTrue(spec["argv"].startswith('cmd.exe /d /s /c ""C:\\x\\opencode.cmd"'))
        self.assertNotIn("whoami", spec["argv"])
        self.assertNotIn("PATH", spec["argv"])
        self.assertIn('"--agent" "plan"', spec["argv"])
        # model is forwarded when configured
        model_adapter = create_adapter(agent_cfg(
            "opencode", caps, [str(PYTHON), "fake.py"], model="deepseek/deepseek-flash",
        ))
        model_spec = model_adapter.build_exec(
            {"permission": "workspace-write"}, {"turn_no": 1}, "HELLO", r"C:\w",
        )
        self.assertIn("--model", model_spec["argv"])
        self.assertIn("deepseek/deepseek-flash", model_spec["argv"])
        with self.assertRaises(OrchError) as ctx:
            adapter.build_exec({"permission": "full-access"}, {"turn_no": 1}, "X", r"C:\w")
        self.assertEqual(ctx.exception.code, "unsupported_permission")

    def test_dsh_permission_map_and_resume(self):
        caps = ["exec_json", "resume", "read_only", "workspace_write"]
        pmap = {"read-only": "ro-preset", "workspace-write": "rw-preset"}
        adapter = create_adapter(agent_cfg("dsh", caps, [r"E:\x\dsh.cmd"], permission_map=pmap))
        spec = adapter.build_exec({"permission": "workspace-write"}, {"turn_no": 1}, "P", r"C:\w")
        inner = spec["argv"]
        tokens = cmd_tokens(inner)
        self.assertIn('"--profile" "headless"', inner)
        self.assertIn("--json", inner)
        self.assertIn('"--permission-mode" "rw-preset"', inner)
        self.assertIn('"--approval-policy" "never"', inner)
        self.assertIn("--profile", tokens)
        self.assertEqual(spec["stdin"], "P")
        resumed = adapter.build_exec(
            {"permission": "read-only", "agent_session_id": "dsh-session-1"},
            {"turn_no": 2}, "N", r"C:\w", resume=True,
        )
        self.assertIn('"--permission-mode" "ro-preset"', resumed["argv"])
        self.assertIn('"--session-id" "dsh-session-1"', resumed["argv"])
        with self.assertRaises(OrchError):
            adapter.map_permissions("full-access")

    def test_resume_requires_session_id(self):
        adapter = create_adapter(agent_cfg("codex", ["exec_json", "resume", "workspace_write"], ["c.cmd"]))
        with self.assertRaises(OrchError) as ctx:
            adapter.build_exec({"permission": "workspace-write", "agent_session_id": None},
                               {"turn_no": 2}, "P", r"C:\w", resume=True)
        self.assertEqual(ctx.exception.code, "session_missing")


class AdapterParseTest(unittest.TestCase):
    def test_parse_mixed_stream_and_malformed_json(self):
        adapter = AgentAdapter({})
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            "{not-json",
            json.dumps({"type": "item.completed",
                        "item": {"type": "agent_message", "text": "first answer"}}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "final answer"}]}}),
        ]
        parsed = adapter.parse_stream(lines)
        self.assertEqual(parsed["session_id"], "th-1")
        self.assertEqual(parsed["final_message"], "final answer")
        events = parsed["events"]
        self.assertTrue(any(e.get("event") == "session" and e.get("session_id") == "th-1" for e in events))
        self.assertTrue(any(e.get("event") == "raw" and e.get("text") == "{not-json" for e in events))
        self.assertTrue(any(e.get("event") == "message" and e.get("text") == "first answer" for e in events))
        self.assertEqual(adapter.extract_session_id(events), "th-1")
        norm = adapter.normalize_result(parsed, 0)
        self.assertTrue(norm["ok"])
        self.assertEqual(norm["final_message"], "final answer")
        self.assertFalse(adapter.normalize_result(parsed, 3)["ok"])

    def test_parse_session_key_variants_and_raw_fallback(self):
        adapter = AgentAdapter({})
        variants = ["sessionId", "conversation_id", "sessionID", "run_id"]
        for key in variants:
            parsed = adapter.parse_stream([json.dumps({key: "abc-123"})])
            self.assertEqual(parsed["session_id"], "abc-123", key)
        oc = adapter.parse_stream([
            json.dumps({"type": "text", "part": {"text": "opencode text"}}),
            json.dumps({"type": "step_finish"}),
        ])
        self.assertEqual(oc["final_message"], "opencode text")
        raw_only = adapter.parse_stream(["plain text line 1", "plain text line 2"])
        self.assertEqual(raw_only["final_message"], "plain text line 2")
        self.assertIsNone(raw_only["session_id"])


class FakeCliIntegrationTest(unittest.TestCase):
    def test_probe_and_smoke_with_fake_cli_config(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            fake = write_fake_cli(tmp_path)
            orch_json(home, ["agent", "list"])
            write_file(
                home / "agents" / "codex.toml",
                "id = \"codex\"\nkind = \"codex\"\nenabled = true\n"
                f"command = [{json.dumps(str(PYTHON))}, {json.dumps(str(fake))}]\n"
                "capabilities = [\"exec_json\", \"resume\", \"read_only\", \"workspace_write\", \"full_access\"]\n",
            )
            probe, proc = orch_json(home, ["agent", "probe", "codex"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(probe["available"])
            self.assertEqual(probe["version"], "fake-cli 1.2.3")
            smoke, proc = orch_json(home, ["agent", "smoke", "codex"], timeout=60)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(smoke["ok"])
            self.assertEqual(smoke["exit_code"], 0)
            self.assertIn("FINAL:只回复 OK", smoke["final_message"])
            self.assertEqual(smoke["session_id"], "sess-fake-123")

    def test_cmd_wrapper_probe(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            fake = write_fake_cli(tmp_path)
            fake_cmd = tmp_path / "fake.cmd"
            fake_cmd.write_text(f'@echo off\r\n"{PYTHON}" "{fake}" %*\r\n', encoding="utf-8")
            adapter = create_adapter(agent_cfg(
                "codex", ["exec_json", "read_only"], str(fake_cmd),
            ))
            probe = adapter.probe()
            self.assertTrue(probe["available"], probe)
            self.assertEqual(probe["version"], "fake-cli 1.2.3")
            spec = adapter.build_exec({"permission": "read-only"}, {"turn_no": 1}, "P", str(tmp_path))
            self.assertIsInstance(spec["argv"], str)
            self.assertTrue(spec["argv"].startswith('cmd.exe /d /s /c ""'))
            self.assertEqual(cmd_tokens(spec["argv"])[0], str(fake_cmd))

    def test_mock_adapter_probe_and_exec(self):
        adapter = create_adapter({
            "id": "mock", "kind": "mock",
            "capabilities": ["exec_json", "resume", "read_only", "workspace_write"],
        })
        probe = adapter.probe()
        self.assertTrue(probe["available"])
        self.assertEqual(probe["version"], "0.1.0")
        spec = adapter.build_exec({"permission": "workspace-write"}, {"turn_no": 1}, "MOCK_FINAL X", r"C:\w")
        self.assertEqual(spec["stdin"], "MOCK_FINAL X")
        self.assertIn("orch.mock_exec", spec["argv"])


if __name__ == "__main__":
    unittest.main()
