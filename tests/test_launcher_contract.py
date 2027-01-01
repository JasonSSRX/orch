import io
import os
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import ORCH_CMD, PYTHON, temp_dir


class LauncherContractTest(unittest.TestCase):
    def test_wrapper_preserves_spaced_argument_and_exit_code(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            wrapper_dir = root / "python wrapper dir"
            wrapper_dir.mkdir()
            output = root / "arguments.txt"
            wrapper = wrapper_dir / "python wrapper.cmd"
            wrapper.write_text(
                '@echo off\r\n'
                f'>"{output}" echo %*\r\n'
                'exit /b 23\r\n',
                encoding="utf-8", newline="",
            )
            env = os.environ.copy()
            env["ORCH_PYTHON"] = str(wrapper)
            proc = subprocess.run(
                [str(ORCH_CMD), "argument with spaces"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, env=env,
            )
            self.assertEqual(proc.returncode, 23)
            self.assertIn('"argument with spaces"', output.read_text(encoding="utf-8"))

    def test_old_python_from_launcher_prints_three_lines(self):
        old_env = os.environ.copy()
        old_stderr = sys.stderr
        try:
            os.environ["ORCH_LAUNCHER"] = "1"
            os.environ["ORCH_PYTHON"] = r"Z:\fake orch\python.exe"
            sys.stderr = io.StringIO()
            with mock.patch.object(sys, "version_info", (3, 10, 9, "final", 0)):
                with self.assertRaises(SystemExit) as raised:
                    runpy.run_module("orch", run_name="__main__")
            self.assertEqual(raised.exception.code, 1)
            lines = sys.stderr.getvalue().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertIn('ORCH_PYTHON="Z:\\fake orch\\python.exe"', lines[2])
        finally:
            sys.stderr = old_stderr
            os.environ.clear()
            os.environ.update(old_env)

    def test_old_python_wrapper_uses_orch_python_path(self):
        with temp_dir() as tmp:
            wrapper_dir = Path(tmp) / "old python wrapper dir"
            wrapper_dir.mkdir()
            wrapper = wrapper_dir / "old python wrapper.cmd"
            script = (
                "import runpy,sys; "
                "sys.version_info=(3,10,9,'final',0); "
                "runpy.run_module('orch', run_name='__main__')"
            )
            wrapper.write_text(
                '@echo off\r\n'
                f'call "{PYTHON}" -c "{script}"\r\n'
                'exit /b %ERRORLEVEL%\r\n', encoding="utf-8", newline="",
            )
            env = os.environ.copy()
            env["ORCH_PYTHON"] = str(wrapper)
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, env=env,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(len(proc.stderr.splitlines()), 3)
            self.assertIn("ORCH_PYTHON", proc.stderr.splitlines()[2])

    def test_old_python_direct_module_prints_only_two_lines(self):
        old_env = os.environ.copy()
        old_stderr = sys.stderr
        try:
            os.environ.pop("ORCH_LAUNCHER", None)
            os.environ.pop("ORCH_PYTHON", None)
            sys.stderr = io.StringIO()
            with mock.patch.object(sys, "version_info", (3, 10, 9, "final", 0)):
                with self.assertRaises(SystemExit) as raised:
                    runpy.run_module("orch", run_name="__main__")
            self.assertEqual(raised.exception.code, 1)
            lines = sys.stderr.getvalue().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(all("is invalid:" not in line for line in lines))
        finally:
            sys.stderr = old_stderr
            os.environ.clear()
            os.environ.update(old_env)

    def test_missing_bare_orch_python_does_not_fallback(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            marker = root / "fallback-marker.txt"
            py_marker = root / "py-fallback-marker.txt"
            fake_py = root / "py.cmd"
            fake = root / "python.cmd"
            fake_py.write_text(
                f'@echo off\r\necho fallback>{py_marker}\r\nexit /b 0\r\n',
                encoding="utf-8", newline="",
            )
            fake.write_text(
                f'@echo off\r\necho fallback>{marker}\r\nexit /b 0\r\n',
                encoding="utf-8", newline="",
            )
            env = os.environ.copy()
            env["ORCH_PYTHON"] = "missing-orch-python"
            env["PATH"] = str(root) + os.pathsep + os.environ.get("PATH", "")
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, env=env,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(len(proc.stderr.splitlines()), 3)
            self.assertIn("ORCH_PYTHON", proc.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(py_marker.exists())

    def test_missing_path_orch_python_does_not_fallback(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            py_marker = root / "py-fallback-marker.txt"
            python_marker = root / "python-fallback-marker.txt"
            (root / "py.cmd").write_text(
                f'@echo off\r\necho fallback>{py_marker}\r\nexit /b 0\r\n',
                encoding="utf-8", newline="",
            )
            (root / "python.cmd").write_text(
                f'@echo off\r\necho fallback>{python_marker}\r\nexit /b 0\r\n',
                encoding="utf-8", newline="",
            )
            env = os.environ.copy()
            env["ORCH_PYTHON"] = str(root / "missing python.exe")
            env["PATH"] = str(root) + os.pathsep + os.environ.get("PATH", "")
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, env=env,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(len(proc.stderr.splitlines()), 3)
            self.assertIn("ORCH_PYTHON", proc.stderr)
            self.assertFalse(py_marker.exists())
            self.assertFalse(python_marker.exists())

    def test_directory_orch_python_fails_fast(self):
        with temp_dir() as tmp:
            env = os.environ.copy()
            env["ORCH_PYTHON"] = str(Path(tmp))
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, env=env,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(len(proc.stderr.splitlines()), 3)
            self.assertIn("ORCH_PYTHON", proc.stderr)

    def test_non_python_candidate_exit_code_is_transparent(self):
        with temp_dir() as tmp:
            wrapper = Path(tmp) / "non python.cmd"
            marker = Path(tmp) / "non-python.marker"
            wrapper.write_text(
                f'@echo off\r\necho invoked>{marker}\r\nexit /b 7\r\n',
                encoding="utf-8", newline="",
            )
            env = os.environ.copy()
            env["ORCH_PYTHON"] = str(wrapper)
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, env=env,
            )
            self.assertEqual(proc.returncode, 7)
            self.assertTrue(marker.exists())
            self.assertNotIn("no usable Python 3.11+ interpreter found", proc.stderr)

    def test_bare_python_candidate_is_usable(self):
        env = os.environ.copy()
        env["ORCH_PYTHON"] = "python"
        proc = subprocess.run(
            [str(ORCH_CMD), "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "orch 0.2.7")

    def test_unset_orch_python_keeps_py_then_python_order(self):
        with temp_dir() as tmp:
            root = Path(tmp)
            py_marker = root / "py.marker"
            python_marker = root / "python.marker"
            fake_py = root / "py.cmd"
            fake_python = root / "python.cmd"
            fake_py.write_text(
                '@echo off\r\n'
                f'echo py>{py_marker}\r\n'
                'if "%1"=="-3" shift\r\n'
                f'call "{PYTHON}" %1 %2 %3 %4 %5 %6 %7 %8 %9\r\n'
                'exit /b %ERRORLEVEL%\r\n', encoding="utf-8", newline="",
            )
            fake_python.write_text(
                '@echo off\r\n'
                f'echo python>{python_marker}\r\n'
                'exit /b 17\r\n', encoding="utf-8", newline="",
            )
            env = os.environ.copy()
            env.pop("ORCH_PYTHON", None)
            env["PATH"] = str(root)
            proc = subprocess.run(
                [str(ORCH_CMD), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "orch 0.2.7")
            self.assertTrue(py_marker.exists())
            self.assertFalse(python_marker.exists())


if __name__ == "__main__":
    unittest.main()
