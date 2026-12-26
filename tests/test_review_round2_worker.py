import json
import sys
import unittest
from pathlib import Path

from helpers import create_project, query_rows, submit, temp_dir, wait_task, write_config, write_file
from orch.agent_ops import agent_smoke
from orch.config import load_config


class WorkerSessionPersistenceRound2Test(unittest.TestCase):
    def _agent(self, home, script, agent_id="badcli", output_mode="jsonl"):
        config = (
            f'id = "{agent_id}"\n'
            'kind = "generic"\n'
            f'command = [{json.dumps(sys.executable)}, {json.dumps(str(script))}]\n'
            'enabled = true\n'
            'capabilities = ["exec_json", "workspace_write", "read_only"]\n'
            'args_new = []\n'
            'probe_args = []\n'
            f'output_mode = "{output_mode}"\n'
            '[permission_map]\n'
            'read-only = "read-only"\n'
            'workspace-write = "workspace-write"\n'
        )
        write_file(Path(home) / "agents" / "badcli.toml", config)

    def test_fake_cli_invalid_session_is_scrubbed_from_all_artifacts(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "sessionbad", "git")
            script = write_file(
                root / "session_cli.py",
                "import json, sys\n"
                "print(json.dumps({'event':'session','session_id':'a\\\"b',"
                "'nested':{'thread_id':'a\\\\b','conversation_id':'中文'}}), flush=True)\n"
                "print(json.dumps({'type':'assistant','message':{'content':"
                "[{'type':'text','text':'SAFE_FINAL'}]}}), flush=True)\n"
                "print('stderr a\\\"b 中文 a\\\\b', file=sys.stderr, flush=True)\n",
            )
            self._agent(home, script)
            prompt = write_file(root / "prompt.txt", "run\n")
            response, _ = submit(home, project["id"], "invalid session", prompt, agent="badcli")
            task_id = response["task_id"]
            status = wait_task(home, task_id)
            self.assertEqual(status["status"], "done", status)
            row = query_rows(home, "SELECT agent_session_id FROM tasks WHERE id = ?", (task_id,))[0]
            self.assertIsNone(row["agent_session_id"])
            turn_dir = home / "runs" / task_id / "turn_1"
            artifacts = [
                turn_dir / "result.md", turn_dir / "events.jsonl",
                turn_dir / "normalized.jsonl", turn_dir / "stderr.log",
                turn_dir / "worker.log", turn_dir / "meta.json",
            ]
            for path in artifacts:
                self.assertTrue(path.is_file(), path)
                text = path.read_text(encoding="utf-8")
                self.assertNotIn('a"b', text, path)
                self.assertNotIn("中文", text, path)
                self.assertNotIn("a\\b", text, path)
            self.assertIn("SAFE_FINAL", (turn_dir / "result.md").read_text(encoding="utf-8"))
            self.assertIn("invalid_session_id_ignored", (turn_dir / "worker.log").read_text(encoding="utf-8"))
            meta = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertIsNone(meta["session_id"])
            self.assertIn(meta["kill_protection"], {"job", "degraded", "token"})
            self.assertFalse(meta["output_truncated"])

    def test_non_string_session_field_is_removed_from_disk(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "session-number", "git")
            script = write_file(
                root / "session_cli.py",
                "import json\n"
                "print(json.dumps({'event':'session','session_id':123}), flush=True)\n"
                "print(json.dumps({'type':'assistant','message':{'content':"
                "[{'type':'text','text':'NUMBER_FINAL'}]}}), flush=True)\n",
            )
            self._agent(home, script)
            prompt = write_file(root / "prompt.txt", "run\n")
            response, _ = submit(home, project["id"], "number session", prompt, agent="badcli")
            task_id = response["task_id"]
            self.assertEqual(wait_task(home, task_id)["status"], "done")
            turn_dir = home / "runs" / task_id / "turn_1"
            row = query_rows(home, "SELECT agent_session_id FROM tasks WHERE id = ?", (task_id,))[0]
            self.assertIsNone(row["agent_session_id"])
            for name in ("events.jsonl", "normalized.jsonl", "result.md"):
                self.assertNotIn("session_id", (turn_dir / name).read_text(encoding="utf-8"))
            self.assertIn("invalid_session_id_ignored", (turn_dir / "worker.log").read_text(encoding="utf-8"))

    def test_worker_stderr_limit_keeps_result_and_marks_meta(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "output-limit", "git")
            script = write_file(
                root / "output_cli.py",
                "import sys\n"
                "for _ in range(20): print('stderr-line-0123456789', file=sys.stderr, flush=True)\n"
                "print('MOCK_FINAL OK', flush=True)\n",
            )
            self._agent(home, script, output_mode="text")
            write_config(home, "[output]\ncapture_bytes = 64\nlog_bytes = 64\ntool_bytes = 64\n")
            prompt = write_file(root / "prompt.txt", "run\n")
            response, _ = submit(home, project["id"], "output limit", prompt, agent="badcli")
            task_id = response["task_id"]
            self.assertEqual(wait_task(home, task_id)["status"], "done")
            turn_dir = home / "runs" / task_id / "turn_1"
            meta = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["output_truncated"])
            self.assertLessEqual((turn_dir / "stderr.log").stat().st_size, 64)
            self.assertIn("MOCK_FINAL OK", (turn_dir / "result.md").read_text(encoding="utf-8"))

    def test_agent_smoke_caps_large_output(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            script = write_file(
                root / "smoke_cli.py",
                "import sys\n"
                "if '--version' in sys.argv: print('smoke 1'); raise SystemExit\n"
                "print('out-' + 'x'*2000, flush=True)\n"
                "print('err-' + 'y'*2000, file=sys.stderr, flush=True)\n",
            )
            self._agent(home, script, agent_id="bigcli", output_mode="text")
            write_config(home, "[output]\ntool_bytes = 64\n")
            result = agent_smoke(load_config(home), home, "bigcli", timeout_sec=10)
            meta = json.loads((Path(result["artifacts_dir"]) / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["output_truncated"])
            self.assertLessEqual((Path(result["artifacts_dir"]) / "events.jsonl").stat().st_size, 128)
            self.assertLessEqual((Path(result["artifacts_dir"]) / "stderr.log").stat().st_size, 128)

    def test_fake_cli_legal_session_is_persisted_once(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "sessiongood", "git")
            script = write_file(
                root / "session_cli.py",
                "import json\n"
                "print(json.dumps({'event':'session','session_id':'good-session'}), flush=True)\n"
                "print(json.dumps({'event':'session','session_id':'good-session'}), flush=True)\n"
                "print(json.dumps({'type':'assistant','message':{'content':"
                "[{'type':'text','text':'GOOD_FINAL'}]}}), flush=True)\n",
            )
            self._agent(home, script)
            prompt = write_file(root / "prompt.txt", "run\n")
            response, _ = submit(home, project["id"], "valid session", prompt, agent="badcli")
            task_id = response["task_id"]
            self.assertEqual(wait_task(home, task_id)["status"], "done")
            row = query_rows(home, "SELECT agent_session_id FROM tasks WHERE id = ?", (task_id,))[0]
            self.assertEqual(row["agent_session_id"], "good-session")
            turn_dir = home / "runs" / task_id / "turn_1"
            events = [
                json.loads(line) for line in
                (turn_dir / "normalized.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            sessions = [event for event in events if event.get("event") == "session"]
            self.assertEqual(sessions, [{"event": "session", "session_id": "good-session"}])
            self.assertEqual((turn_dir / "result.md").read_text(encoding="utf-8").strip(), "GOOD_FINAL")


if __name__ == "__main__":
    unittest.main()
