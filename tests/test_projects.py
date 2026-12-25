import unittest
from pathlib import Path

from helpers import orch_json, run_orch, temp_dir, write_config, write_file
from orch.util import run_git


class ProjectTest(unittest.TestCase):
    def test_create_git_and_folder(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            git_proj = orch_json(
                home,
                ["project", "create", "--parent", str(tmp_path), "--name", "gproj",
                 "--kind", "git", "--verify-cmd", "echo ok", "--default-agent", "mock"],
            )[0]["project"]
            gdir = Path(git_proj["path"])
            self.assertEqual(git_proj["kind"], "git")
            self.assertEqual(git_proj["base_ref"], "main")
            self.assertEqual(git_proj["default_agent"], "mock")
            self.assertTrue((gdir / ".git").exists())
            branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=gdir)
            self.assertEqual(branch.stdout.strip(), "main")
            log = run_git(["log", "--oneline"], cwd=gdir)
            self.assertEqual(log.returncode, 0)
            self.assertTrue(log.stdout.strip())

            folder_proj = orch_json(
                home,
                ["project", "create", "--parent", str(tmp_path), "--name", "fproj", "--kind", "folder"],
            )[0]["project"]
            fdir = Path(folder_proj["path"])
            self.assertTrue(fdir.is_dir())
            self.assertFalse((fdir / ".git").exists())
            self.assertIsNone(folder_proj["base_ref"])

            listed, _ = orch_json(home, ["project", "list"])
            ids = {p["id"] for p in listed["projects"]}
            self.assertEqual(ids, {git_proj["id"], folder_proj["id"]})

    def test_create_rejects_invalid_inputs(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            orch_json(home, ["agent", "list"])
            for bad_name in ("a/b", "a\\b", "..", "."):
                data, proc = orch_json(
                    home,
                    ["project", "create", "--parent", str(tmp_path), "--name", bad_name, "--kind", "folder"],
                    expect_ok=False,
                )
                self.assertEqual(data["error"]["code"], "invalid_argument", bad_name)
            # relative parent rejected
            data, _ = orch_json(
                home,
                ["project", "create", "--parent", "relative_dir", "--name", "okname", "--kind", "folder"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            # non-empty target rejected
            nonempty = tmp_path / "busy"
            write_file(nonempty / "keep.txt", "x")
            data, _ = orch_json(
                home,
                ["project", "create", "--parent", str(tmp_path), "--name", "busy", "--kind", "folder"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "target_not_empty")
            # existing file target rejected
            write_file(tmp_path / "afile", "x")
            data, _ = orch_json(
                home,
                ["project", "create", "--parent", str(tmp_path), "--name", "afile", "--kind", "git"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "target_not_empty")
            # empty existing directory is allowed
            (tmp_path / "emptydir").mkdir()
            ok, _ = orch_json(
                home,
                ["project", "create", "--parent", str(tmp_path), "--name", "emptydir", "--kind", "folder"],
            )
            self.assertTrue(ok["ok"])
            # unknown default agent rejected
            data, _ = orch_json(
                home,
                ["project", "create", "--parent", str(tmp_path), "--name", "xagent",
                 "--kind", "folder", "--default-agent", "ghost"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")

    def test_add_existing_git_and_folder_and_duplicates(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            orch_json(home, ["agent", "list"])
            existing = tmp_path / "existing_git"
            existing.mkdir()
            run_git(["init", "-b", "main"], cwd=existing)
            run_git(["-c", "user.name=orch", "-c", "user.email=orch@local",
                     "commit", "--allow-empty", "-m", "init"], cwd=existing)
            added_git = orch_json(
                home, ["project", "add", "--path", str(existing), "--kind", "git"],
            )[0]["project"]
            self.assertEqual(added_git["name"], "existing_git")
            self.assertEqual(added_git["base_ref"], "main")
            folder = tmp_path / "existing_folder"
            folder.mkdir()
            added_folder = orch_json(
                home, ["project", "add", "--path", str(folder), "--kind", "folder", "--name", "fold1"],
            )[0]["project"]
            self.assertEqual(added_folder["kind"], "folder")
            self.assertIsNone(added_folder["base_ref"])
            # duplicate path / name
            data, _ = orch_json(
                home, ["project", "add", "--path", str(existing), "--kind", "git", "--name", "other"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "already_exists")
            data, _ = orch_json(
                home, ["project", "add", "--path", str(folder), "--kind", "folder", "--name", "fold1"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "already_exists")
            # non-git directory as git rejected
            plain = tmp_path / "plain"
            plain.mkdir()
            data, _ = orch_json(
                home, ["project", "add", "--path", str(plain), "--kind", "git"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            # folder rejects base-ref; missing path rejected
            data, _ = orch_json(
                home, ["project", "add", "--path", str(folder), "--kind", "folder", "--base-ref", "main"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            data, _ = orch_json(
                home, ["project", "add", "--path", str(tmp_path / "missing"), "--kind", "folder"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "invalid_argument")
            # unknown default agent rejected
            other = tmp_path / "folder2"
            other.mkdir()
            data, _ = orch_json(
                home, ["project", "add", "--path", str(other), "--kind", "folder",
                       "--default-agent", "ghost"],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "not_found")

    def test_text_output_non_json(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            proc = run_orch(home, ["project", "create", "--parent", str(tmp_path),
                                   "--name", "textproj", "--kind", "folder"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("textproj", proc.stdout)

    def test_add_git_project_rejects_subdirectory(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            repo = tmp_path / "repo"
            repo.mkdir()
            run_git(["init", "-b", "main"], cwd=repo)
            run_git(
                ["-c", "user.name=orch", "-c", "user.email=orch@local",
                 "commit", "--allow-empty", "-m", "init"],
                cwd=repo,
            )
            subdir = repo / "sub"
            subdir.mkdir()
            data, proc = orch_json(
                home,
                ["project", "add", "--path", str(subdir), "--kind", "git"],
                expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(data["error"]["code"], "invalid_argument")
            self.assertIn("repository root", data["error"]["message"])
            ok, _ = orch_json(
                home,
                ["project", "add", "--path", str(repo), "--kind", "git"],
            )
            self.assertEqual(ok["project"]["kind"], "git")
            self.assertEqual(Path(ok["project"]["path"]).resolve(), repo.resolve())


if __name__ == "__main__":
    unittest.main()
