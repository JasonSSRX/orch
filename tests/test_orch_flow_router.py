from __future__ import annotations

import json
import io
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from orch_flow.common import FlowError, OrchError
from orch_flow.cli import main
from orch_flow.router import DEFAULT_LIMITS, DEFAULT_ROUTING, _load_limits, _load_routes, _orch_home, run_dispatch
from orch.adapters.builtins import default_limits


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.prompt = self.root / "prompt.md"
        self.prompt.write_text("do work", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def args(self, **overrides):
        values = dict(project="p1", title="task", permission="read-only", prompt_file=str(self.prompt), kind=None,
                      agent=None, task_type=None, timeout=1800, priority="normal", scope=None, base_ref=None,
                      parent_task=None, routing_file=None, dry_run=False, report_dir=str(self.root / "reports"))
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_explicit_agent_ignores_invalid_routing_and_mismatch(self):
        args = self.args(agent="codex", kind="review", permission="workspace-write", routing_file=str(self.root / "bad.toml"))
        with patch("orch_flow.router.run_orch", return_value={"task": {"task_id": "t1"}}) as orch:
            code, result = run_dispatch(args)
        self.assertEqual(code, 0)
        self.assertEqual((result["agent"], result["routing_source"], result["task_id"]), ("codex", "explicit", "t1"))
        self.assertIsNone(result["route"])
        orch.assert_called_once()
        self.assertEqual(orch.call_args.args[0], [
            "task", "submit", "--project", "p1", "--title", "task", "--agent", "codex", "--task-type", "review",
            "--permission", "workspace-write", "--prompt-file", str(self.prompt.resolve()), "--timeout", "1800",
            "--priority", "normal", "--json",
        ])
        self.assertIsNone(result["routing_file"])

    def test_default_routes_and_kind_task_type(self):
        routes, fallbacks = _load_routes(DEFAULT_ROUTING)
        self.assertEqual(routes, {"implement": "codex", "review": "opencode", "deep-review": "claude", "data-review": "trae"})
        self.assertTrue(all(not values for values in fallbacks.values()))
        for kind, permission, task_type in (("implement", "workspace-write", "edit"), ("review", "read-only", "review"),
                                             ("deep-review", "read-only", "review"), ("data-review", "read-only", "review")):
            with self.subTest(kind=kind), patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=[
                    {"tasks": []}, {"tasks": []},
                    {"agents": [{"id": routes[kind], "enabled": True, "capabilities": ["read_only", "workspace_write"]}]},
                    {"available": True}, {"task": {"task_id": "t2"}}]) as orch:
                code, result = run_dispatch(self.args(kind=kind, permission=permission))
            self.assertEqual(code, 0)
            self.assertEqual(result["agent"], routes[kind])
            self.assertEqual(result["route"], kind)
            submit = orch.call_args.args[0]
            self.assertEqual(submit[submit.index("--task-type") + 1], task_type)

    def test_permission_mismatch_and_bad_route_are_exit_two(self):
        code, output = run_dispatch(self.args(kind="implement", permission="read-only"))
        self.assertEqual(code, 2)
        self.assertIn("不匹配", output["error"])
        bad = self.root / "bad.toml"
        bad.write_text("version = 2", encoding="utf-8")
        code, output = run_dispatch(self.args(routing_file=str(bad)))
        self.assertEqual(code, 2)
        self.assertTrue(Path(output["report_path"]).is_file())

    def test_invalid_route_files_report_exit_two(self):
        invalid = ("missing", "version=1\n[routes]\nimplement='a'\n", "version=1\n[routes]\nimplement='a'\nreview='b'\ndeep-review='c'\ndata-review='d'\n[fallbacks]\nreview='not-list'\n", "version = [")
        for index, content in enumerate(invalid):
            with self.subTest(index=index):
                route = self.root / f"invalid-{index}.toml"
                if content != "missing":
                    route.write_text(content, encoding="utf-8")
                code, result = run_dispatch(self.args(routing_file=str(route)))
                self.assertEqual(code, 2)
                self.assertFalse(result["ok"])
                self.assertTrue(Path(result["report_path"]).is_file())

    def test_disabled_or_incapable_primary_uses_fallback(self):
        config = self.root / "fallback.toml"
        config.write_text('version=1\n[routes]\nimplement="a"\nreview="b"\ndeep-review="c"\ndata-review="d"\n[fallbacks]\nreview=["d", "c"]\n', encoding="utf-8")
        agents = {"agents": [
            {"id": "b", "enabled": False, "capabilities": ["read_only"]},
            {"id": "d", "enabled": True, "capabilities": ["workspace_write"]},
            {"id": "c", "enabled": True, "capabilities": ["read_only"]},
        ]}
        with patch("orch_flow.router.run_orch", side_effect=[agents, {"available": True}, {"task": {"task_id": "fallback-task"}}]) as orch:
            code, result = run_dispatch(self.args(routing_file=str(config), task_type="research"))
        self.assertEqual(code, 0)
        self.assertEqual(result["agent"], "c")
        self.assertEqual(result["task_type"], "research")
        self.assertEqual([item["reason"] for item in result["attempts"]], ["missing_or_disabled", "capability_mismatch", "available"])
        self.assertEqual(orch.call_args.args[0][orch.call_args.args[0].index("--agent") + 1], "c")

    def test_fallback_and_dry_run(self):
        config = self.root / "routes.toml"
        config.write_text('version=1\n[routes]\nimplement="a"\nreview="b"\ndeep-review="c"\ndata-review="d"\n[fallbacks]\nreview=["c"]\n', encoding="utf-8")
        with patch.dict(os.environ, {"ORCH_CMD": "probe-secret"}), patch("orch_flow.router.run_orch", side_effect=[
                {"agents": [{"id": "b", "enabled": True, "capabilities": ["read_only"]}, {"id": "c", "enabled": True, "capabilities": ["read_only"]}]},
                RuntimeError("probe-secret timed out"), {"available": True}]) as orch:
            code, result = run_dispatch(self.args(routing_file=str(config), dry_run=True))
        self.assertEqual(code, 0)
        self.assertEqual(result["agent"], "c")
        self.assertIn("<redacted>", result["attempts"][0]["reason"])
        self.assertNotIn("probe-secret", result["attempts"][0]["reason"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(orch.call_count, 3)
        self.assertTrue(Path(result["report_path"]).is_file())
        self.assertEqual(json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))["agent"], "c")

    def test_fallback_empty_and_submit_error(self):
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=[
                {"tasks": []}, {"tasks": []},
                {"agents": [{"id": "opencode", "enabled": True, "capabilities": ["read_only"]}]},
                {"available": False}]) as orch:
            code, result = run_dispatch(self.args())
        self.assertEqual(code, 1)
        self.assertEqual(result["attempts"][0]["agent"], "opencode")
        self.assertEqual(orch.call_count, 4)
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=[
                {"tasks": []}, {"tasks": []},
                {"agents": [{"id": "opencode", "enabled": True, "capabilities": ["read_only"]}]},
                {"available": True}, OrchError("orch returned failure")]):
            code, result = run_dispatch(self.args())
        self.assertEqual(code, 1)
        self.assertIn("orch returned failure", result["error"])

    def test_agent_list_failure_and_empty_prompt_are_reported(self):
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=[
                {"tasks": []}, {"tasks": []}, RuntimeError("list failed")]) as orch:
            code, result = run_dispatch(self.args())
        self.assertEqual(code, 1)
        self.assertEqual(result["reason"], "agent_list_failed")
        self.assertIn("list failed", result["error"])
        self.assertEqual(result["error"].count("agent_list_failed:"), 1)
        self.assertTrue(Path(result["report_path"]).is_file())
        self.assertEqual(orch.call_args.args[0], ["agent", "list", "--json"])
        self.assertEqual(orch.call_count, 3)
        self.prompt.write_text("", encoding="utf-8")
        with patch("orch_flow.router.run_orch") as orch:
            code, result = run_dispatch(self.args(agent="codex"))
        self.assertEqual(code, 2)
        self.assertIn("不能为空", result["error"])
        self.assertTrue(Path(result["report_path"]).is_file())
        orch.assert_not_called()

    def test_route_failures_include_warnings_in_json_and_report(self):
        failures = (
            (RuntimeError("list unavailable"), "agent_list_failed"),
            ([{"agents": [{"id": "opencode", "enabled": False, "capabilities": ["read_only"]}]}], "all_candidates_unavailable"),
        )
        for responses, reason in failures:
            with self.subTest(reason=reason):
                stdout = io.StringIO()
                side_effect = [{"tasks": []}, {"tasks": []}, *responses] if isinstance(responses, list) else [{"tasks": []}, {"tasks": []}, responses]
                with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=side_effect), patch("sys.stdout", stdout):
                    code = main([
                        "dispatch", "--project", "p1", "--title", "failed route", "--permission", "read-only",
                        "--prompt-file", str(self.prompt), "--report-dir", str(self.root / reason), "--json",
                    ])
                self.assertEqual(code, 1)
                payload = json.loads(stdout.getvalue())
                self.assertEqual(payload["reason"], reason)
                self.assertEqual(payload["warnings"], [])
                self.assertEqual(payload["capacity_policy"], "least_pressure")
                if reason == "agent_list_failed":
                    self.assertEqual(payload["attempts"], [])
                    self.assertIsNone(payload["capacity"]["selected"])
                else:
                    self.assertTrue(payload["attempts"])
                    self.assertIn("capacity", payload["attempts"][0])
                    self.assertEqual(payload["capacity"]["candidate_count"], 1)
                    self.assertIsNone(payload["capacity"]["selected"])
                report = json.loads(Path(payload["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(report["warnings"], [])
        self.prompt.write_bytes(b"prompt\xff")
        with patch("orch_flow.router.run_orch", return_value={"task": {"task_id": "binary-safe"}}) as orch:
            code, result = run_dispatch(self.args(agent="codex"))
        self.assertEqual(code, 0)
        self.assertEqual(result["task_id"], "binary-safe")
        orch.assert_called_once()
        with patch("orch_flow.router.run_orch") as orch:
            code, result = run_dispatch(self.args(agent=""))
        self.assertEqual(code, 2)
        self.assertIn("不能为空", result["error"])
        orch.assert_not_called()

    def capacity_route(self, *, fallbacks="[\"fallback\"]", extra=""):
        route = self.root / "capacity.toml"
        route.write_text(
            'version=1\n[routes]\nimplement="primary"\nreview="primary"\ndeep-review="primary"\ndata-review="primary"\n'
            f'[fallbacks]\nimplement={fallbacks}\nreview=[]\ndeep-review=[]\ndata-review=[]\n[capacity]\nenabled=true\n{extra}', encoding="utf-8")
        return route

    def capacity_args(self, route=None, **overrides):
        values = {"routing_file": str(route or self.capacity_route()), "kind": "implement", "permission": "workspace-write", "dry_run": True}
        values.update(overrides)
        return self.args(**values)

    def test_capacity_schema_and_least_pressure_selection(self):
        route = self.capacity_route(extra="")
        responses = [
            {"tasks": [{"agent_id": "primary"}, {"agent_id": "other"}]},
            {"tasks": [{"agent_id": "primary"}]},
            {"agents": [{"id": "primary", "enabled": True, "capabilities": ["workspace_write"]},
                        {"id": "fallback", "enabled": True, "capabilities": ["workspace_write"]}]},
            {"available": True}, {"available": True},
        ]
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=responses):
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 0)
        self.assertEqual(result["capacity_policy"], "least_pressure")
        self.assertEqual(result["capacity"]["global_running"], 2)
        self.assertEqual(result["capacity"]["global_queued"], 1)
        self.assertEqual(result["capacity"]["selected"]["agent"], "fallback")
        self.assertEqual(result["attempts"][0]["reason"], "not_selected_busier")
        self.assertEqual(result["attempts"][1]["decision"], "selected")
        self.assertEqual(result["attempts"][0]["capacity"], {"running": 1, "queued": 1, "limit": 1, "free_slots": 0, "full": True, "pressure": 1})
        self.assertEqual(result["attempts"][1]["capacity"], {"running": 0, "queued": 0, "limit": 1, "free_slots": 1, "full": False, "pressure": 0})
        self.assertEqual(result["capacity"]["selected"], {"agent": "fallback", "route_index": 1, "running": 0, "queued": 0, "limit": 1, "free_slots": 1, "full": False, "pressure": 0})
        self.assertEqual(result["capacity"]["candidate_count"], 2)

    def test_capacity_tie_keeps_route_priority_and_counts_non_candidate(self):
        route = self.capacity_route()
        responses = [
            {"tasks": [{"agent_id": "unrelated"}]}, {"tasks": []},
            {"agents": [{"id": "primary", "enabled": True, "capabilities": ["workspace_write"]},
                        {"id": "fallback", "enabled": True, "capabilities": ["workspace_write"]}]},
            {"available": True}, {"available": True},
        ]
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=responses):
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 0)
        self.assertEqual(result["agent"], "primary")
        self.assertEqual(result["attempts"][1]["reason"], "not_selected_route_priority")
        self.assertEqual(result["capacity"]["global_running"], 1)

    def test_capacity_full_flag_selects_idle_fallback_and_deduplicates(self):
        route = self.capacity_route(fallbacks='["primary", "fallback"]')
        responses = [{"tasks": [{"agent_id": "primary"}]}, {"tasks": []},
                     {"agents": [{"id": "primary", "enabled": True, "capabilities": ["workspace_write"]},
                                  {"id": "fallback", "enabled": True, "capabilities": ["workspace_write"]}]},
                     {"available": True}, {"available": True}]
        (self.root / "config.toml").write_text("[limits]\nprimary = 1\nfallback = 1\n", encoding="utf-8")
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=responses):
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 0)
        self.assertEqual(result["agent"], "fallback")
        self.assertEqual([item["agent"] for item in result["attempts"]], ["primary", "fallback"])
        self.assertEqual([item["route_index"] for item in result["attempts"]], [0, 1])
        self.assertEqual(result["attempts"][0]["reason"], "not_selected_busier")
        self.assertEqual(result["capacity"]["candidate_count"], 2)
        self.assertEqual(result["capacity"]["selected"]["route_index"], 1)

    def test_capacity_pressure_breaks_full_candidate_tie(self):
        route = self.capacity_route()
        (self.root / "config.toml").write_text("[limits]\nprimary = 1\nfallback = 1\n", encoding="utf-8")
        responses = [
            {"tasks": [{"agent_id": "primary"}, {"agent_id": "fallback"}]},
            {"tasks": [{"agent_id": "primary"}, {"agent_id": "primary"}, {"agent_id": "fallback"}, {"agent_id": "fallback"}, {"agent_id": "fallback"}, {"agent_id": "fallback"}, {"agent_id": "fallback"}]},
            {"agents": [{"id": "primary", "enabled": True, "capabilities": ["workspace_write"]}, {"id": "fallback", "enabled": True, "capabilities": ["workspace_write"]}]},
            {"available": True}, {"available": True},
        ]
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=responses):
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 0)
        self.assertEqual(result["agent"], "primary")
        self.assertEqual(result["attempts"][1]["reason"], "not_selected_busier")

    def test_capacity_global_full_only_warns(self):
        route = self.capacity_route(fallbacks="[]")
        (self.root / "config.toml").write_text("[limits]\nglobal = 1\n", encoding="utf-8")
        responses = [{"tasks": [{"agent_id": "other"}]}, {"tasks": []},
                     {"agents": [{"id": "primary", "enabled": True, "capabilities": ["workspace_write"]}]}, {"available": True}]
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=responses):
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 0)
        self.assertIn("global_concurrency_full", result["warnings"])

    def test_capacity_invalid_tasks_fail_closed_before_agent_list(self):
        route = self.capacity_route(fallbacks="[]")
        for payload in ({"tasks": [{"agent_id": ""}]}, {"tasks": ["bad"]}, {"tasks": "bad"}, ["bad"]):
            with self.subTest(payload=payload), patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", return_value=payload) as orch:
                code, result = run_dispatch(self.capacity_args(route))
            self.assertEqual(code, 1)
            self.assertEqual(result["reason"], "capacity_unavailable")
            self.assertEqual(result["attempts"], [])
            self.assertIsNone(result["capacity"])
            self.assertEqual(orch.call_count, 1)
        route = self.capacity_route(fallbacks="[]")
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=[{"tasks": []}, RuntimeError("queued unavailable")]) as orch:
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 1)
        self.assertEqual(result["reason"], "capacity_unavailable")
        self.assertEqual(orch.call_count, 2)

    def test_capacity_config_validation_and_default_drift(self):
        self.assertEqual(DEFAULT_LIMITS, default_limits())
        route = self.capacity_route(fallbacks="[]")
        invalid_values = ("false", "0", "-1", "1.5", '"one"')
        for value in invalid_values:
            with self.subTest(value=value):
                (self.root / "config.toml").write_text(f"[limits]\ncodex = {value}\n", encoding="utf-8")
                with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch") as orch:
                    code, result = run_dispatch(self.capacity_args(route))
                self.assertEqual(code, 1)
                self.assertEqual(result["reason"], "capacity_unavailable")
                orch.assert_not_called()

    def test_capacity_agent_list_failure_keeps_summary_and_explicit_bypasses(self):
        route = self.capacity_route(fallbacks="[]")
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", side_effect=[{"tasks": []}, {"tasks": []}, RuntimeError("agent list down")]):
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 1)
        self.assertEqual(result["reason"], "agent_list_failed")
        self.assertEqual(result["capacity_policy"], "least_pressure")
        self.assertEqual(result["attempts"], [])
        self.assertIsNone(result["capacity"]["selected"])
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}), patch("orch_flow.router.run_orch", return_value={"task": {"task_id": "explicit"}}) as orch:
            code, result = run_dispatch(self.args(agent="codex"))
        self.assertEqual(code, 0)
        self.assertEqual(result["capacity_policy"], "bypass")
        orch.assert_called_once()

    def test_orch_home_environment_matrix_and_runtime_resolution(self):
        local = self.root / "local"
        home = self.root / "home"
        cases = ((str(self.root / "orch"), str(local), (self.root / "orch").resolve()),
                 ("", str(local), local / "orch-data"), (None, str(local), local / "orch-data"),
                 ("", None, home / ".orch-data"), (None, None, home / ".orch-data"))
        for orch_home, local_app_data, expected in cases:
            with self.subTest(orch_home=orch_home, local_app_data=local_app_data):
                env = {}
                if orch_home is not None:
                    env["ORCH_HOME"] = orch_home
                if local_app_data is not None:
                    env["LOCALAPPDATA"] = local_app_data
                with patch.dict(os.environ, env, clear=True), patch("orch_flow.router.Path.home", return_value=home):
                    self.assertEqual(_orch_home(), expected)
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root / "first")}, clear=True):
            self.assertEqual(_orch_home(), (self.root / "first").resolve())
            os.environ["ORCH_HOME"] = str(self.root / "second")
            self.assertEqual(_orch_home(), (self.root / "second").resolve())

    def test_limits_file_matrix_and_default_agent_limit(self):
        route = self.capacity_route(fallbacks="[]")
        cases = (("missing", None, DEFAULT_LIMITS), ("no_limits", "[timeouts]\ntask_sec = 1\n", DEFAULT_LIMITS),
                 ("partial", "[limits]\nglobal = 7\n", {**DEFAULT_LIMITS, "global": 7}),
                 ("not_table", 'limits = "bad"\n', FlowError), ("not_array", "limits = []\n", FlowError),
                 ("toml_error", "[limits\n", FlowError))
        for name, content, expected in cases:
            with self.subTest(name=name):
                config = self.root / "config.toml"
                if config.exists() and config.is_file():
                    config.unlink()
                if content is not None:
                    config.write_text(content, encoding="utf-8")
                with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}, clear=True):
                    if expected is FlowError:
                        with self.assertRaises(FlowError) as raised:
                            _load_limits()
                        self.assertEqual(raised.exception.code, 1)
                    else:
                        self.assertEqual(_load_limits(), expected)
        config = self.root / "config.toml"
        if config.exists():
            config.unlink()
        config.mkdir()
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}, clear=True):
            with self.assertRaises(FlowError) as raised:
                _load_limits()
        self.assertEqual(raised.exception.code, 1)
        config.rmdir()
        config.write_text("[limits]\ndefault_agent_concurrency = 4\n", encoding="utf-8")
        responses = [{"tasks": [{"agent_id": "primary"}]}, {"tasks": []},
                     {"agents": [{"id": "primary", "enabled": True, "capabilities": ["workspace_write"]}]}, {"available": True}]
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}, clear=True), patch("orch_flow.router.run_orch", side_effect=responses):
            code, result = run_dispatch(self.capacity_args(route))
        self.assertEqual(code, 0)
        self.assertEqual(result["attempts"][0]["capacity"]["limit"], 4)

    def test_task_snapshot_failure_and_agent_id_matrix_fail_closed(self):
        route = self.capacity_route(fallbacks="[]")
        cases = (OrchError("orch nonzero"), json.JSONDecodeError("invalid JSON", "", 0),
                 {"tasks": [{"agent_id": None}]}, {"tasks": [{"agent_id": 3}]},
                 {"tasks": [{}]})
        for failure in cases:
            with self.subTest(failure=repr(failure)), patch.dict(os.environ, {"ORCH_HOME": str(self.root)}, clear=True), patch("orch_flow.router.run_orch", side_effect=failure) as orch:
                code, result = run_dispatch(self.capacity_args(route))
            self.assertEqual(code, 1)
            self.assertEqual(result["reason"], "capacity_unavailable")
            self.assertEqual(result["attempts"], [])
            self.assertIsNone(result["capacity"])
            self.assertEqual(orch.call_count, 1)
            if isinstance(failure, OrchError):
                self.assertIn("orch nonzero", result["error"])

    def test_auto_routes_and_explicit_agent_bypasses_invalid_capacity(self):
        route = self.capacity_route(fallbacks="[]")
        with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}, clear=True), patch("orch_flow.router.run_orch", side_effect=[
                {"tasks": []}, {"tasks": []}, {"agents": [{"id": "primary", "enabled": True, "capabilities": ["workspace_write"]}]}, {"available": True}]):
            code, result = run_dispatch(self.capacity_args(route, agent="auto"))
        self.assertEqual(code, 0)
        self.assertEqual(result["routing_source"], "route")
        self.assertEqual(result["agent"], "primary")
        for failure in ("[limits]\ncodex = \"bad\"\n", None):
            config = self.root / "config.toml"
            if failure is None:
                if config.exists():
                    config.unlink()
                config.mkdir()
            else:
                if config.exists() and config.is_dir():
                    config.rmdir()
                config.write_text(failure, encoding="utf-8")
            with patch.dict(os.environ, {"ORCH_HOME": str(self.root)}, clear=True), patch("orch_flow.router.run_orch", side_effect=[{"task": {"task_id": "explicit"}}]) as orch:
                code, result = run_dispatch(self.args(agent="codex", routing_file=str(self.root / "missing-routing.toml")))
            self.assertEqual(code, 0)
            self.assertEqual(result["capacity_policy"], "bypass")
            self.assertEqual(orch.call_count, 1)
            self.assertTrue(orch.call_args.args[0][0:2] == ["task", "submit"])
            self.assertFalse(any(call.args[0][:3] == ["task", "list", "--status"] or call.args[0][:2] == ["agent", "list"] for call in orch.call_args_list))
        if config.is_dir():
            config.rmdir()

    def test_disabled_agent_list_error_has_single_prefix(self):
        route = self.root / "disabled.toml"
        route.write_text('version=1\n[routes]\nimplement="a"\nreview="b"\ndeep-review="c"\ndata-review="d"\n[fallbacks]\n', encoding="utf-8")
        with patch("orch_flow.router.run_orch", side_effect=RuntimeError("agent_list_failed: unavailable")):
            code, result = run_dispatch(self.args(routing_file=str(route), dry_run=True))
        self.assertEqual(code, 1)
        self.assertEqual(result["reason"], "agent_list_failed")
        self.assertEqual(result["error"].count("agent_list_failed:"), 1)

    def test_capacity_route_table_validation_and_disabled_compatibility(self):
        base = 'version=1\n[routes]\nimplement="a"\nreview="b"\ndeep-review="c"\ndata-review="d"\n[fallbacks]\n'
        invalid = ("capacity = []\n" + base, base + "[capacity]\n", base + "[capacity]\nenabled = \"true\"\n", base + "[capacity]\nenabled = true\nextra = 1\n")
        for index, content in enumerate(invalid):
            path = self.root / f"capacity-invalid-{index}.toml"
            path.write_text(content, encoding="utf-8")
            with self.subTest(index=index):
                with self.assertRaises(FlowError) as raised:
                    _load_routes(path)
                self.assertEqual(getattr(raised.exception, "code", None), 2)
        disabled = self.root / "capacity-disabled.toml"
        disabled.write_text(base + "[capacity]\nenabled = false\n", encoding="utf-8")
        with patch("orch_flow.router.run_orch", side_effect=[
                {"agents": [{"id": "b", "enabled": True, "capabilities": ["read_only"]}]}, {"available": True}]) as orch:
            code, result = run_dispatch(self.args(routing_file=str(disabled), kind="review", dry_run=True))
        self.assertEqual(code, 0)
        self.assertEqual(result["capacity_policy"], "disabled")
        self.assertIsNone(result["capacity"])
        self.assertEqual(orch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
