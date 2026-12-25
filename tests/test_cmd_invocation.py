import json
import subprocess
import unittest
from pathlib import Path

from helpers import PYTHON, temp_dir, write_file
from orch.adapters import create_adapter
from orch.errors import OrchError
from orch.util import wrap_command


class CmdInvocationTest(unittest.TestCase):
    def test_cmd_wrapper_preserves_special_arguments(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            echo_script = write_file(
                tmp_path / "echo_argv.py",
                "import json, sys\nprint(json.dumps(sys.argv[1:], ensure_ascii=False))\n",
            )
            fake_cmd = tmp_path / "fake.cmd"
            fake_cmd.write_text(
                "@echo off\r\n"
                f'"{PYTHON}" "{echo_script}" %*\r\n',
                encoding="utf-8",
            )
            args = ["a&b", "x|y", "hello world", "(z)", "a>b", "c<d"]
            command = wrap_command([str(fake_cmd)] + args)
            self.assertIsInstance(command, str)
            self.assertTrue(command.startswith("cmd.exe /d /s /c "))
            proc = subprocess.Popen(
                command,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, err)
            lines = [line for line in out.splitlines() if line.strip()]
            self.assertEqual(json.loads(lines[-1]), args)

    def test_cmd_wrapper_rejects_unsafe_tokens_without_execution(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            marker = tmp_path / "marker.txt"
            marker_cmd = tmp_path / "marker.cmd"
            marker_cmd.write_text(
                "@echo off\r\n"
                f'echo ran>"{marker}"\r\n',
                encoding="utf-8",
            )
            unsafe = ["%PATH%", 'bad"quote', "bang!", "line\nbreak", "cr\rbreak"]
            for token in unsafe:
                with self.assertRaises(OrchError) as ctx:
                    wrap_command([str(marker_cmd), token])
                self.assertEqual(ctx.exception.code, "unsafe_command_argument")
            self.assertFalse(marker.exists())

    def test_cmd_wrapper_changes_only_cmd_and_bat(self):
        argv = [str(PYTHON), "-c", "print(1)"]
        self.assertEqual(wrap_command(argv), argv)

    def test_session_id_validation_new_and_resume(self):
        adapter = create_adapter({
            "id": "codex", "kind": "codex", "enabled": True,
            "command": ["codex.cmd"],
            "capabilities": ["exec_json", "resume", "read_only", "workspace_write"],
        })
        bad_values = [
            "sid-1 & whoami",
            "sid with space",
            "sid;whoami",
            "sid\nnext",
            "x" * 201,
        ]
        for bad in bad_values:
            with self.assertRaises(OrchError) as ctx:
                adapter.build_exec(
                    {"permission": "workspace-write", "agent_session_id": bad},
                    {"turn_no": 2}, "P", r"C:\w", resume=True,
                )
            self.assertEqual(ctx.exception.code, "invalid_session_id")
            with self.assertRaises(OrchError) as ctx2:
                adapter.build_exec(
                    {"permission": "workspace-write", "agent_session_id": bad},
                    {"turn_no": 1}, "P", r"C:\w", resume=False,
                )
            self.assertEqual(ctx2.exception.code, "invalid_session_id")
        with self.assertRaises(OrchError) as ctx3:
            adapter.build_exec(
                {"permission": "workspace-write"},
                {"turn_no": 2, "session_id": "bad id"},
                "P", r"C:\w", resume=True,
            )
        self.assertEqual(ctx3.exception.code, "invalid_session_id")
        valid = adapter.build_exec(
            {"permission": "workspace-write", "agent_session_id": "sid-1:A_b.c"},
            {"turn_no": 2}, "P", r"C:\w", resume=True,
        )
        self.assertIsInstance(valid["argv"], str)


if __name__ == "__main__":
    unittest.main()
