import json
import unittest
from pathlib import Path

from helpers import (
    PYTHON, create_project, query_rows, submit, temp_dir, wait_task, write_file,
)

BASE_FALLBACK_LINES = [
    json.dumps({"session_id": "base-sid", "type": "assistant", "text": "line one"}),
    json.dumps({"type": "assistant", "text": "line two"}),
]


def write_json_cli(tmp_path, name, lines):
    script = tmp_path / f"{name}.py"
    body = ["import sys", "sys.stdin.read()"] + [f"print({line!r})" for line in lines]
    script.write_text("\n".join(body) + "\n", encoding="utf-8", newline="\n")
    return script


def run_json_fallback_case(tmp_path, agent_id, lines, extra_toml=""):
    home = tmp_path / f"home_{agent_id}"
    (home / "agents").mkdir(parents=True, exist_ok=True)
    script = write_json_cli(tmp_path, agent_id, lines)
    text = (
        f'id = "{agent_id}"\n'
        'kind = "generic"\n'
        f"command = {json.dumps([str(PYTHON), str(script)])}\n"
        "enabled = true\n"
        'capabilities = ["exec_json", "read_only"]\n'
        'args_new = ["run"]\n'
        'output_mode = "json"\n'
        + extra_toml
        + "[permission_map]\n"
        'read-only = "--ro"\n'
    )
    write_file(home / "agents" / f"{agent_id}.toml", text)
    project = create_project(home, tmp_path, f"p_{agent_id}", "git")
    prompt = write_file(tmp_path / f"prompt_{agent_id}.md", "HELLO\n")
    resp, _ = submit(
        home, project["id"], "json fallback", prompt, agent=agent_id,
        extra=["--permission", "read-only"],
    )
    tid = resp["task_id"]
    return home, tid, wait_task(home, tid)


class JsonFallbackSessionTest(unittest.TestCase):
    def test_json_path_miss_does_not_fallback_to_base(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home, tid, status = run_json_fallback_case(
                tmp_path, "jsonpathmiss", BASE_FALLBACK_LINES,
                'session_id_json = "session.id"\n',
            )
            self.assertEqual(status["status"], "done", status)
            self.assertIsNone(status["agent_session_id"])
            normalized = (home / "runs" / tid / "turn_1" / "normalized.jsonl").read_text(
                encoding="utf-8",
            )
            self.assertNotIn("base-sid", normalized)

    def test_json_regex_miss_does_not_fallback_to_base(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home, tid, status = run_json_fallback_case(
                tmp_path, "jsonregexmiss", BASE_FALLBACK_LINES,
                'session_id_regex = "token=([A-Za-z0-9_-]+)"\n',
            )
            self.assertEqual(status["status"], "done", status)
            self.assertIsNone(status["agent_session_id"])
            normalized = (home / "runs" / tid / "turn_1" / "normalized.jsonl").read_text(
                encoding="utf-8",
            )
            self.assertNotIn("base-sid", normalized)

    def test_json_fallback_extractors_match_and_default(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            regex_lines = [
                json.dumps({"session_id": "base-sid", "note": "token=regex-sid-1",
                            "type": "assistant", "text": "DONE"}),
                json.dumps({"type": "assistant", "text": "DONE2"}),
            ]
            _, _, status = run_json_fallback_case(
                tmp_path, "jsonregexok", regex_lines,
                'session_id_regex = "token=([A-Za-z0-9_-]+)"\n',
            )
            self.assertEqual(status["status"], "done", status)
            self.assertEqual(status["agent_session_id"], "regex-sid-1")
            path_lines = [
                json.dumps({"session_id": "base-sid", "session": {"id": "path-sid-1"},
                            "type": "assistant", "text": "DONE"}),
                json.dumps({"type": "assistant", "text": "DONE2"}),
            ]
            _, _, path_status = run_json_fallback_case(
                tmp_path, "jsonpathok", path_lines, 'session_id_json = "session.id"\n',
            )
            self.assertEqual(path_status["status"], "done", path_status)
            self.assertEqual(path_status["agent_session_id"], "path-sid-1")
            _, _, default_status = run_json_fallback_case(
                tmp_path, "jsondefault", BASE_FALLBACK_LINES,
            )
            self.assertEqual(default_status["status"], "done", default_status)
            self.assertEqual(default_status["agent_session_id"], "base-sid")


class BlankBuiltinCommandTest(unittest.TestCase):
    def test_builtin_blank_command_rejected_at_submit(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            (home / "agents").mkdir(parents=True)
            for agent_id, command in (
                ("codexblank", json.dumps(["   ", "--flag"])),
                ("codexempty", json.dumps([""])),
            ):
                write_file(
                    home / "agents" / f"{agent_id}.toml",
                    f'id = "{agent_id}"\nkind = "codex"\ncommand = {command}\n'
                    "enabled = true\n"
                    'capabilities = ["exec_json", "read_only"]\n',
                )
            project = create_project(home, tmp_path, "pblankcmd", "git")
            prompt = write_file(tmp_path / "p.md", "MOCK_FINAL OK\n")
            for agent_id in ("codexblank", "codexempty"):
                with self.subTest(agent_id=agent_id):
                    data, proc = submit(
                        home, project["id"], "blank command", prompt, agent=agent_id,
                        extra=["--permission", "read-only"], expect_ok=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(data["error"]["code"], "command_not_found")
                    self.assertIn(agent_id, data["error"]["message"])
            self.assertEqual(query_rows(home, "SELECT COUNT(*) AS c FROM tasks")[0]["c"], 0)
            ok_resp, _ = submit(
                home, project["id"], "mock ok", prompt, agent="mock",
                extra=["--permission", "read-only"],
            )
            self.assertEqual(wait_task(home, ok_resp["task_id"])["status"], "done")


if __name__ == "__main__":
    unittest.main()
