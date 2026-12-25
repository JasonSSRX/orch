import json
import unittest
from pathlib import Path

from helpers import (
    create_project, init_home, orch_json, query_rows, submit, temp_dir, wait_task,
    write_file,
)


class AdvisorExportTurnTest(unittest.TestCase):
    def test_export_uses_turn_outcome_and_continue_type(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            init_home(home)
            project = create_project(home, tmp_path, "pexpcont", "git")
            marker = "EXPORT_CONTINUE_PROMPT_MARKER"
            p1 = write_file(tmp_path / "p1.txt", f"{marker}\nMOCK_FINAL FIRST\n")
            resp, _ = submit(home, project["id"], "export continue", p1)
            tid = resp["task_id"]
            self.assertEqual(wait_task(home, tid)["status"], "done")
            p2 = write_file(
                tmp_path / "p2.txt",
                "MOCK_SLEEP 0.25\nMOCK_EXIT 7\nMOCK_FINAL SECOND\n",
            )
            cont, _ = orch_json(
                home, ["task", "continue", tid, "--prompt-file", str(p2)],
            )
            self.assertEqual(cont["turn_no"], 2)
            status = wait_task(home, tid)
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["exit_code"], 7)
            out_file = tmp_path / "export.jsonl"
            exported, _ = orch_json(
                home, ["advisor", "export", "--out", str(out_file)],
            )
            self.assertEqual(exported["rows"], 2)
            text = out_file.read_text(encoding="utf-8")
            self.assertNotIn(marker, text)
            records = [
                json.loads(line) for line in text.splitlines() if line.strip()
            ]
            by_type = {record["decision_type"]: record for record in records}
            self.assertEqual(set(by_type), {"task_submit", "task_continue"})
            submit_outcome = by_type["task_submit"]["outcome"]
            continue_outcome = by_type["task_continue"]["outcome"]
            self.assertEqual(submit_outcome["status"], "done")
            self.assertEqual(submit_outcome["exit_code"], 0)
            self.assertEqual(submit_outcome["retry_count"], 0)
            self.assertEqual(continue_outcome["status"], "failed")
            self.assertEqual(continue_outcome["exit_code"], 7)
            self.assertEqual(continue_outcome["error_code"], "agent_exit_7")
            self.assertEqual(continue_outcome["retry_count"], 1)
            self.assertTrue(continue_outcome["human_intervention"])
            turns = query_rows(
                home,
                "SELECT turn_no, status, exit_code, duration_ms FROM task_turns"
                " WHERE task_id = ? ORDER BY turn_no",
                (tid,),
            )
            self.assertEqual(submit_outcome["duration_ms"], turns[0]["duration_ms"])
            self.assertEqual(continue_outcome["duration_ms"], turns[1]["duration_ms"])


if __name__ == "__main__":
    unittest.main()
