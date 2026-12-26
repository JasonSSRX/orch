import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import create_project, orch_json, submit, temp_dir, wait_task, write_file
from orch import agent_ops, folder_ops, process
from orch.errors import OrchError
from orch.util import run_git


class ProcessTreeRound3GapsTest(unittest.TestCase):
    def test_kill_tree_and_terminate_worker_use_tree_and_token_fallback(self):
        with mock.patch.object(process, "terminate_process_tree_token", return_value=False) as tree, \
             mock.patch.object(process, "terminate_process_token", return_value=True) as token:
            self.assertTrue(process.kill_tree(987654, "token"))
            tree.assert_called_once_with(987654, "token")
            token.assert_called_once_with(987654, "token")

        with mock.patch.object(process, "worker_job_name", return_value=None), \
             mock.patch.object(process, "terminate_process_tree_token", return_value=True) as tree:
            self.assertTrue(process.terminate_worker("task_x", "turn_x", 987654, "token"))
            tree.assert_called_once_with(987654, "token")

    def test_agent_smoke_terminate_proc_falls_back_after_tree_failure(self):
        class FakeProcess:
            pid = 987654

            def __init__(self):
                self.returncode = None
                self.stdin = None
                self.stdout = io.StringIO("")
                self.stderr = io.StringIO("")
                self.killed = False

            def poll(self):
                return self.returncode

            def kill(self):
                self.killed = True
                self.returncode = 9

            def wait(self, timeout=None):
                return self.returncode

        class FakeAdapter:
            kind = "generic"

            @staticmethod
            def supports_permission(permission):
                return permission == "read-only"

            @staticmethod
            def build_exec(task, turn, prompt, run_dir, resume=False):
                return {"argv": ["fake-agent"]}

            @staticmethod
            def parse_stream(lines):
                return {"final_message": "", "session_id": None}

        with tempfile.TemporaryDirectory() as tmp:
            proc = FakeProcess()
            with mock.patch.object(agent_ops, "load_agent", return_value={"enabled": True}), \
                 mock.patch.object(agent_ops, "create_adapter", return_value=FakeAdapter()), \
                 mock.patch.object(agent_ops.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(agent_ops, "create_anonymous_job", return_value=None), \
                 mock.patch.object(agent_ops, "process_start_token", return_value="token"), \
                 mock.patch.object(agent_ops, "terminate_process_tree_token", return_value=False) as tree:
                result = agent_ops.agent_smoke({}, Path(tmp), "fake", timeout_sec=0)
            self.assertTrue(result["timed_out"])
            self.assertTrue(proc.killed)
            tree.assert_called_once_with(proc.pid, "token")


class GitReadonlySpaceRound3GapsTest(unittest.TestCase):
    def test_ignored_file_with_space_is_readonly_violation(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(home, root, "ignored-space", "git")
            project_path = Path(project["path"])
            write_file(project_path / ".gitignore", "ignored file.txt\n")
            write_file(project_path / "tracked.txt", "base\n")
            run_git(["add", ".gitignore", "tracked.txt"], cwd=project_path)
            committed = run_git(
                ["-c", "user.name=orch", "-c", "user.email=orch@local", "commit", "-m", "fixtures"],
                cwd=project_path,
            )
            self.assertEqual(committed.returncode, 0, committed.stderr)
            script = write_file(
                root / "space_agent.py",
                "from pathlib import Path\n"
                "Path('ignored file.txt').write_text('changed', encoding='utf-8')\n"
                "print('MOCK_FINAL OK', flush=True)\n",
            )
            config = (
                'id = "spacecli"\nkind = "generic"\n'
                f"command = [{json.dumps(sys.executable)}, {json.dumps(str(script))}]\n"
                'enabled = true\ncapabilities = ["exec_json", "workspace_write", "read_only"]\n'
                'args_new = []\nprobe_args = []\noutput_mode = "text"\n'
                '[permission_map]\nread-only = "read-only"\nworkspace-write = "workspace-write"\n'
            )
            write_file(home / "agents" / "spacecli.toml", config)
            prompt = write_file(root / "prompt.txt", "run\n")
            response, _ = submit(
                home, project["id"], "ignored space", prompt, agent="spacecli",
                extra=["--permission", "read-only"],
            )
            status = wait_task(home, response["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "readonly_violation")
            result, _ = orch_json(home, ["task", "result", response["task_id"], "--full"])
            self.assertEqual(result["changed_files"], ["ignored file.txt"])


class SymlinkRound3GapsTest(unittest.TestCase):
    @staticmethod
    def _link_or_placeholder(root, name, target, target_is_directory=False):
        link = root / name
        try:
            os.symlink(target, link, target_is_directory=target_is_directory)
            return True
        except (OSError, NotImplementedError):
            if link.is_symlink() or os.path.lexists(link):
                try:
                    link.unlink(missing_ok=True)
                except OSError:
                    os.unlink(link)
            link.write_text("symlink placeholder", encoding="utf-8")
            return False

    def test_chain_symlink_escape_is_rejected_by_real_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            outside = Path(tmp) / "outside"
            root.mkdir()
            outside.mkdir()
            (outside / "payload.txt").write_text("outside", encoding="utf-8")
            first = self._link_or_placeholder(root, "a", "b", True)
            second = self._link_or_placeholder(root, "b", "../outside", True)
            if first != second:
                for name in ("a", "b"):
                    path = root / name
                    if path.is_symlink():
                        path.unlink()
                    elif path.exists():
                        path.unlink()
                    path.write_text("symlink placeholder", encoding="utf-8")
                first = second = False

            def reject_all():
                with self.assertRaises(OrchError):
                    folder_ops.assert_safe_symlinks(root)
                with self.assertRaises(OrchError):
                    folder_ops.tree_hash(root)
                with self.assertRaises(OrchError):
                    folder_ops.create_snapshot(root, Path(tmp) / "snapshot")

            if first and second:
                reject_all()
            else:
                original_kind = folder_ops._entry_kind
                original_realpath = folder_ops.os.path.realpath

                def fake_kind(entry):
                    return "symlink" if entry.name in {"a", "b"} else original_kind(entry)

                def fake_readlink(entry):
                    return "b" if Path(entry).name == "a" else "../outside"

                def fake_realpath(path, *args, **kwargs):
                    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(root / "b")):
                        return str(outside)
                    return original_realpath(path, *args, **kwargs)

                with mock.patch.object(folder_ops, "_entry_kind", side_effect=fake_kind), \
                     mock.patch.object(folder_ops.os, "readlink", side_effect=fake_readlink), \
                     mock.patch.object(folder_ops.os.path, "realpath", side_effect=fake_realpath):
                    reject_all()

    def test_excluded_directory_symlink_is_rejected_by_tree_hash_and_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "excluded").mkdir()
            actual = self._link_or_placeholder(root, "link", "excluded", True)

            def reject_all():
                with self.assertRaises(OrchError):
                    folder_ops.assert_safe_symlinks(root, ["excluded/"])
                with self.assertRaises(OrchError):
                    folder_ops.tree_hash(root, exclude=["excluded/"])
                with self.assertRaises(OrchError):
                    folder_ops.create_snapshot(
                        root, Path(tmp) / "snapshot", exclude=["excluded/"],
                    )

            if actual:
                reject_all()
            else:
                original_kind = folder_ops._entry_kind

                def fake_kind(entry):
                    return "symlink" if entry.name == "link" else original_kind(entry)

                with mock.patch.object(folder_ops, "_entry_kind", side_effect=fake_kind), \
                     mock.patch.object(folder_ops.os, "readlink", return_value="excluded"):
                    reject_all()


class SetupMetaRound3GapsTest(unittest.TestCase):
    def test_setup_failed_meta_has_kill_protection_and_truncation(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            home = root / "home"
            project = create_project(
                home, root, "setup-meta", "git",
                extra=["--setup-cmd", "type definitely_missing_setup_file.txt"],
            )
            prompt = write_file(root / "prompt.txt", "MOCK_FINAL NEVER\n")
            response, _ = submit(home, project["id"], "setup failed", prompt)
            status = wait_task(home, response["task_id"])
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error_code"], "setup_failed")
            meta = json.loads(
                (home / "runs" / response["task_id"] / "turn_1" / "meta.json")
                .read_text(encoding="utf-8")
            )
            self.assertIn(meta["kill_protection"], {"job", "degraded", "token"})
            self.assertFalse(meta["output_truncated"])


if __name__ == "__main__":
    unittest.main()
