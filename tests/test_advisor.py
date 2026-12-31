import hashlib
import json
import unittest
from pathlib import Path

from helpers import (
    PYTHON, create_project, execute_sql, init_home, orch_json, query_rows, submit,
    temp_dir, wait_task, write_config, write_file,
)

STUB_SOURCE = """import json
import pathlib
import sys
import time

mode = sys.argv[1]
capture = sys.argv[2] if len(sys.argv) > 2 else ""
request = sys.stdin.read()
if capture:
    pathlib.Path(capture).write_text(request, encoding="utf-8")
if mode == "ok":
    print(json.dumps({"schema_version": 1, "agent_ranking": ["mock", "codex", "unknown"],
                      "timeout_hint_sec": 900, "risk_flags": ["r1"], "labels": ["l1"]}))
elif mode == "invalid":
    print("{not-json")
elif mode == "bad_schema":
    print(json.dumps({"schema_version": 2, "agent_ranking": ["mock"]}))
elif mode == "bad_hint":
    print(json.dumps({"schema_version": 1, "agent_ranking": ["mock"], "timeout_hint_sec": 10}))
elif mode == "sleep":
    time.sleep(3)
    print(json.dumps({"schema_version": 1, "agent_ranking": ["mock"], "timeout_hint_sec": 900}))
elif mode == "exit1":
    sys.exit(1)
"""


def toml_str(value):
    return json.dumps(str(value))


class AdvisorTest(unittest.TestCase):
    def _setup_stub(self, home, tmp_path, mode="ok", timeout_ms=3000, model_card=True):
        init_home(home)
        advisors = home / "advisors"
        stub = advisors / "stub.py"
        stub.write_text(STUB_SOURCE, encoding="utf-8")
        capture = tmp_path / "captured_request.json"
        model_dir = home / "models" / "ml"
        lines = [
            'id = "ml"',
            'kind = "subprocess"',
            "command = [" + ", ".join([
                toml_str(PYTHON), toml_str(stub), toml_str(mode), toml_str(capture),
            ]) + "]",
            f"timeout_ms = {timeout_ms}",
            "max_response_bytes = 4096",
        ]
        if model_card:
            model_dir.mkdir(parents=True, exist_ok=True)
            write_file(model_dir / "model_card.json", json.dumps({"name": "stub", "version": "0.9.0"}))
            lines.append(f"model_dir = {toml_str(model_dir)}")
        (advisors / "ml.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return capture

    def test_default_rule_shadow_decision_and_files(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            init_home(home)
            project = create_project(home, tmp_path, "padv", "git")
            marker = "PROMPT_BODY_MARKER_XYZ"
            prompt_text = f"{marker}\nMOCK_WRITE out.txt ok\nMOCK_FINAL DONE\n"
            prompt = write_file(tmp_path / "p.txt", prompt_text)
            resp, _ = submit(home, project["id"], "plain title", prompt)
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            listed, _ = orch_json(home, ["advisor", "list", "--task", tid])
            self.assertEqual(len(listed["decisions"]), 1)
            decision = listed["decisions"][0]
            self.assertEqual(decision["attempt"], 1)
            self.assertEqual(decision["decision_type"], "task_submit")
            self.assertEqual(decision["provider_id"], "rule")
            self.assertEqual(decision["effective_provider_id"], "rule")
            self.assertEqual(decision["model_version"], "rule-v1")
            self.assertEqual(decision["mode"], "shadow")
            self.assertEqual(decision["advice_status"], "ok")
            self.assertFalse(decision["fallback_used"])
            self.assertEqual(decision["applied_fields"], [])
            expected_hash = hashlib.sha256(decision["input_json"].encode("utf-8")).hexdigest()
            self.assertEqual(decision["input_hash"], expected_hash)
            self.assertNotIn(marker, decision["input_json"])
            self.assertNotIn(marker, decision["advice_json"])
            inp = decision["input"]
            self.assertEqual(inp["schema_version"], 1)
            self.assertEqual(inp["task"]["title"], "plain title")
            self.assertEqual(inp["task"]["prompt_chars"], len(prompt_text))
            self.assertEqual(
                inp["task"]["prompt_sha256"],
                hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
            )
            self.assertEqual(inp["task"]["attempt"], 1)
            self.assertEqual(inp["task"]["requested_agent"], "mock")
            self.assertEqual(inp["task"]["project_id"], project["id"])
            self.assertIn("recent_task_count", inp["project_stats"])
            advice = decision["advice"]
            self.assertEqual(advice["schema_version"], 1)
            self.assertIn("mock", advice["agent_ranking"])
            self.assertEqual(advice["timeout_hint_sec"], 1800)
            self.assertEqual(advice["risk_flags"], [])
            self.assertEqual(advice["labels"], [])
            adv_dir = home / "runs" / tid / "turn_1" / "advisor"
            req_file = adv_dir / f"request_{decision['id']}.json"
            resp_file = adv_dir / f"response_{decision['id']}.json"
            self.assertTrue(req_file.is_file())
            self.assertTrue(resp_file.is_file())
            self.assertNotIn(marker, req_file.read_text(encoding="utf-8"))
            self.assertNotIn(marker, resp_file.read_text(encoding="utf-8"))
            status, _ = orch_json(home, ["task", "status", tid])
            self.assertEqual(status["timeout_sec"], 1800)
            result, _ = orch_json(home, ["task", "result", tid])
            self.assertEqual(result["advisor_decision_id"], decision["id"])

            # mode=off: no advisor call and no decision row
            write_config(home, '[advisor]\nmode = "off"\n')
            prompt2 = write_file(tmp_path / "p2.txt", "MOCK_FINAL OFF_OK\n")
            resp2, _ = submit(home, project["id"], "off task", prompt2)
            self.assertEqual(wait_task(home, resp2["task_id"])["status"], "done")
            off_list, _ = orch_json(home, ["advisor", "list", "--task", resp2["task_id"]])
            self.assertEqual(off_list["decisions"], [])
            self.assertFalse((home / "runs" / resp2["task_id"] / "turn_1" / "advisor").exists())

    def test_external_shadow_active_and_explicit_timeout(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            capture = self._setup_stub(home, tmp_path, "ok")
            project = create_project(home, tmp_path, "padv2", "git")
            marker = "EXT_PROMPT_MARKER_123"
            prompt = write_file(tmp_path / "p.txt", f"{marker}\nMOCK_FINAL OK_CASE\n")
            write_config(
                home,
                '[advisor]\nprovider = "ml"\nmode = "shadow"\n'
                'active_fields = ["timeout_hint_sec"]\n',
            )
            resp, _ = submit(home, project["id"], "shadow task", prompt)
            tid = resp["task_id"]
            self.assertEqual(resp["timeout_sec"], 1800)
            self.assertEqual(wait_task(home, tid)["status"], "done")
            dec = orch_json(home, ["advisor", "list", "--task", tid])[0]["decisions"][0]
            self.assertEqual(dec["provider_id"], "ml")
            self.assertEqual(dec["effective_provider_id"], "ml")
            self.assertEqual(dec["model_version"], "0.9.0")
            self.assertEqual(dec["mode"], "shadow")
            self.assertEqual(dec["advice_status"], "ok")
            self.assertFalse(dec["fallback_used"])
            self.assertEqual(dec["applied_fields"], [])
            self.assertEqual(dec["advice"]["timeout_hint_sec"], 900)
            self.assertEqual(dec["advice"]["agent_ranking"], ["mock"])
            status, _ = orch_json(home, ["task", "status", tid])
            self.assertEqual(status["timeout_sec"], 1800)
            captured = json.loads(capture.read_text(encoding="utf-8"))
            self.assertNotIn(marker, capture.read_text(encoding="utf-8"))
            self.assertEqual(captured["task"]["title"], "shadow task")
            self.assertEqual(captured["task"]["attempt"], 1)
            self.assertNotIn("prompt", captured["task"])
            self.assertTrue((home / "runs" / tid / "turn_1" / "advisor"
                             / f"response_{dec['id']}.json").is_file())

            # active applies timeout_hint_sec when --timeout not explicit
            write_config(
                home,
                '[advisor]\nprovider = "ml"\nmode = "active"\n'
                'active_fields = ["timeout_hint_sec"]\n',
            )
            resp2, _ = submit(home, project["id"], "active task", prompt)
            self.assertEqual(resp2["timeout_sec"], 900)
            self.assertEqual(wait_task(home, resp2["task_id"])["status"], "done")
            dec2 = orch_json(home, ["advisor", "list", "--task", resp2["task_id"]])[0]["decisions"][0]
            self.assertEqual(dec2["applied_fields"], ["timeout_hint_sec"])
            self.assertEqual(dec2["advice_status"], "ok")
            st2, _ = orch_json(home, ["task", "status", resp2["task_id"]])
            self.assertEqual(st2["timeout_sec"], 900)

            # explicit --timeout wins over advisor hint
            resp3, _ = submit(home, project["id"], "explicit timeout", prompt,
                              extra=["--timeout", "1200"])
            self.assertEqual(resp3["timeout_sec"], 1200)
            self.assertEqual(wait_task(home, resp3["task_id"])["status"], "done")
            dec3 = orch_json(home, ["advisor", "list", "--task", resp3["task_id"]])[0]["decisions"][0]
            self.assertEqual(dec3["applied_fields"], [])
            st3, _ = orch_json(home, ["task", "status", resp3["task_id"]])
            self.assertEqual(st3["timeout_sec"], 1200)

            # status reports config, effective provider/model, counts, ignored fields
            write_config(
                home,
                '[advisor]\nprovider = "ml"\nmode = "active"\n'
                'active_fields = ["timeout_hint_sec", "agent_ranking"]\n',
            )
            adv_status, _ = orch_json(home, ["advisor", "status"])
            self.assertEqual(adv_status["effective_provider"], "ml")
            self.assertEqual(adv_status["effective_model_version"], "0.9.0")
            self.assertEqual(adv_status["decisions_total"], 3)
            self.assertEqual(adv_status["fallback_count"], 0)
            self.assertEqual(adv_status["config"]["mode"], "active")
            self.assertIn("agent_ranking", adv_status["config"]["ignored_active_fields"])

    def test_external_provider_request_and_scope_are_redacted(self):
        secret = "sk-test-secret-1234567890"
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            capture = self._setup_stub(home, tmp_path, "ok", timeout_ms=3000)
            project = create_project(home, tmp_path, "padvred", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL REDACT_ADV\n")
            write_config(home, '[advisor]\nprovider = "ml"\nmode = "shadow"\n')
            resp, proc = submit(
                home, project["id"], secret, prompt,
                extra=["--scope", f"{secret}, src/app.py"],
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            captured_text = capture.read_text(encoding="utf-8")
            self.assertNotIn(secret, captured_text)
            self.assertIn("[REDACTED]", captured_text)
            captured = json.loads(captured_text)
            self.assertIn("[REDACTED]", captured["task"]["title"])
            self.assertEqual(len(captured["task"]["scope"]), 2)
            self.assertIn("[REDACTED]", captured["task"]["scope"][0])
            self.assertEqual(captured["task"]["scope"][1], "src/app.py")
            dec_text = json.dumps(orch_json(home, ["advisor", "list", "--task", tid])[0])
            self.assertNotIn(secret, dec_text)

    def test_build_request_context_redacts_raw_scope(self):
        from orch import db
        from orch.advisor import build_request_context
        secret = "sk-test-secret-1234567890"
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            init_home(home)
            project = create_project(home, tmp_path, "pctx", "git")
            task = {
                "id": "task_ctx", "task_type": "edit", "title": secret,
                "change_scope": json.dumps([secret, "src/a.py"]),
                "timeout_sec": 60, "priority": "normal", "permission": "workspace-write",
                "agent_id": "mock", "parent_task_id": None,
            }
            conn = db.connect(home)
            try:
                ctx = build_request_context(
                    conn, home, task, {"turn_no": 1}, project, "prompt text", "dec_ctx",
                )
            finally:
                conn.close()
            self.assertNotIn(secret, json.dumps(ctx))
            self.assertEqual(ctx["task"]["scope"], ["[REDACTED]", "src/a.py"])
            self.assertEqual(ctx["task"]["title"], "[REDACTED]")

    def test_external_provider_cmd_wrapper_runs(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            capture = self._setup_stub(home, tmp_path, "ok")
            stub = home / "advisors" / "stub.py"
            cmd = home / "advisors" / "stub.cmd"
            cmd.write_text(
                f'@echo off\r\n"{PYTHON}" "{stub}" ok "{capture}"\r\n', encoding="utf-8",
            )
            (home / "advisors" / "ml.toml").write_text(
                'id = "ml"\nkind = "subprocess"\n'
                f"command = [{toml_str(cmd)}]\n"
                "timeout_ms = 3000\nmax_response_bytes = 4096\n",
                encoding="utf-8",
            )
            project = create_project(home, tmp_path, "pcmdadv", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL CMD_ADV\n")
            write_config(home, '[advisor]\nprovider = "ml"\nmode = "shadow"\n')
            resp, _ = submit(home, project["id"], "cmd advisor", prompt)
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            dec = orch_json(home, ["advisor", "list", "--task", tid])[0]["decisions"][0]
            self.assertEqual(dec["provider_id"], "ml")
            self.assertEqual(dec["effective_provider_id"], "ml")
            self.assertEqual(dec["advice_status"], "ok")
            self.assertTrue(capture.is_file())

    def test_fallbacks_to_rule_keep_task_running(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            self._setup_stub(home, tmp_path, "ok", timeout_ms=3000)
            project = create_project(home, tmp_path, "pfb", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL FB_OK\n")
            write_config(
                home,
                '[advisor]\nprovider = "ml"\nmode = "shadow"\n'
                'active_fields = ["timeout_hint_sec"]\n',
            )
            cases = [
                ("invalid", "invalid_response"),
                ("bad_schema", "invalid_response"),
                ("bad_hint", "invalid_response"),
                ("sleep", "timeout"),
                ("exit1", "nonzero_exit"),
            ]
            for mode, expected_reason in cases:
                timeout_ms = 400 if mode == "sleep" else 3000
                self._setup_stub(home, tmp_path, mode, timeout_ms=timeout_ms)
                resp, _ = submit(home, project["id"], f"fallback {mode}", prompt)
                tid = resp["task_id"]
                self.assertEqual(wait_task(home, tid, timeout=25)["status"], "done", mode)
                dec = orch_json(home, ["advisor", "list", "--task", tid])[0]["decisions"][0]
                self.assertEqual(dec["advice_status"], "fallback", mode)
                self.assertTrue(dec["fallback_used"], mode)
                self.assertEqual(dec["effective_provider_id"], "rule", mode)
                self.assertEqual(dec["provider_id"], "ml", mode)
                self.assertEqual(dec["fallback_reason"], expected_reason, mode)
                self.assertEqual(dec["advice"]["schema_version"], 1)
                self.assertEqual(dec["advice"]["timeout_hint_sec"], 1800)
                self.assertEqual(dec["applied_fields"], [])
            # missing provider config falls back as well
            write_config(
                home,
                '[advisor]\nprovider = "mlx"\nmode = "shadow"\n'
                'active_fields = ["timeout_hint_sec"]\n',
            )
            resp_missing, _ = submit(home, project["id"], "fallback missing", prompt)
            tid = resp_missing["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            dec = orch_json(home, ["advisor", "list", "--task", tid])[0]["decisions"][0]
            self.assertEqual(dec["advice_status"], "fallback")
            self.assertEqual(dec["provider_id"], "mlx")
            self.assertEqual(dec["effective_provider_id"], "rule")
            self.assertEqual(dec["fallback_reason"], "provider_unavailable")
            self.assertTrue(dec["fallback_used"])

    def test_advisor_check_paths(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            self._setup_stub(home, tmp_path, "ok")
            rule, proc = orch_json(home, ["advisor", "check", "--provider", "rule"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(rule["ok"])
            self.assertEqual(rule["provider"], "rule")
            good, proc = orch_json(home, ["advisor", "check", "--provider", "ml"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(good["ok"], good)
            self.assertEqual(good["model_version"], "0.9.0")
            names = {c["name"] for c in good["checks"]}
            self.assertTrue({"config", "command", "model_card", "response"} <= names)
            # bad response schema
            self._setup_stub(home, tmp_path, "invalid")
            bad, proc = orch_json(home, ["advisor", "check", "--provider", "ml"], expect_ok=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(bad["ok"])
            self.assertTrue(bad["error"])
            # missing provider config
            missing, proc = orch_json(home, ["advisor", "check", "--provider", "nope"], expect_ok=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(missing["ok"])
            self.assertFalse(missing["checks"][0]["ok"])
            # missing script
            self._setup_stub(home, tmp_path, "ok")
            ml_toml = home / "advisors" / "ml.toml"
            ml_toml.write_text(
                'id = "ml"\nkind = "subprocess"\n'
                f"command = [{toml_str(PYTHON)}, {toml_str(tmp_path / 'missing.py')}]\n",
                encoding="utf-8",
            )
            bad_cmd, proc = orch_json(home, ["advisor", "check", "--provider", "ml"], expect_ok=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(bad_cmd["ok"])
            # missing model card
            self._setup_stub(home, tmp_path, "ok", model_card=False)
            lines = (home / "advisors" / "ml.toml").read_text(encoding="utf-8").rstrip() + "\n"
            lines += f"model_dir = {toml_str(home / 'models' / 'empty_ml')}\n"
            ml_toml.write_text(lines, encoding="utf-8")
            bad_card, proc = orch_json(home, ["advisor", "check", "--provider", "ml"], expect_ok=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(bad_card["ok"])

    def test_export_jsonl_since_and_no_prompt_leak(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            init_home(home)
            project = create_project(home, tmp_path, "pexp", "git")
            marker = "EXPORT_PROMPT_MARKER_777"
            prompt = write_file(tmp_path / "p.txt", f"{marker}\nMOCK_FINAL EXPORT_OK\n")
            resp, _ = submit(home, project["id"], "export title", prompt)
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            out_file = tmp_path / "export.jsonl"
            exported, proc = orch_json(
                home, ["advisor", "export", "--out", str(out_file), "--since", "2025-01-01"],
            )
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(exported["ok"])
            self.assertEqual(exported["rows"], 1)
            self.assertEqual(Path(exported["out"]), out_file.resolve())
            raw = out_file.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            text = raw.decode("utf-8")
            self.assertNotIn(marker, text)
            lines = [line for line in text.splitlines() if line.strip()]
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            required = {
                "decision_id", "decision_type", "created_at", "task_id", "turn_id",
                "attempt", "provider_id", "effective_provider_id", "model_version",
                "mode", "input", "advice", "advice_status", "fallback_used",
                "fallback_reason", "applied_fields", "actual_agent_id", "task_type",
                "project_id", "outcome",
            }
            self.assertEqual(set(record.keys()), required)
            self.assertEqual(record["task_id"], tid)
            self.assertEqual(record["actual_agent_id"], "mock")
            self.assertEqual(record["task_type"], "edit")
            self.assertEqual(record["project_id"], project["id"])
            self.assertEqual(record["attempt"], 1)
            outcome = record["outcome"]
            self.assertEqual(
                set(outcome.keys()),
                {"status", "exit_code", "duration_ms", "retry_count", "verify_passed",
                 "conflict_flag", "human_intervention", "tokens_used", "error_code"},
            )
            self.assertEqual(outcome["status"], "done")
            self.assertEqual(outcome["exit_code"], 0)
            self.assertFalse(outcome["conflict_flag"])
            # --since filtering
            execute_sql(
                home, "UPDATE advisor_decisions SET created_at = ? WHERE task_id = ?",
                ("2020-01-01T00:00:00Z", tid),
            )
            filtered, _ = orch_json(
                home, ["advisor", "export", "--out", str(out_file), "--since", "2025-01-01"],
            )
            self.assertEqual(filtered["rows"], 0)
            self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "")
            old, _ = orch_json(
                home, ["advisor", "export", "--out", str(out_file), "--since", "2019-01-01"],
            )
            self.assertEqual(old["rows"], 1)
            bad, proc = orch_json(
                home, ["advisor", "export", "--out", str(out_file), "--since", "not-a-date"],
                expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(bad["error"]["code"], "invalid_argument")
            rows = query_rows(home, "SELECT COUNT(*) AS c FROM advisor_decisions")
            self.assertEqual(rows[0]["c"], 1)


if __name__ == "__main__":
    unittest.main()
