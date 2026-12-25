import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import create_project, orch_json, run_orch, temp_dir, wait_task, write_file

FAKE_SECRET = "sk-test-secret-1234567890"


class SecurityTest(unittest.TestCase):
    def test_redact_patterns_and_minimal_env(self):
        from orch.security import clear_secret_cache, minimal_env, redact
        old = os.environ.get("DEEPSEEK_API_KEY")
        os.environ["DEEPSEEK_API_KEY"] = FAKE_SECRET
        clear_secret_cache()
        try:
            text = f"key={FAKE_SECRET} also Bearer abcdefgh12345 and api_key: 1234567890"
            cleaned = redact(text)
            self.assertNotIn(FAKE_SECRET, cleaned)
            self.assertNotIn("abcdefgh12345", cleaned)
            self.assertNotIn("1234567890", cleaned)
            self.assertIn("[REDACTED]", cleaned)
            env = minimal_env()
            self.assertNotIn("DEEPSEEK_API_KEY", env)
            self.assertNotIn(FAKE_SECRET, json.dumps(env))
        finally:
            if old is None:
                os.environ.pop("DEEPSEEK_API_KEY", None)
            else:
                os.environ["DEEPSEEK_API_KEY"] = old
            clear_secret_cache()

    def test_fake_secret_never_persisted_anywhere(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            secret_env = {"DEEPSEEK_API_KEY": FAKE_SECRET}
            proc = run_orch(
                home,
                ["project", "create", "--parent", str(tmp_path), "--name", "psec",
                 "--kind", "git", "--json"],
                extra_env=secret_env, drop_secret=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            project = json.loads(proc.stdout)["project"]
            mock_cfg = home / "agents" / "mock.toml"
            mock_text = mock_cfg.read_text(encoding="utf-8")
            self.assertIn("env_allowlist = []", mock_text)
            mock_cfg.write_text(
                mock_text.replace(
                    "env_allowlist = []",
                    'env_allowlist = ["DEEPSEEK_API_KEY"]',
                ),
                encoding="utf-8",
            )
            prompt = write_file(
                tmp_path / "p.txt",
                "MOCK_WRITE a.txt hi\nMOCK_ECHO_SECRET\nMOCK_FINAL done\n",
            )
            proc = run_orch(
                home,
                ["task", "submit", "--project", project["id"], "--title", "redaction test",
                 "--agent", "mock", "--prompt-file", str(prompt), "--json"],
                extra_env=secret_env, drop_secret=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            submit_out = proc.stdout
            self.assertNotIn(FAKE_SECRET, submit_out)
            tid = json.loads(submit_out)["task_id"]
            status = wait_task(home, tid, timeout=30)
            self.assertEqual(status["status"], "done", status)

            result_proc = run_orch(
                home, ["task", "result", tid, "--full", "--json"],
                extra_env=secret_env, drop_secret=False,
            )
            self.assertEqual(result_proc.returncode, 0, result_proc.stderr)
            self.assertNotIn(FAKE_SECRET, result_proc.stdout)
            result = json.loads(result_proc.stdout)
            self.assertIn("[REDACTED]", result["final_message"])
            self.assertNotIn(FAKE_SECRET, result["final_message"])

            status_proc = run_orch(
                home, ["task", "status", tid, "--json"],
                extra_env=secret_env, drop_secret=False,
            )
            self.assertNotIn(FAKE_SECRET, status_proc.stdout)
            list_proc = run_orch(
                home, ["advisor", "list", "--task", tid, "--json"],
                extra_env=secret_env, drop_secret=False,
            )
            self.assertNotIn(FAKE_SECRET, list_proc.stdout)

            out_file = tmp_path / "export.jsonl"
            export_proc = run_orch(
                home, ["advisor", "export", "--out", str(out_file), "--json"],
                extra_env=secret_env, drop_secret=False,
            )
            self.assertEqual(export_proc.returncode, 0, export_proc.stderr)
            self.assertNotIn(FAKE_SECRET, export_proc.stdout)
            self.assertTrue(out_file.is_file())
            self.assertNotIn(FAKE_SECRET, out_file.read_text(encoding="utf-8"))

            turn_dir = home / "runs" / tid / "turn_1"
            for name in ("events.jsonl", "stderr.log", "result.md", "meta.json",
                         "normalized.jsonl", "diff.patch"):
                path = turn_dir / name
                self.assertTrue(path.is_file(), name)
                self.assertNotIn(FAKE_SECRET, path.read_text(encoding="utf-8"), name)
            adv_dir = turn_dir / "advisor"
            for path in adv_dir.glob("*"):
                self.assertNotIn(FAKE_SECRET, path.read_text(encoding="utf-8"), path.name)
            self.assertIn("[REDACTED]", (turn_dir / "events.jsonl").read_text(encoding="utf-8"))

            secret_bytes = FAKE_SECRET.encode("utf-8")
            for path in home.rglob("*"):
                if path.is_file():
                    self.assertNotIn(secret_bytes, path.read_bytes(), str(path))

            conn = sqlite3.connect(str(home / "state.db"), timeout=10)
            try:
                tables = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()]
                for table in tables:
                    rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                    for row in rows:
                        for value in row:
                            if isinstance(value, (str, bytes)):
                                self.assertNotIn(FAKE_SECRET, str(value), table)
            finally:
                conn.close()

    def test_text_mode_error_output_is_redacted(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            missing = tmp_path / FAKE_SECRET
            proc = run_orch(
                home, ["project", "add", "--path", str(missing), "--kind", "folder"],
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn(FAKE_SECRET, proc.stderr)
            self.assertNotIn(FAKE_SECRET, proc.stdout)
            self.assertIn("[REDACTED]", proc.stderr)
            self.assertIn("ERROR [invalid_argument]", proc.stderr)

    def test_advisor_subprocess_env_has_no_api_key(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            orch_json(home, ["agent", "list"])
            stub = home / "advisors" / "envstub.py"
            out_path = tmp_path / "seen_env.json"
            stub.write_text(
                "import json, os, sys\n"
                "sys.stdin.read()\n"
                f"open(r'{out_path}', 'w', encoding='utf-8').write("
                "json.dumps({'has_key': 'DEEPSEEK_API_KEY' in os.environ, "
                "'keys': sorted(os.environ.keys())}))\n"
                "print(json.dumps({'schema_version': 1, 'agent_ranking': ['mock'], "
                "'timeout_hint_sec': 1200, 'risk_flags': [], 'labels': []}))\n",
                encoding="utf-8",
            )
            (home / "advisors" / "envml.toml").write_text(
                'id = "envml"\nkind = "subprocess"\n'
                f"command = [{json.dumps(sys.executable)}, "
                f"{json.dumps(str(stub))}]\n",
                encoding="utf-8",
            )
            (home / "config.toml").write_text(
                '[advisor]\nprovider = "envml"\nmode = "shadow"\n', encoding="utf-8",
            )
            project = create_project(home, tmp_path, "penv", "git")
            prompt = write_file(tmp_path / "p.txt", "MOCK_FINAL ENV_OK\n")
            proc = run_orch(
                home,
                ["task", "submit", "--project", project["id"], "--title", "env test",
                 "--agent", "mock", "--prompt-file", str(prompt), "--json"],
                extra_env={"DEEPSEEK_API_KEY": FAKE_SECRET}, drop_secret=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            tid = json.loads(proc.stdout)["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            seen = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertFalse(seen["has_key"])
            self.assertNotIn("DEEPSEEK_API_KEY", seen["keys"])

    def test_agent_env_allowlist_is_case_insensitive_and_avoids_registry(self):
        import orch.security as security
        from orch.security import agent_env, secret_values

        unrelated = "unrelated-secret-value-12345"
        old_key = os.environ.get("DEEPSEEK_API_KEY")
        old_other = os.environ.get("ORCH_TEST_SECRET")
        os.environ["DEEPSEEK_API_KEY"] = FAKE_SECRET
        os.environ["ORCH_TEST_SECRET"] = unrelated
        security.clear_secret_cache()
        try:
            with mock.patch.dict(sys.modules, {"winreg": None}):
                default_env = agent_env()
                empty_env = agent_env({"env_allowlist": []})
                allowed_env = agent_env({"env_allowlist": ["DEEPSEEK_API_KEY"]})
                lower_env = agent_env({"env_allowlist": ["deepseek_api_key"]})
            self.assertNotIn("DEEPSEEK_API_KEY", default_env)
            self.assertNotIn("DEEPSEEK_API_KEY", empty_env)
            self.assertNotIn("ORCH_TEST_SECRET", default_env)
            self.assertNotIn("ORCH_TEST_SECRET", allowed_env)
            self.assertEqual(allowed_env["DEEPSEEK_API_KEY"], FAKE_SECRET)
            self.assertIn(FAKE_SECRET, lower_env.values())
            self.assertEqual(default_env.get("PYTHONUTF8"), "1")
            self.assertEqual(default_env.get("PYTHONIOENCODING"), "utf-8")
            self.assertFalse(hasattr(security, "get_user_env"))
            self.assertFalse(hasattr(security, "_user_env"))
            values = secret_values()
            self.assertIn(FAKE_SECRET, values)
            self.assertIn(unrelated, values)
        finally:
            if old_key is None:
                os.environ.pop("DEEPSEEK_API_KEY", None)
            else:
                os.environ["DEEPSEEK_API_KEY"] = old_key
            if old_other is None:
                os.environ.pop("ORCH_TEST_SECRET", None)
            else:
                os.environ["ORCH_TEST_SECRET"] = old_other
            security.clear_secret_cache()

    def test_redact_caches_secret_values_and_clears_after_env_change(self):
        import orch.security as security

        first = "cache-secret-value-111111"
        second = "cache-secret-value-222222"
        old = os.environ.get("ORCH_TEST_CACHE_SECRET")
        security.clear_secret_cache()
        try:
            os.environ["ORCH_TEST_CACHE_SECRET"] = first
            with mock.patch.object(
                security, "_compute_secret_values",
                wraps=security._compute_secret_values,
            ) as compute:
                for _ in range(3):
                    cleaned = security.redact(
                        f"value={first} sk-pattern1234567890 "
                        f"Bearer bearer12345678 api_key: apikey12345678"
                    )
                    self.assertNotIn(first, cleaned)
                    self.assertNotIn("sk-pattern1234567890", cleaned)
                    self.assertNotIn("bearer12345678", cleaned)
                    self.assertNotIn("apikey12345678", cleaned)
                    self.assertIn("[REDACTED]", cleaned)
                self.assertEqual(compute.call_count, 1)
                self.assertIn(first, security.secret_values())
                self.assertEqual(compute.call_count, 1)

            os.environ["ORCH_TEST_CACHE_SECRET"] = second
            security.clear_secret_cache()
            with mock.patch.object(
                security, "_compute_secret_values",
                wraps=security._compute_secret_values,
            ) as compute:
                cleaned = security.redact(f"{second} and {first}")
                self.assertNotIn(second, cleaned)
                self.assertIn(first, cleaned)
                self.assertEqual(compute.call_count, 1)
        finally:
            if old is None:
                os.environ.pop("ORCH_TEST_CACHE_SECRET", None)
            else:
                os.environ["ORCH_TEST_CACHE_SECRET"] = old
            security.clear_secret_cache()


if __name__ == "__main__":
    unittest.main()
