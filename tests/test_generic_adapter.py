import json
import unittest
from pathlib import Path

from helpers import (
    PYTHON, create_project, orch_json, submit, temp_dir, wait_task, write_file,
)
from orch.adapters import create_adapter
from orch.adapters.generic import GenericAdapter, validate_generic_config
from orch.config import load_agent
from orch.errors import OrchError


def base_cfg(**overrides):
    cfg = {
        "id": "mygen",
        "kind": "generic",
        "enabled": True,
        "command": ["mygen-cli"],
        "capabilities": ["exec_json", "read_only"],
        "args_new": ["run", "--cwd", "{cwd}", "{permission}"],
        "permission_map": {"read-only": "ro"},
    }
    cfg.update(overrides)
    return cfg


def fake_generic_script(tmp_path, log_path):
    script = tmp_path / "fake_gen.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        f"log_path = Path({str(log_path)!r})\n"
        "with log_path.open('a', encoding='utf-8') as handle:\n"
        "    handle.write(json.dumps(argv) + '\\n')\n"
        "if '--version' in argv:\n"
        "    print('fake-gen 1.0')\n"
        "    sys.exit(0)\n"
        "prompt = sys.stdin.read().strip()\n"
        "mode = argv[argv.index('--mode') + 1] if '--mode' in argv else ''\n"
        "if 'resume' in argv and '--session' in argv:\n"
        "    sid = argv[argv.index('--session') + 1]\n"
        "    final = 'RESUMED:' + sid + ':' + prompt\n"
        "else:\n"
        "    sid = 'gen-sess-001'\n"
        "    final = 'NEW:' + mode + ':' + prompt\n"
        "print(json.dumps({'type': 'log', 'argv': argv}))\n"
        "print(json.dumps({'session': {'id': sid}, 'result': {'text': final}}))\n",
        encoding="utf-8", newline="\n",
    )
    return script


def generic_agent_toml(command_json, agent_id="mygen"):
    return (
        f'id = "{agent_id}"\n'
        'kind = "generic"\n'
        f"command = {command_json}\n"
        "enabled = true\n"
        'capabilities = ["exec_json", "resume", "read_only", "workspace_write"]\n'
        'prompt_mode = "stdin"\n'
        'args_new = ["run", "--cwd", "{cwd}", "{permission}"]\n'
        'args_resume = ["resume", "--cwd", "{cwd}", "--session", "{session_id}", "{permission}"]\n'
        'session_id_json = "session.id"\n'
        'final_message_json = "result.text"\n'
        "[permission_map]\n"
        'read-only = ["--mode", "ro"]\n'
        'workspace-write = ["--mode", "rw"]\n'
    )


class GenericValidationTest(unittest.TestCase):
    def test_minimal_valid_config(self):
        cfg = base_cfg()
        validate_generic_config(cfg)
        adapter = GenericAdapter(cfg)
        self.assertEqual(adapter.kind, "generic")

    def test_invalid_config_matrix(self):
        no_args_new = {k: v for k, v in base_cfg().items() if k != "args_new"}
        cases = [
            ("prompt_arg", base_cfg(prompt_mode="arg")),
            ("prompt_file", base_cfg(prompt_mode="file")),
            ("command_placeholder_str", base_cfg(command="mycli {cwd}")),
            ("command_placeholder_list", base_cfg(command=["mycli", "{cwd}"])),
            ("command_missing", base_cfg(command=None)),
            ("command_empty_list", base_cfg(command=[])),
            ("args_new_missing", no_args_new),
            ("unknown_placeholder_new", base_cfg(args_new=["{bogus}"])),
            ("session_placeholder_in_new", base_cfg(args_new=["{session_id}"])),
            (
                "unknown_capability",
                base_cfg(
                    capabilities=["exec_json", "read_only", "teleport"],
                    permission_map={"read-only": "ro"},
                ),
            ),
            (
                "missing_exec_json",
                base_cfg(capabilities=["read_only"], permission_map={"read-only": "ro"}),
            ),
            ("bad_output_mode", base_cfg(output_mode="xml")),
            ("permission_map_missing", base_cfg(permission_map={})),
            (
                "permission_map_extra",
                base_cfg(permission_map={"read-only": "ro", "workspace-write": "rw"}),
            ),
            ("permission_map_bad_key", base_cfg(permission_map={"read-only": "ro", "admin": "x"})),
            ("permission_map_empty_str", base_cfg(permission_map={"read-only": ""})),
            ("permission_map_empty_list", base_cfg(permission_map={"read-only": []})),
            ("permission_map_wrong_type", base_cfg(permission_map={"read-only": 5})),
            (
                "resume_missing_args",
                base_cfg(
                    capabilities=["exec_json", "read_only", "resume"],
                    session_id_json="session.id",
                ),
            ),
            (
                "resume_missing_session_extract",
                base_cfg(
                    capabilities=["exec_json", "read_only", "resume"],
                    args_resume=["resume", "{session_id}"],
                ),
            ),
            (
                "resume_args_missing_session_id",
                base_cfg(
                    capabilities=["exec_json", "read_only", "resume"],
                    args_resume=["resume", "{cwd}"],
                    session_id_json="session.id",
                ),
            ),
            ("bad_regex", base_cfg(session_id_regex="([")),
            ("empty_session_path", base_cfg(session_id_json="")),
            (
                "embedded_permission_with_list_map",
                base_cfg(args_new=["--perm={permission}"], permission_map={"read-only": ["--ro"]}),
            ),
        ]
        for name, cfg in cases:
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    validate_generic_config(cfg)
                with self.assertRaises(OrchError) as ctx:
                    GenericAdapter(cfg)
                self.assertEqual(ctx.exception.code, "config_invalid")

    def test_config_file_invalid_raises_config_invalid(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            (home / "agents").mkdir(parents=True)
            write_file(
                home / "agents" / "badgen.toml",
                'id = "badgen"\nkind = "generic"\ncommand = "x"\n'
                'capabilities = ["exec_json"]\nargs_new = []\noutput_mode = "xml"\n',
            )
            with self.assertRaises(OrchError) as ctx:
                load_agent("badgen", home)
            self.assertEqual(ctx.exception.code, "config_invalid")


class GenericBuildExecTest(unittest.TestCase):
    def test_args_new_expansion_stdin_and_no_prompt_in_argv(self):
        cfg = base_cfg(
            capabilities=["exec_json", "read_only", "workspace_write"],
            args_new=["run", "--cwd={cwd}", "{permission}", "--tag", "x"],
            permission_map={
                "read-only": ["--sandbox", "read-only"],
                "workspace-write": "rw",
            },
        )
        adapter = create_adapter(cfg)
        spec = adapter.build_exec(
            {"permission": "read-only"}, {"turn_no": 1}, "SECRET PROMPT", r"C:\work",
        )
        self.assertEqual(spec["stdin"], "SECRET PROMPT")
        self.assertEqual(
            spec["argv"],
            ["mygen-cli", "run", r"--cwd=C:\work", "--sandbox", "read-only", "--tag", "x"],
        )
        self.assertNotIn("SECRET PROMPT", " ".join(spec["argv"]))
        ws = adapter.build_exec(
            {"permission": "workspace-write"}, {"turn_no": 1}, "P", r"C:\work",
        )
        self.assertEqual(
            ws["argv"], ["mygen-cli", "run", r"--cwd=C:\work", "rw", "--tag", "x"],
        )

    def test_embedded_scalar_permission_and_no_recursive_substitution(self):
        cfg = base_cfg(
            args_new=["--cwd={cwd}", "--mode={permission}"],
            permission_map={"read-only": "ro"},
        )
        spec = create_adapter(cfg).build_exec(
            {"permission": "read-only"}, {"turn_no": 1}, "P", r"C:\work\{permission}",
        )
        self.assertEqual(
            spec["argv"], ["mygen-cli", r"--cwd=C:\work\{permission}", "--mode=ro"],
        )
        self.assertNotIn("P", spec["argv"])

    def test_args_resume_and_map_permissions(self):
        cfg = base_cfg(
            capabilities=["exec_json", "resume", "read_only"],
            args_new=["new", "{cwd}"],
            args_resume=["resume", "{session_id}", "--cwd={cwd}", "{permission}"],
            permission_map={"read-only": ["--sandbox", "read-only"]},
            session_id_json="session.id",
        )
        adapter = create_adapter(cfg)
        spec = adapter.build_exec(
            {"permission": "read-only", "agent_session_id": "sid-9"},
            {"turn_no": 2}, "NEXT", r"C:\w", resume=True,
        )
        self.assertEqual(spec["stdin"], "NEXT")
        self.assertEqual(
            spec["argv"],
            ["mygen-cli", "resume", "sid-9", r"--cwd=C:\w", "--sandbox", "read-only"],
        )
        mapped = adapter.map_permissions("read-only")
        self.assertEqual(mapped, ["--sandbox", "read-only"])
        mapped.append("mutated")
        self.assertEqual(adapter.map_permissions("read-only"), ["--sandbox", "read-only"])
        self.assertTrue(adapter.supports_permission("read-only"))
        self.assertFalse(adapter.supports_permission("workspace-write"))
        with self.assertRaises(OrchError) as ctx:
            adapter.map_permissions("workspace-write")
        self.assertEqual(ctx.exception.code, "unsupported_permission")
        with self.assertRaises(OrchError) as ctx2:
            adapter.build_exec({"permission": "full-access"}, {"turn_no": 1}, "P", r"C:\w")
        self.assertEqual(ctx2.exception.code, "unsupported_permission")


class GenericParseTest(unittest.TestCase):
    def test_jsonl_defaults_and_json_paths(self):
        cfg = base_cfg(
            args_new=["x"], session_id_json="session.id", final_message_json="result.text",
        )
        lines = [
            json.dumps({"session": {"id": "sess-abc"}, "result": {"text": "first"}}),
            "not json",
            json.dumps({"session": {"id": "sess-later"}, "result": {"text": "second"}}),
        ]
        parsed = GenericAdapter(cfg).parse_stream(lines)
        self.assertEqual(parsed["session_id"], "sess-abc")
        self.assertEqual(parsed["final_message"], "second")
        self.assertIn("raw_text", parsed)
        self.assertIn("events", parsed)
        plain = GenericAdapter(base_cfg(args_new=["x"])).parse_stream([
            json.dumps({"session_id": "base-sess", "type": "assistant", "text": "hello"}),
        ])
        self.assertEqual(plain["session_id"], "base-sess")
        self.assertEqual(plain["final_message"], "hello")

    def test_json_path_list_index(self):
        cfg = base_cfg(args_new=["x"], session_id_json="data.0.id", final_message_json="data.1.text")
        parsed = GenericAdapter(cfg).parse_stream([
            json.dumps({"data": [{"id": "list-sid"}, {"text": "list-final"}]}),
        ])
        self.assertEqual(parsed["session_id"], "list-sid")
        self.assertEqual(parsed["final_message"], "list-final")

    def test_session_id_regex_and_invalid_session_ignored(self):
        cfg = base_cfg(
            args_new=["x"], session_id_json="session.id",
            session_id_regex=r"sid=([A-Za-z0-9._:-]+)",
        )
        adapter = GenericAdapter(cfg)
        parsed = adapter.parse_stream([
            "prefix sid=regex-sid-1",
            json.dumps({"type": "assistant", "text": "done"}),
        ])
        self.assertEqual(parsed["session_id"], "regex-sid-1")
        invalid = adapter.parse_stream([
            json.dumps({"session": {"id": "bad id with space"}, "type": "assistant", "text": "x"}),
        ])
        self.assertIsNone(invalid["session_id"])
        self.assertEqual(invalid["final_message"], "x")
        bad = GenericAdapter(base_cfg(
            args_new=["x"], session_id_regex=r"sid=(.+)",
        )).parse_stream(["sid=bad id"])
        self.assertIsNone(bad["session_id"])
        fallback_group0 = GenericAdapter(base_cfg(
            args_new=["x"], session_id_regex=r"sid-[0-9]+",
        )).parse_stream(["token sid-42 ok"])
        self.assertEqual(fallback_group0["session_id"], "sid-42")

    def test_json_mode(self):
        cfg = base_cfg(
            args_new=["x"], output_mode="json",
            session_id_json="meta.session", final_message_json="answer.text",
        )
        text = json.dumps(
            {"meta": {"session": "json-sid"}, "answer": {"text": "json final"}}, indent=2,
        )
        parsed = GenericAdapter(cfg).parse_stream(text.splitlines())
        self.assertEqual(parsed["session_id"], "json-sid")
        self.assertEqual(parsed["final_message"], "json final")
        generic = GenericAdapter(base_cfg(args_new=["x"], output_mode="json"))
        parsed2 = generic.parse_stream([
            json.dumps({"type": "assistant", "text": "generic json text"}),
        ])
        self.assertEqual(parsed2["final_message"], "generic json text")
        fallback = GenericAdapter(cfg).parse_stream([
            json.dumps({"type": "assistant", "text": "line one"}),
            json.dumps({"type": "assistant", "text": "line two"}),
        ])
        self.assertEqual(fallback["final_message"], "line two")

    def test_json_mode_fallback_applies_session_extractors(self):
        lines = [
            json.dumps({"session_id": "base-sid", "type": "assistant", "text": "line one"}),
            json.dumps({"type": "assistant", "text": "line two"}),
        ]
        by_path = GenericAdapter(base_cfg(
            args_new=["x"], output_mode="json", session_id_json="session.id",
        )).parse_stream(lines)
        self.assertIsNone(by_path["session_id"])
        self.assertEqual(by_path["final_message"], "line two")
        by_regex = GenericAdapter(base_cfg(
            args_new=["x"], output_mode="json", session_id_regex=r"token=([A-Za-z0-9_-]+)",
        )).parse_stream(lines)
        self.assertIsNone(by_regex["session_id"])
        regex_ok = GenericAdapter(base_cfg(
            args_new=["x"], output_mode="json", session_id_regex=r"token=([A-Za-z0-9_-]+)",
        )).parse_stream([
            json.dumps({"session_id": "base-sid", "note": "token=regex-sid-1",
                        "type": "assistant", "text": "ok"}),
        ])
        self.assertEqual(regex_ok["session_id"], "regex-sid-1")
        path_ok = GenericAdapter(base_cfg(
            args_new=["x"], output_mode="json", session_id_json="session.id",
        )).parse_stream([
            json.dumps({"session": {"id": "path-sid"}, "type": "assistant", "text": "ok"}),
        ])
        self.assertEqual(path_ok["session_id"], "path-sid")
        default = GenericAdapter(base_cfg(args_new=["x"], output_mode="json")).parse_stream(lines)
        self.assertEqual(default["session_id"], "base-sid")

    def test_text_mode_multiline_and_regex(self):
        cfg = base_cfg(
            args_new=["x"], output_mode="text",
            session_id_regex=r"session_id=([A-Za-z0-9._:-]+)",
        )
        raw = ["line one", "line two", "session_id=text-sid-1", "line four"]
        parsed = GenericAdapter(cfg).parse_stream(raw)
        expected = "line one\nline two\nsession_id=text-sid-1\nline four"
        self.assertEqual(parsed["final_message"], expected)
        self.assertEqual(parsed["raw_text"], expected)
        self.assertEqual(parsed["session_id"], "text-sid-1")
        self.assertEqual(parsed["events"], [{"event": "message", "text": expected}])
        no_regex = GenericAdapter(
            base_cfg(args_new=["x"], output_mode="text"),
        ).parse_stream(["a", "b"])
        self.assertIsNone(no_regex["session_id"])
        self.assertEqual(no_regex["final_message"], "a\nb")
        empty = GenericAdapter(base_cfg(args_new=["x"], output_mode="text")).parse_stream(["  "])
        self.assertEqual(empty["events"], [])

    def test_probe_modes(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            script = write_file(
                tmp_path / "probe_cli.py",
                "import sys\n"
                "if '--version' in sys.argv[1:]:\n"
                "    print('fake-gen 2.0')\n"
                "    sys.exit(0)\n"
                "print('no probe')\n"
                "sys.exit(3)\n",
            )
            cmd = [str(PYTHON), str(script)]
            probe = GenericAdapter(base_cfg(command=cmd, args_new=["run"])).probe()
            self.assertEqual(probe, {"available": True, "version": "fake-gen 2.0", "error": None})
            no_probe = GenericAdapter(
                base_cfg(command=cmd, args_new=["run"], probe_args=[]),
            ).probe()
            self.assertTrue(no_probe["available"])
            self.assertIsNone(no_probe["version"])
            failing = GenericAdapter(
                base_cfg(command=[str(PYTHON), str(script), "--other"], args_new=["run"], probe_args=["--bad"]),
            ).probe()
            self.assertFalse(failing["available"])
            self.assertIn("exit_3", failing["error"])
            missing = GenericAdapter(
                base_cfg(command=[str(tmp_path / "nope.exe")], args_new=["run"]),
            ).probe()
            self.assertFalse(missing["available"])
            self.assertEqual(missing["error"], "command_not_found")


class GenericCliIntegrationTest(unittest.TestCase):
    def test_submit_continue_and_permission_mapping(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            log = tmp_path / "argv.jsonl"
            script = fake_generic_script(tmp_path, log)
            (home / "agents").mkdir(parents=True)
            write_file(
                home / "agents" / "mygen.toml",
                generic_agent_toml(json.dumps([str(PYTHON), str(script)])),
            )
            probe, _ = orch_json(home, ["agent", "probe", "mygen"])
            self.assertTrue(probe["available"], probe)
            self.assertEqual(probe["version"], "fake-gen 1.0")
            project = create_project(home, tmp_path, "pgen", "git")
            prompt = write_file(tmp_path / "p1.md", "HELLO_GEN\n")
            resp, _ = submit(
                home, project["id"], "generic task", prompt, agent="mygen",
                extra=["--permission", "read-only"],
            )
            tid = resp["task_id"]
            status = wait_task(home, tid)
            self.assertEqual(status["status"], "done", status)
            result, _ = orch_json(home, ["task", "result", tid, "--full"])
            self.assertEqual(result["agent_session_id"], "gen-sess-001")
            self.assertIn("NEW:ro:HELLO_GEN", result["final_message"])
            logged = [
                json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(any("--mode" in argv and "ro" in argv for argv in logged))
            self.assertFalse(any("HELLO_GEN" in " ".join(argv) for argv in logged))

            prompt2 = write_file(tmp_path / "p2.md", "NEXT_GEN\n")
            cont, proc = orch_json(
                home, ["task", "continue", tid, "--prompt-file", str(prompt2)],
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(cont["turn_no"], 2)
            status2 = wait_task(home, tid)
            self.assertEqual(status2["status"], "done", status2)
            result2, _ = orch_json(home, ["task", "result", tid, "--full"])
            self.assertEqual(result2["agent_session_id"], "gen-sess-001")
            self.assertIn("RESUMED:gen-sess-001:NEXT_GEN", result2["final_message"])
            logged = [
                json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(any("--session" in argv and "gen-sess-001" in argv for argv in logged))
            self.assertTrue(any("--mode" in argv and "ro" in argv for argv in logged))

    def test_cmd_wrapper_with_spaces_in_paths(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home dir"
            log = tmp_path / "argv cmd.jsonl"
            script = fake_generic_script(tmp_path, log)
            cli_dir = tmp_path / "gen cli dir"
            cli_dir.mkdir()
            wrapper = cli_dir / "gen cli.cmd"
            wrapper.write_text(
                f'@echo off\r\n"{PYTHON}" "{script}" %*\r\n',
                encoding="utf-8", newline="",
            )
            (home / "agents").mkdir(parents=True)
            write_file(
                home / "agents" / "mygen.toml",
                generic_agent_toml(json.dumps([str(wrapper)])),
            )
            project = create_project(home, tmp_path, "pgencmd", "git")
            prompt = write_file(tmp_path / "p.md", "WRAPPED_PROMPT\n")
            resp, _ = submit(
                home, project["id"], "wrapped generic", prompt, agent="mygen",
                extra=["--permission", "read-only"],
            )
            status = wait_task(home, resp["task_id"])
            self.assertEqual(status["status"], "done", status)
            result, _ = orch_json(home, ["task", "result", resp["task_id"], "--full"])
            self.assertIn("NEW:ro:WRAPPED_PROMPT", result["final_message"])
            self.assertEqual(result["agent_session_id"], "gen-sess-001")


if __name__ == "__main__":
    unittest.main()
