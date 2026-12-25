import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from helpers import ORCH_CMD, PYTHON, ROOT, make_env, orch_json, temp_dir, write_fake_cli
from orch.adapters import create_adapter
from orch.config import MIN_PYTHON, _read_agent_file, load_agent


def cmd_tokens(command):
    prefix = 'cmd.exe /d /s /c "'
    if not (command.startswith(prefix) and command.endswith('"')):
        raise AssertionError(f"not a wrapped cmd command: {command!r}")
    return re.findall(r'"([^"]*)"', command[len(prefix):-1])


def copy_snippet(text):
    match = re.search(r"\$orchHome = if \([\s\S]*?Copy-Item[^\n]*\n", text)
    if not match:
        raise AssertionError("copy example snippet not found")
    return match.group(0)


class PortabilityTest(unittest.TestCase):
    def test_default_home_uses_localappdata(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            local = tmp_path / "localappdata"
            local.mkdir()
            env = make_env(None, extra={"LOCALAPPDATA": str(local)})
            self.assertNotIn("ORCH_HOME", env)
            proc = subprocess.run(
                [str(ORCH_CMD), "agent", "list", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60, env=env, cwd=str(tmp_path),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout.strip())
            self.assertEqual([a["id"] for a in payload["agents"]], ["mock"])
            home = local / "orch-data"
            self.assertTrue((home / "config.toml").is_file())
            self.assertTrue((home / "agents" / "mock.toml").is_file())
            self.assertEqual(
                sorted(p.name for p in (home / "agents").glob("*.toml")), ["mock.toml"],
            )
            self.assertFalse((ROOT / "orch-data").exists())

    def test_launcher_uses_orch_python(self):
        env = make_env(None)
        self.assertEqual(env["ORCH_PYTHON"], str(PYTHON))
        proc = subprocess.run(
            [str(ORCH_CMD), "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "orch 0.2.3")

    def test_launcher_handles_orch_python_with_spaces(self):
        with temp_dir() as tmp:
            spaced = Path(tmp) / "python dir"
            spaced.mkdir()
            wrap = spaced / "py wrap.cmd"
            wrap.write_text(
                f'@echo off\r\n"{PYTHON}" %*\r\n', encoding="utf-8", newline="",
            )
            env = make_env(None, extra={"ORCH_PYTHON": str(wrap)})
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "orch 0.2.3")

    def test_launcher_fails_cleanly_without_python(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            empty = tmp_path / "empty"
            empty.mkdir()
            missing = str(tmp_path / "missing-python.exe")
            env = make_env(None, extra={"ORCH_PYTHON": missing, "PATH": str(empty)})
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60, env=env, cwd=str(empty),
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertIn("Python 3.11+", combined)
            self.assertIn("ORCH_PYTHON", combined)

    def test_project_guard_has_no_hardcoded_paths(self):
        text = (ROOT / "project_guard.json").read_text(encoding="utf-8")
        self.assertNotIn("E:" + "/" + "Doubao", text)
        self.assertNotIn("E:" + "\\" + "Doubao", text)
        guard = json.loads(text)
        for key in ("lint_command", "test_command", "e2e_command"):
            executable = guard[key].split()[0]
            self.assertEqual(executable, "python", key)

    def test_doctor_python_check_uses_min_python(self):
        from orch import agent_ops
        from orch.config import load_config
        self.assertEqual(MIN_PYTHON, (3, 11))
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            data, _ = orch_json(home, ["doctor"])
            self.assertEqual(data["checks"]["python"]["ok"], sys.version_info >= MIN_PYTHON)
            cfg = load_config(home)
            with mock.patch.object(agent_ops.sys, "version_info", (3, 10, 9, "final", 0)):
                result = agent_ops.doctor(cfg, home)
            self.assertFalse(result["checks"]["python"]["ok"])
            self.assertFalse(result["ok"])

    def test_codex_example_loads_and_matches_codex_adapter(self):
        example = ROOT / "examples" / "agents" / "codex.toml"
        text = example.read_text(encoding="utf-8")
        self.assertNotIn("E:\\", text)
        self.assertNotIn("E:/", text)
        raw = tomllib.loads(text)
        self.assertEqual(raw["kind"], "codex")
        self.assertEqual(raw["command"], "codex")
        for key in (
            "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY",
            "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "NODE_EXTRA_CA_CERTS",
        ):
            self.assertIn(key, raw["env_allowlist"])
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            dst = home / "agents" / "codex.toml"
            dst.write_text(text, encoding="utf-8")
            data = _read_agent_file(dst)
            self.assertEqual(data["kind"], "codex")
            with mock.patch.dict(os.environ, {"ORCH_CODEX_CMD": r"C:\fake\codex.cmd"}):
                loaded = load_agent("codex", home)
            self.assertEqual(loaded["command"], r"C:\fake\codex.cmd")
            cfg = load_agent("codex", home)
            adapter = create_adapter(cfg, home=home)
            cwd = str(tmp_path / "work")
            task = {"id": "t", "permission": "workspace-write", "agent_session_id": None}
            spec = adapter.build_exec(task, {"turn_no": 1}, "PROMPT", cwd, resume=False)
            self.assertEqual(spec["stdin"], "PROMPT")
            program = cfg["command"]
            prefix = list(program) if isinstance(program, list) else [program]
            expected = prefix + [
                "exec", "--json", "--skip-git-repo-check", "--color", "never",
                "-c", "approval_policy=never", "-s", "workspace-write",
                "-C", cwd, "-",
            ]
            argv = spec["argv"]
            self.assertEqual(cmd_tokens(argv) if isinstance(argv, str) else argv, expected)
            from orch.adapters.codex import CodexAdapter
            direct = CodexAdapter(cfg).build_exec(task, {"turn_no": 1}, "PROMPT", cwd)
            self.assertEqual(spec["argv"], direct["argv"])
            full = adapter.build_exec(
                {**task, "permission": "full-access"}, {"turn_no": 1}, "P", cwd,
            )
            tokens = cmd_tokens(full["argv"]) if isinstance(full["argv"], str) else full["argv"]
            self.assertIn("danger-full-access", tokens)

    def test_claude_generic_example_loads_with_expected_fields(self):
        example = ROOT / "examples" / "agents" / "claude.toml"
        text = example.read_text(encoding="utf-8")
        self.assertNotIn("E:\\", text)
        self.assertNotIn("E:/", text)
        raw = tomllib.loads(text)
        self.assertEqual(raw["id"], "claude")
        self.assertEqual(raw["kind"], "generic")
        self.assertEqual(raw["command"], "claude")
        self.assertTrue(raw["enabled"])
        self.assertEqual(
            raw["capabilities"],
            ["exec_json", "resume", "read_only", "workspace_write", "full_access"],
        )
        self.assertEqual(raw["prompt_mode"], "stdin")
        self.assertEqual(
            raw["args_new"],
            ["-p", "--output-format", "json", "--permission-mode", "{permission}"],
        )
        self.assertEqual(
            raw["args_resume"],
            [
                "-p", "--output-format", "json", "--permission-mode", "{permission}",
                "--resume", "{session_id}",
            ],
        )
        self.assertEqual(raw["probe_args"], ["--version"])
        self.assertEqual(raw["output_mode"], "json")
        self.assertEqual(raw["session_id_json"], "session_id")
        self.assertEqual(raw["final_message_json"], "result")
        self.assertEqual(
            raw["env_allowlist"],
            [
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "HTTP_PROXY",
                "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE",
                "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
            ],
        )
        self.assertEqual(
            raw["permission_map"],
            {
                "read-only": "plan",
                "workspace-write": "acceptEdits",
                "full-access": "bypassPermissions",
            },
        )
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            dst = home / "agents" / "claude.toml"
            dst.write_text(text, encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": ""}):
                os.environ.pop("ORCH_CLAUDE_CMD", None)
                os.environ.pop("ORCH_GENERIC_CMD", None)
                loaded = load_agent("claude", home)
            self.assertEqual(loaded["kind"], "generic")
            self.assertEqual(loaded["args_new"], raw["args_new"])
            self.assertEqual(loaded["args_resume"], raw["args_resume"])
            self.assertEqual(loaded["permission_map"], raw["permission_map"])
            self.assertEqual(loaded["output_mode"], "json")
            self.assertEqual(loaded["session_id_json"], "session_id")
            self.assertEqual(loaded["final_message_json"], "result")
            adapter = create_adapter(loaded, home=home)
            task = {"id": "t", "permission": "workspace-write", "agent_session_id": None}
            cwd = str(tmp_path)
            spec = adapter.build_exec(task, {"turn_no": 1}, "PROMPT", cwd, resume=False)
            self.assertEqual(spec["stdin"], "PROMPT")
            self.assertEqual(
                spec["argv"],
                [
                    "claude", "-p", "--output-format", "json",
                    "--permission-mode", "acceptEdits",
                ],
            )
            resumed = adapter.build_exec(
                {**task, "agent_session_id": "sess-1"},
                {"turn_no": 2}, "PROMPT2", cwd, resume=True,
            )
            self.assertEqual(resumed["stdin"], "PROMPT2")
            self.assertEqual(
                resumed["argv"],
                [
                    "claude", "-p", "--output-format", "json",
                    "--permission-mode", "acceptEdits", "--resume", "sess-1",
                ],
            )
            full = adapter.build_exec(
                {**task, "permission": "full-access"}, {"turn_no": 1}, "P", cwd,
            )
            self.assertIn("bypassPermissions", full["argv"])

    def test_codex_example_probe_via_env_override(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            dst = home / "agents" / "codex.toml"
            dst.write_text(
                (ROOT / "examples" / "agents" / "codex.toml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            fake_py = write_fake_cli(tmp_path)
            fake_cmd = tmp_path / "codex fake.cmd"
            fake_cmd.write_text(
                f'@echo off\r\n"{PYTHON}" "{fake_py}" %*\r\n',
                encoding="utf-8", newline="",
            )
            with mock.patch.dict(os.environ, {"ORCH_CODEX_CMD": str(fake_cmd)}):
                loaded = load_agent("codex", home)
                self.assertEqual(loaded["command"], str(fake_cmd))
                adapter = create_adapter(loaded, home=home)
                probe = adapter.probe()
            self.assertTrue(probe["available"], probe)
            self.assertEqual(probe["version"], "fake-cli 1.2.3")
            data, proc = orch_json(
                home, ["agent", "probe", "codex"],
                extra_env={"ORCH_CODEX_CMD": str(fake_cmd)},
            )
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(data["available"])
            self.assertEqual(data["version"], "fake-cli 1.2.3")
            self.assertEqual(data["command"], str(fake_cmd))
            self.assertNotIn("hint", data)

    def test_bare_command_resolution_and_missing_keeps_name(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            tool = bin_dir / "mycodex.cmd"
            tool.write_text("@echo off\r\necho 1.0\r\n", encoding="utf-8", newline="")
            (home / "agents" / "codex.toml").write_text(
                'id = "codex"\nkind = "codex"\ncommand = "mycodex"\n'
                'capabilities = ["exec_json"]\n',
                encoding="utf-8",
            )
            (home / "agents" / "other.toml").write_text(
                'id = "other"\nkind = "codex"\ncommand = "definitely-not-real-cli-xyz"\n'
                'capabilities = ["exec_json"]\n',
                encoding="utf-8",
            )
            env_path = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
            with mock.patch.dict(os.environ, {"PATH": env_path}):
                resolved = load_agent("codex", home)
                missing = load_agent("other", home)
            self.assertEqual(Path(resolved["command"]).resolve(), tool.resolve())
            self.assertEqual(missing["command"], "definitely-not-real-cli-xyz")

    def test_copy_example_docs_use_orch_home_variable(self):
        for path in (ROOT / "README.md", ROOT / "docs" / "ADAPTERS.md"):
            with self.subTest(path=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertIn("$orchHome", text)
                self.assertIsNone(re.search(r"\$home\s*=", text, re.IGNORECASE))
                snippet = copy_snippet(text)
                self.assertIn("Join-Path $env:LOCALAPPDATA 'orch-data'", snippet)
                self.assertIn("Join-Path $HOME '.orch-data'", snippet)
                self.assertIn("$env:ORCH_HOME", snippet)
                self.assertIn("New-Item -ItemType Directory", snippet)
                self.assertIn("Copy-Item examples\\agents\\codex.toml", snippet)

    def test_copy_example_snippets_run_in_powershell(self):
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if not pwsh:
            self.skipTest("PowerShell not available")
        expected = (ROOT / "examples" / "agents" / "codex.toml").read_text(encoding="utf-8")
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            for index, doc in enumerate((ROOT / "README.md", ROOT / "docs" / "ADAPTERS.md")):
                snippet = copy_snippet(doc.read_text(encoding="utf-8"))
                with self.subTest(doc=doc.name, case="orch_home"):
                    orch_home = tmp_path / f"orch_home_{index}"
                    local = tmp_path / f"local_ignored_{index}"
                    env = make_env(None, extra={
                        "ORCH_HOME": str(orch_home), "LOCALAPPDATA": str(local),
                    })
                    proc = subprocess.run(
                        [pwsh, "-NoProfile", "-Command", snippet],
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=60, env=env, cwd=str(ROOT),
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    copied = orch_home / "agents" / "codex.toml"
                    self.assertTrue(copied.is_file())
                    self.assertEqual(copied.read_text(encoding="utf-8"), expected)
                    self.assertFalse((local / "orch-data").exists())
                with self.subTest(doc=doc.name, case="localappdata"):
                    local = tmp_path / f"local_fallback_{index}"
                    env = make_env(None, extra={"LOCALAPPDATA": str(local)})
                    env.pop("ORCH_HOME", None)
                    proc = subprocess.run(
                        [pwsh, "-NoProfile", "-Command", snippet],
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=60, env=env, cwd=str(ROOT),
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    copied = local / "orch-data" / "agents" / "codex.toml"
                    self.assertTrue(copied.is_file())
                    self.assertEqual(copied.read_text(encoding="utf-8"), expected)


if __name__ == "__main__":
    unittest.main()
