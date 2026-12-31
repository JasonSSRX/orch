import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import ORCH_CMD, make_env
except ImportError:
    from helpers import ORCH_CMD, make_env

import subprocess

from orch import db
from orch.inbox_evidence import continuation


class InboxE2ETest(unittest.TestCase):
    def test_empty_inbox_arguments_are_invalid_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            db.init_db(home)
            env = make_env(home)
            options = [
                ["--project", ""], ["--project", "   "], ["--reports-dir", ""], ["--reports-dir", "   "],
                ["--allow-file", ""], ["--allow-file", "   "],
                ["--allow-file", str(Path(tmp) / "missing")], ["--allow-file", str(home)],
            ]
            for option in options:
                proc = subprocess.run(
                    [str(ORCH_CMD), "task", "inbox", *option, "--json"],
                    capture_output=True, text=True, encoding="utf-8", env=env,
                )
                self.assertEqual(proc.returncode, 1, (option, proc.stderr))
                self.assertEqual(json.loads(proc.stdout)["error"]["code"], "invalid_argument")

    def test_real_entry_nonempty_redacted_and_continuation_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            db.init_db(home)
            conn = sqlite3.connect(home / "state.db")
            conn.execute(
                "INSERT INTO projects(id,name,path,kind,created_at) VALUES(?,?,?,?,?)",
                ("p", "p", str(root), "folder", "2026-12-30T00:00:00+00:00"),
            )
            secret = "inbox-secret-with space"
            conn.execute(
                "INSERT INTO tasks(id,project_id,kind,title,task_type,permission,status,error_code,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("failed_task", "p", "task", "failed", "edit", "workspace-write", "failed",
                 secret, "2026-12-30T00:00:00+00:00", "2026-12-30T00:00:00+00:00"),
            )
            conn.commit()
            conn.close()
            reports = root / "reports-sk-abcdefgh"
            before = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
            env = make_env("home", {"ORCH_CMD": "polluted-command", "INBOX_TOKEN": secret})
            command = [str(ORCH_CMD), "task", "inbox", "--reports-dir", str(reports), "--json"]
            result = subprocess.run(command, cwd=root, capture_output=True, text=True, encoding="utf-8", env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(len(payload["items"]), 1)
            item = payload["items"][0]
            self.assertEqual(item["reason"], "[REDACTED]")
            self.assertIn("sk-abcdefgh", payload["reports_dir"])
            self.assertEqual(item["next_env"]["ORCH_HOME"], str(home.resolve()))
            self.assertEqual(item["next_env"]["ORCH_CMD"], str(ORCH_CMD.resolve()))
            text = subprocess.run(command[:-1], cwd=root, capture_output=True, text=True, encoding="utf-8", env=env)
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn("[REDACTED]", text.stdout)
            self.assertNotIn(secret, text.stdout)
            after = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
            self.assertEqual(before, after)
            self.assertFalse(reports.exists())

    def test_real_review_text_and_sensitive_reports_path_are_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            db.init_db(home)
            secret = "report token 'value with space'"
            reports = root / f"reports-sk-abc-{secret}"
            reports.mkdir()
            conn = sqlite3.connect(home / "state.db")
            conn.execute("INSERT INTO projects(id,name,path,kind,created_at) VALUES(?,?,?,?,?)",
                         ("p", "p", str(root), "folder", "2026-12-30T00:00:00+00:00"))
            conn.execute(
                "INSERT INTO tasks(id,project_id,kind,title,task_type,permission,status,branch,worktree_path,worktree_cleaned,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("review_task", "p", "task", "review", "review", "workspace-write", "done", "main", str(root), 0,
                 "2026-12-30T00:00:00+00:00", "2026-12-30T00:00:00+00:00"),
            )
            conn.commit()
            conn.close()
            stamp = "20261230_123456_123456_ab12cd34"
            report = reports / f"review_result_review_task_{stamp}.md"
            meta = reports / f"review_meta_review_task_{stamp}.json"
            report.write_text("REVIEW_VERDICT: NEEDS_CHANGES\n", encoding="utf-8")
            meta.write_text(json.dumps({"task_id": "review_task", "report_path": str(report),
                                        "verdict": "NEEDS_CHANGES", "target_commit": "a" * 40,
                                        "target_branch": "main", "reviewed_at": "2026-12-30T12:00:00+00:00"}), encoding="utf-8")
            before = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
            env = make_env(home, {"INBOX_SECRET": secret})
            command = [str(ORCH_CMD), "task", "inbox", "--reports-dir", str(reports), "--json"]
            json_proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env)
            self.assertEqual(json_proc.returncode, 0, json_proc.stderr)
            payload = json.loads(json_proc.stdout)
            self.assertEqual(payload["reports_dir"].count("[REDACTED]"), 1)
            self.assertNotIn(secret, payload["reports_dir"])
            self.assertEqual(payload["items"][0]["code"], "review_needs_changes")
            self.assertEqual(Path(payload["items"][0]["evidence"][0]).name, report.name)
            self.assertIn("sk-abc", payload["items"][0]["evidence"][0])
            self.assertNotIn(secret, json_proc.stdout)
            self.assertIn("[REDACTED]", json_proc.stdout)
            text_proc = subprocess.run(command[:-1], capture_output=True, text=True, encoding="utf-8", env=env)
            self.assertEqual(text_proc.returncode, 0, text_proc.stderr)
            self.assertIn("review_needs_changes", text_proc.stdout)
            self.assertIn("sk-abc", text_proc.stdout)
            self.assertIn("[REDACTED]", text_proc.stdout)
            self.assertNotIn(secret, text_proc.stdout)
            after = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
            self.assertEqual(before, after)

    def test_real_entry_success_json_text_and_read_only_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            reports = root / "reports-sk-abcdefgh"
            home.mkdir()
            db.init_db(home)
            before = {path.relative_to(home): path.read_bytes() for path in home.rglob("*") if path.is_file()}
            env = make_env(home)
            command = [str(ORCH_CMD), "task", "inbox", "--reports-dir", str(reports), "--json"]
            json_proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env)
            self.assertEqual(json_proc.returncode, 0, json_proc.stderr)
            payload = json.loads(json_proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["items"], [])
            self.assertIn("sk-abcdefgh", payload["reports_dir"])
            text_proc = subprocess.run(command[:-1], capture_output=True, text=True, encoding="utf-8", env=env)
            self.assertEqual(text_proc.returncode, 0, text_proc.stderr)
            self.assertEqual(text_proc.stdout.strip(), "inbox: 0 item(s)")
            after = {path.relative_to(home): path.read_bytes() for path in home.rglob("*") if path.is_file()}
            self.assertEqual(after, before)
            self.assertFalse(reports.exists())

    def test_invalid_allow_file_precedes_broken_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            db.init_db(home)
            (home / "config.toml").write_text("[broken", encoding="utf-8")
            proc = subprocess.run(
                [str(ORCH_CMD), "task", "inbox", "--allow-file", str(root / "missing"), "--json"],
                capture_output=True, text=True, encoding="utf-8", env=make_env(home),
            )
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stdout)["error"]["code"], "invalid_argument")

    def test_next_exec_runs_with_environment_pollution(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            db.init_db(home)
            base_env = os.environ.copy()
            base_env.update({"PYTHONSAFEPATH": "1", "PYTHONUTF8": "0", "PYTHONIOENCODING": "ascii"})
            for argv in (("orch", "--help"), ("orch_flow", "--help"), ("orch", "task", "list", "--json")):
                logical = ["orch-flow" if argv[0] == "orch_flow" else argv[0], *argv[1:]]
                _, executable, cwd, next_env, _ = continuation(logical, home.resolve())
                env = dict(base_env)
                env.update(next_env)
                proc = subprocess.run(executable, cwd=cwd, env=env, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
                proc.stdout.decode("utf-8", "strict")
    def test_real_entry_reports_missing_database_and_argparse_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            reports = Path(tmp) / "reports"
            env = make_env(home)
            missing = subprocess.run(
                [str(ORCH_CMD), "task", "inbox", "--reports-dir", str(reports), "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
            )
            self.assertEqual(missing.returncode, 1)
            self.assertEqual(json.loads(missing.stdout)["error"]["code"], "db_missing")
            usage = subprocess.run(
                [str(ORCH_CMD), "task", "inbox", "--bad-option"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
            )
            self.assertEqual(usage.returncode, 2)
            self.assertFalse(reports.exists())


if __name__ == "__main__":
    unittest.main()
