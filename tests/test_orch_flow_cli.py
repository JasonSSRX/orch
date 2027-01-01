from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from orch_flow.cli import main
from orch_flow.common import timestamp


class CliTests(unittest.TestCase):
    def test_help_without_command(self):
        with patch("sys.stdout", new_callable=io.StringIO) as captured:
            self.assertEqual(main([]), 2)
        self.assertIn("orch-flow", captured.getvalue())
        self.assertIn("precheck", captured.getvalue())

    def test_precheck_human_output_includes_gate_status_and_tail(self):
        output = {
            "ok": False,
            "task_id": "t1",
            "report_path": "report.json",
            "gate": {"status": "failed", "gate_sec": 1.25, "gate_log": "full.log"},
            "gate_tail": ["last line", "error line"],
            "failures": [{"check": "gate"}],
        }
        with patch("orch_flow.cli.run_precheck", return_value=(1, output)), patch("builtins.print") as printer:
            self.assertEqual(main(["precheck", "t1", "--allow", "a.py"]), 1)
        rendered = "\n".join(str(call.args[0]) for call in printer.call_args_list)
        self.assertIn("gate: failed (1.25s)", rendered)
        self.assertIn("last line\nerror line", rendered)
        self.assertNotIn("full.log", rendered)

    def test_nonpositive_timeouts_return_argument_error(self):
        invalid_args = (
            ["precheck", "t1", "--allow", "a.py", "--gate-timeout", "0"],
            ["review", "t1", "--timeout", "-1"],
            ["review", "t1", "--wait-timeout", "0"],
            ["land", "t1", "--allow", "a.py", "--gate-timeout", "0"],
            ["dispatch", "--project", "p1", "--title", "t", "--permission", "read-only", "--prompt-file", "p.md", "--timeout", "0"],
        )
        for argv in invalid_args:
            with self.subTest(argv=argv), patch("sys.stderr"):
                with self.assertRaises(SystemExit) as raised:
                    main(argv)
            self.assertEqual(raised.exception.code, 2)

    def test_dispatch_help_is_registered(self):
        with patch("sys.stdout") as stdout:
            with self.assertRaises(SystemExit) as raised:
                main(["dispatch", "--help"])
        self.assertEqual(raised.exception.code, 0)
        rendered = "".join(str(call.args[0]) for call in stdout.write.call_args_list)
        self.assertIn("--prompt-file", rendered)
        self.assertIn("--routing-file", rendered)

    def test_land_help_and_apply_are_registered(self):
        with patch("sys.stdout") as stdout:
            with self.assertRaises(SystemExit) as raised:
                main(["land", "--help"])
        self.assertEqual(raised.exception.code, 0)
        rendered = "".join(str(call.args[0]) for call in stdout.write.call_args_list)
        self.assertIn("--apply", rendered)
        self.assertIn("--review-report", rendered)
        self.assertIn("--precheck-report", rendered)

    def test_reused_gate_human_output_is_marked(self):
        precheck = {"ok": True, "task_id": "t1", "report_path": "pre.json",
                    "gate": {"status": "passed", "gate_sec": 2.5, "reused": True}}
        land = {"ok": True, "task_id": "t1", "applied": True, "report_path": "land.json",
                "main_gate": {"status": "passed", "reused": True}}
        with patch("orch_flow.cli.run_precheck", return_value=(0, precheck)), patch("builtins.print") as printer:
            self.assertEqual(main(["precheck", "t1", "--allow", "a.py"]), 0)
        self.assertIn("gate: passed (2.5s reused)", "\n".join(str(call.args[0]) for call in printer.call_args_list))
        with patch("orch_flow.cli.run_land", return_value=(0, land)), patch("builtins.print") as printer:
            self.assertEqual(main(["land", "t1", "--allow", "a.py", "--precheck-report", "pre.json"]), 0)
        self.assertIn("main gate: passed (reused)", "\n".join(str(call.args[0]) for call in printer.call_args_list))

    def test_land_dispatches_to_runner_and_json_mode(self):
        output = {"ok": True, "task_id": "t1", "applied": False, "report_path": "land.json"}
        stdout = io.StringIO()
        with patch("orch_flow.cli.run_land", return_value=(0, output)) as runner, patch("sys.stdout", stdout):
            self.assertEqual(main(["land", "t1", "--allow", "a.py", "--json"]), 0)
        runner.assert_called_once()
        self.assertEqual(json.loads(stdout.getvalue()), output)

    def test_dispatch_failure_prints_error_and_candidate_details(self):
        output = {
            "ok": False,
            "agent": None,
            "routing_source": "route",
            "task_id": None,
            "report_path": "dispatch-report.json",
            "warnings": [],
            "attempts": [{"agent": "opencode", "reason": "missing_or_disabled"}],
            "error": "所有候选 agent 均不可用",
        }
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("orch_flow.cli.run_dispatch", return_value=(1, output)), patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            code = main(["dispatch", "--project", "p1", "--title", "t", "--permission", "read-only", "--prompt-file", "prompt.md"])
        self.assertEqual(code, 1)
        self.assertIn("所有候选 agent 均不可用", stderr.getvalue())
        rendered = stdout.getvalue()
        self.assertIn("agent: 未选择 (route)", rendered)
        self.assertIn("task: 未提交", rendered)
        self.assertIn("report: dispatch-report.json", rendered)
        self.assertIn("warnings: 无", rendered)
        self.assertIn("attempt: opencode", rendered)
        self.assertIn("missing_or_disabled", rendered)

    def test_dispatch_human_output_displays_capacity_fields(self):
        output = {
            "ok": True, "agent": "codex", "routing_source": "route", "task_id": None,
            "report_path": "dispatch.json", "warnings": [],
            "capacity": {"policy": "least_pressure", "global_running": 0, "global_limit": 5},
            "attempts": [{"agent": "codex", "reason": "selected_least_pressure", "decision": "selected",
                          "capacity": {"running": 1, "queued": 0, "limit": 4, "full": False, "pressure": 0}}],
        }
        stdout = io.StringIO()
        with patch("orch_flow.cli.run_dispatch", return_value=(0, output)), patch("sys.stdout", stdout):
            self.assertEqual(main(["dispatch", "--project", "p1", "--title", "t", "--permission", "read-only", "--prompt-file", "prompt.md"]), 0)
        rendered = stdout.getvalue()
        self.assertIn("capacity: least_pressure global=0/5", rendered)
        self.assertIn("decision=selected", rendered)
        self.assertIn("running=1 queued=0 limit=4 full=false pressure=0", rendered)

    def test_dispatch_human_output_keeps_legacy_attempts_quiet(self):
        output = {"ok": False, "agent": None, "routing_source": "route", "task_id": None,
                  "report_path": "dispatch.json", "warnings": [], "attempts": [{"agent": "a", "reason": "unavailable"}]}
        stdout = io.StringIO()
        with patch("orch_flow.cli.run_dispatch", return_value=(1, output)), patch("sys.stdout", stdout), patch("sys.stderr"):
            main(["dispatch", "--project", "p1", "--title", "t", "--permission", "read-only", "--prompt-file", "prompt.md"])
        rendered = stdout.getvalue()
        self.assertNotIn("decision=None", rendered)
        self.assertNotIn("running=", rendered)
        self.assertNotIn("capacity:", rendered)
        self.assertIn("attempt: a — unavailable", rendered)

    def test_land_failure_prints_human_summary_and_error_once(self):
        output = {
            "ok": False,
            "task_id": "t1",
            "applied": True,
            "report_path": "land-report.json",
            "error": "accept_write_failed: cannot write draft",
        }
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("orch_flow.cli.run_land", return_value=(1, output)), patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            code = main(["land", "t1", "--allow", "a.py"])
        self.assertEqual(code, 1)
        self.assertIn("report: land-report.json", stdout.getvalue())
        self.assertIn("applied: true", stdout.getvalue())
        self.assertEqual(stderr.getvalue().count("accept_write_failed: cannot write draft"), 1)

    def test_root_help_description_mentions_dispatch(self):
        stdout = io.StringIO()
        with patch("sys.stdout", stdout), self.assertRaises(SystemExit) as raised:
            main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("任务 dispatch", stdout.getvalue())

    def test_timestamp_has_unique_suffix(self):
        self.assertNotEqual(timestamp(), timestamp())

    def test_review_human_output_prints_warning_fields(self):
        output = {
            "verdict": "PASS",
            "summary": "summary",
            "blockers": "无",
            "review_task_id": "r1",
            "report_path": "result.md",
            "prompt_path": "prompt.md",
            "warning": "cleanup 失败: unavailable",
            "warnings": ["project list 获取 project_path 失败"],
        }
        with patch("orch_flow.cli.run_review", return_value=(0, output)), patch("builtins.print") as printer:
            self.assertEqual(main(["review", "t1"]), 0)
        rendered = "\n".join(str(call.args[0]) for call in printer.call_args_list)
        self.assertIn("cleanup 失败", rendered)
        self.assertIn("project list 获取 project_path 失败", rendered)
