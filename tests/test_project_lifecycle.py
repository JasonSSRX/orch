import unittest
from pathlib import Path

from helpers import (
    create_project, orch_json, query_rows, run_orch, temp_dir,
)
from orch.util import run_git


class ProjectUpdateTest(unittest.TestCase):
    def test_update_whitespace_values_trim_and_clear(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pws", "git")
            trimmed, proc = orch_json(home, [
                "project", "update", project["id"],
                "--setup-cmd", "  echo setup  ",
                "--verify-cmd", "  echo verify  ",
                "--default-agent", "  mock  ",
            ])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(trimmed["project"]["setup_cmd"], "echo setup")
            self.assertEqual(trimmed["project"]["verify_cmd"], "echo verify")
            self.assertEqual(trimmed["project"]["default_agent"], "mock")
            self.assertEqual(trimmed["default_agent"], "mock")

            cleared, proc = orch_json(home, [
                "project", "update", project["id"],
                "--setup-cmd", "   ",
                "--verify-cmd", "   ",
                "--default-agent", "   ",
            ])
            self.assertEqual(proc.returncode, 0)
            self.assertIsNone(cleared["project"]["setup_cmd"])
            self.assertIsNone(cleared["project"]["verify_cmd"])
            self.assertIsNone(cleared["project"]["default_agent"])
            self.assertIsNone(cleared["default_agent"])

    def test_update_fields_redaction_and_validations(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pupd", "git")
            other = create_project(home, tmp_path, "pother", "folder")
            run_git(["branch", "dev"], cwd=Path(project["path"]))
            secret_cmd = "echo sk-updatefake1234567890"
            updated, proc = orch_json(home, [
                "project", "update", project["id"],
                "--name", "renamed",
                "--base-ref", "dev",
                "--setup-cmd", secret_cmd,
                "--verify-cmd", "echo verify",
                "--default-agent", "mock",
            ])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(updated["ok"])
            for key in ("id", "name", "path", "kind", "base_ref", "default_agent", "project"):
                self.assertIn(key, updated)
            self.assertEqual(updated["id"], project["id"])
            self.assertEqual(updated["name"], "renamed")
            self.assertEqual(updated["kind"], "git")
            self.assertEqual(updated["path"], project["path"])
            self.assertEqual(updated["base_ref"], "dev")
            self.assertEqual(updated["default_agent"], "mock")
            self.assertEqual(updated["project"]["name"], "renamed")
            self.assertEqual(updated["project"]["base_ref"], "dev")
            self.assertIn("[REDACTED]", updated["project"]["setup_cmd"])
            self.assertNotIn("sk-updatefake1234567890", updated["project"]["setup_cmd"])
            self.assertEqual(updated["project"]["verify_cmd"], "echo verify")

            # Updating to the same name (self exclusion) is allowed.
            same, _ = orch_json(home, ["project", "update", project["id"], "--name", "renamed"])
            self.assertEqual(same["name"], "renamed")
            text = run_orch(home, ["project", "update", project["id"], "--verify-cmd", "echo txt"])
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn(f"id={project['id']}", text.stdout)
            self.assertIn("kind=git", text.stdout)

            data, _ = orch_json(
                home, ["project", "update", project["id"], "--name", other["name"]],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "already_exists")
            data, _ = orch_json(
                home, ["project", "update", project["id"], "--name", "a/b"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["project", "update", project["id"], "--base-ref", "no-such-ref"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["project", "update", project["id"], "--base-ref", ""],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["project", "update", other["id"], "--base-ref", "main"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["project", "update", project["id"], "--default-agent", "ghost"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")

            cleared, _ = orch_json(home, [
                "project", "update", project["id"],
                "--setup-cmd", "", "--verify-cmd", "", "--default-agent", "",
            ])
            self.assertIsNone(cleared["project"]["setup_cmd"])
            self.assertIsNone(cleared["project"]["verify_cmd"])
            self.assertIsNone(cleared["default_agent"])
            self.assertEqual(cleared["path"], project["path"])
            self.assertEqual(cleared["kind"], "git")

            data, _ = orch_json(
                home, ["project", "update", project["id"]], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["project", "update", "proj_missing", "--name", "x"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")


class ProjectRemoveTest(unittest.TestCase):
    def test_remove_empty_project_and_text_output(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "prem", "folder")
            removed, _ = orch_json(home, ["project", "remove", project["id"]])
            self.assertTrue(removed["ok"])
            self.assertTrue(removed["removed"])
            self.assertEqual(removed["id"], project["id"])
            self.assertEqual(removed["name"], "prem")
            listed, _ = orch_json(home, ["project", "list"])
            self.assertNotIn(project["id"], {item["id"] for item in listed["projects"]})
            data, _ = orch_json(
                home, ["project", "update", project["id"], "--name", "gone"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")

            empty2 = create_project(home, tmp_path, "prem2", "folder")
            text = run_orch(home, ["project", "remove", empty2["id"]])
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn(
                f"removed project={empty2['id']} name=prem2", text.stdout,
            )

    def test_remove_rejected_when_tasks_reference_project(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "pinuse", "git")
            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "keep"],
            )
            gid = group["group_id"]
            data, proc = orch_json(
                home, ["project", "remove", project["id"]], expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "project_in_use")
            rows = query_rows(home, "SELECT id, project_id FROM tasks WHERE id = ?", (gid,))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["project_id"], project["id"])
            listed, _ = orch_json(home, ["project", "list"])
            self.assertIn(project["id"], {item["id"] for item in listed["projects"]})


if __name__ == "__main__":
    unittest.main()
