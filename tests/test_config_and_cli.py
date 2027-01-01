import json
import unittest
from pathlib import Path

from helpers import orch_json, run_orch, temp_dir, write_file
from orch.config import CONFIG_TEMPLATE, load_agent, load_agents_report, load_config
from orch.errors import OrchError


class ConfigValidationTest(unittest.TestCase):
    def test_invalid_config_fields_raise_config_invalid(self):
        cases = [
            ("[limits]\nglobal = true\n", "limits.global"),
            ("[limits]\ncodex = \"3\"\n", "limits.codex"),
            ("[limits]\nnew_agent = 0\n", "limits.new_agent"),
            ("[timeouts]\ntask_sec = \"5\"\n", "timeouts.task_sec"),
            ("[timeouts]\nsetup_sec = true\n", "timeouts.setup_sec"),
            ("[timeouts]\nverify_sec = 0\n", "timeouts.verify_sec"),
            ("[timeouts]\nqueue_poll_sec = 0\n", "timeouts.queue_poll_sec"),
            ("[timeouts]\nqueue_wait_sec = -1\n", "timeouts.queue_wait_sec"),
            ("[timeouts]\nqueue_wait_sec = \"1\"\n", "timeouts.queue_wait_sec"),
            ("[timeouts]\nqueue_wait_sec = true\n", "timeouts.queue_wait_sec"),
            ("[timeouts]\nqueue_wait_sec = nan\n", "timeouts.queue_wait_sec"),
            ("[timeouts]\nqueue_wait_sec = inf\n", "timeouts.queue_wait_sec"),
            ("[timeouts]\nqueue_wait_sec = 1" + "0" * 400 + "\n", "timeouts.queue_wait_sec"),
            ("[advisor]\nprovider = \"\"\n", "advisor.provider"),
            ("[advisor]\nmode = \"bogus\"\n", "advisor.mode"),
            ("[advisor]\ntimeout_ms = 0\n", "advisor.timeout_ms"),
            ("[advisor]\nmax_response_bytes = true\n", "advisor.max_response_bytes"),
            ("[advisor]\nactive_fields = \"timeout_hint_sec\"\n", "advisor.active_fields"),
            ("[git]\nsnapshot_no_verify = 1\n", "git.snapshot_no_verify"),
            ("[folders]\nreadonly_mode = \"move\"\n", "folders.readonly_mode"),
            ("[folders]\nexclude = \"*.pyc\"\n", "folders.exclude"),
            ("[folders]\nexclude = [1]\n", "folders.exclude"),
            ("[folders]\nexclude = [\"\"]\n", "folders.exclude"),
            ("[folders]\nexclude = [\"/\"]\n", "folders.exclude"),
            ("[folders]\nexclude = [\"///\"]\n", "folders.exclude"),
            ("[folders]\nexclude = [\"   \"]\n", "folders.exclude"),
            ("[folders]\nexclude = [\" / \"]\n", "folders.exclude"),
            ("[folders]\nexclude = [\" / / \"]\n", "folders.exclude"),
            ("[cli]\npreview_chars = false\n", "cli.preview_chars"),
            ("[limits\n", "invalid config.toml"),
        ]
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            for index, (text, field) in enumerate(cases):
                home = tmp_path / f"home_{index}"
                home.mkdir()
                write_file(home / "config.toml", text)
                with self.subTest(field=field):
                    with self.assertRaises(OrchError) as ctx:
                        load_config(home)
                    self.assertEqual(ctx.exception.code, "config_invalid")
                    self.assertIn(field, ctx.exception.message)


    def test_queue_wait_sec_default_template_and_valid_values(self):
        self.assertIn("queue_wait_sec = 0", CONFIG_TEMPLATE)
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            default_home = tmp_path / "default_home"
            default_home.mkdir()
            self.assertEqual(load_config(default_home)["timeouts"]["queue_wait_sec"], 0)
            cases = [
                ("[timeouts]\nqueue_wait_sec = 0\n", 0),
                ("[timeouts]\nqueue_wait_sec = 0.25\n", 0.25),
                ("[timeouts]\nqueue_wait_sec = 3600\n", 3600),
            ]
            for index, (text, expected) in enumerate(cases):
                home = tmp_path / f"home_{index}"
                home.mkdir()
                write_file(home / "config.toml", text)
                with self.subTest(text=text):
                    cfg = load_config(home)
                    self.assertEqual(cfg["timeouts"]["queue_wait_sec"], expected)


class AgentConfigReportTest(unittest.TestCase):
    def test_broken_agent_reported_by_doctor_and_load_agent(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            orch_json(home, ["agent", "list"])
            write_file(home / "agents" / "broken.toml", "id = [\n")
            write_file(
                home / "agents" / "badfield.toml",
                "id = \"badfield\"\nkind = \"codex\"\nenabled = \"yes\"\n"
                "command = \"codex.cmd\"\ncapabilities = [\"exec_json\"]\n",
            )
            agents, errors = load_agents_report(home)
            self.assertNotIn("broken", agents)
            self.assertNotIn("badfield", agents)
            self.assertTrue(any("broken.toml" in item for item in errors), errors)
            self.assertTrue(any("badfield.toml" in item for item in errors), errors)
            with self.assertRaises(OrchError) as ctx:
                load_agent("broken", home)
            self.assertEqual(ctx.exception.code, "config_invalid")
            with self.assertRaises(OrchError) as ctx2:
                load_agent("badfield", home)
            self.assertEqual(ctx2.exception.code, "config_invalid")
            with self.assertRaises(OrchError) as ctx3:
                load_agent("missing", home)
            self.assertEqual(ctx3.exception.code, "not_found")
            data, proc = orch_json(home, ["doctor"], expect_ok=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(data["ok"])
            check = data["checks"]["agent_configs"]
            self.assertFalse(check["ok"])
            self.assertIn("broken.toml", check["detail"])
            self.assertIn("badfield.toml", check["detail"])


class CliJsonErrorTest(unittest.TestCase):
    def test_parse_errors_follow_json_mode_without_stderr_usage(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            commands = [
                ["task", "integrate", "id", "--reset", "--continue", "--json"],
                ["task", "submit", "--json"],
                ["--json"],
            ]
            for args in commands:
                with self.subTest(args=args):
                    proc = run_orch(home, args)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertEqual(proc.stderr.strip(), "")
                    lines = [line for line in proc.stdout.splitlines() if line.strip()]
                    self.assertEqual(len(lines), 1, proc.stdout)
                    data = json.loads(lines[0])
                    self.assertFalse(data["ok"])
                    self.assertEqual(data["error"]["code"], "invalid_argument")
            text_proc = run_orch(home, ["task", "submit"])
            self.assertEqual(text_proc.returncode, 2)
            self.assertIn("ERROR [invalid_argument]", text_proc.stderr)
            self.assertNotIn("Traceback", text_proc.stderr)
            help_proc = run_orch(home, ["--help"])
            self.assertEqual(help_proc.returncode, 0)
            self.assertIn("usage:", help_proc.stdout.lower())


if __name__ == "__main__":
    unittest.main()
