import argparse
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "parallel_runner_for_tests", ROOT / "scripts" / "run_tests_parallel.py",
)
parallel = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parallel)


class RunnerContractTest(unittest.TestCase):
    def _real_item(self, tmp, code, args=()):
        tmp = Path(tmp)
        stdout_path, stderr_path = tmp / "worker.out", tmp / "worker.err"
        stdout = stdout_path.open("w", encoding="utf-8")
        stderr = stderr_path.open("w", encoding="utf-8")
        kwargs = {"stdout": stdout, "stderr": stderr, "cwd": str(ROOT)}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        process = subprocess.Popen([sys.executable, "-c", code, *map(str, args)], **kwargs)
        stdout.close()
        stderr.close()
        job = parallel.create_anonymous_job()
        if job and not parallel.assign_pid_to_job(job, process.pid):
            parallel.close_job_handle(job)
            job = None
        return {
            "module": "real_worker", "test_ids": ["fake.C.test"], "process": process,
            "result_path": tmp / "result.json", "stdout_path": stdout_path,
            "stderr_path": stderr_path, "started": time.monotonic(),
            "job_handle": job,
        }

    def test_worker_count_contract(self):
        self.assertEqual(parallel._parser().parse_args([]).workers, 6)
        self.assertEqual(parallel.worker_count("1"), 1)
        self.assertEqual(parallel.worker_count("8"), 8)
        with self.assertRaises(argparse.ArgumentTypeError):
            parallel.worker_count("0")
        with self.assertRaises(argparse.ArgumentTypeError):
            parallel.worker_count("9")

    def test_script_entry_loads_real_job_helpers(self):
        with tempfile.TemporaryDirectory() as temp:
            code = (
                "import pathlib,runpy,sys\n"
                "script=pathlib.Path(sys.argv[1]).resolve()\n"
                "sys.path[0]=str(script.parent)\n"
                "ns=runpy.run_path(str(script), run_name='probe')\n"
                "print(ns['create_anonymous_job'].__module__)\n"
            )
            env = {key: value for key, value in os.environ.items() if key.upper() != "PYTHONPATH"}
            probe = subprocess.run(
                [sys.executable, "-c", code, str(ROOT / "scripts" / "run_tests_parallel.py")],
                cwd=temp, env=env, capture_output=True, text=True, timeout=20,
            )
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        self.assertIn("orch.process", probe.stdout)

    def test_job_unavailable_fallback_is_diagnosed(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(parallel, "create_anonymous_job", return_value=None):
            temp = Path(temp)
            result = temp / "result.json"
            stdout = temp / "stdout.log"
            stderr = temp / "stderr.log"
            with mock.patch.object(parallel.subprocess, "Popen", return_value=mock.Mock(pid=123)):
                process, job, details = parallel._popen_worker(
                    temp / "assignment.json", result, temp, stdout, stderr,
                )
            self.assertIsNone(job)
            self.assertIn("fallback", " ".join(details))

    def test_job_assignment_failure_is_diagnosed(self):
        fake_job = object()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(parallel, "create_anonymous_job", return_value=fake_job), \
                mock.patch.object(parallel, "assign_pid_to_job", return_value=False), \
                mock.patch.object(parallel, "close_job_handle"):
            temp = Path(temp)
            with mock.patch.object(parallel.subprocess, "Popen", return_value=mock.Mock(pid=123)):
                _process, job, details = parallel._popen_worker(
                    temp / "assignment.json", temp / "result.json", temp,
                    temp / "stdout.log", temp / "stderr.log",
                )
        self.assertIsNone(job)
        self.assertIn("assignment failed", " ".join(details))

    def test_taskkill_nonzero_and_none_stderr_are_safe(self):
        process = mock.Mock(pid=123, poll=lambda: None, wait=lambda timeout: None)
        with mock.patch.object(parallel.os, "name", "nt"), \
                mock.patch.object(parallel.subprocess, "run", side_effect=(
                    mock.Mock(returncode=1, stderr=b"\xff"),
                    mock.Mock(returncode=1, stderr=None),
                )):
            details = parallel._terminate_process_tree(process)
            empty_details = parallel._terminate_process_tree(process)
        self.assertIn("taskkill rc=1", details[0])
        self.assertIn("�", details[0])
        self.assertIn("taskkill rc=1", empty_details[0])

    def test_exited_process_without_job_avoids_taskkill(self):
        process = mock.Mock(pid=123, poll=lambda: 1)
        with mock.patch.object(parallel.os, "name", "nt"), \
                mock.patch.object(parallel.subprocess, "run") as taskkill:
            details = parallel._terminate_process_tree(process)
        taskkill.assert_not_called()
        self.assertIn("already exited", details[0])

    def test_worker_executes_and_reports_each_id(self):
        test_id = "test_run_tests_parallel.RunnerContractTest.test_worker_count_contract"
        records, ok = parallel.execute_test_ids([test_id])
        self.assertTrue(ok)
        self.assertEqual([record["id"] for record in records], [test_id])
        self.assertEqual(records[0]["status"], "success")

    def test_report_rejects_missing_duplicate_and_unknown_ids(self):
        expected = ["m.C.test_a", "m.C.test_b"]
        report = {
            "results": [
                {"id": "m.C.test_a", "status": "success"},
                {"id": "m.C.test_a", "status": "success"},
                {"id": "m.C.test_unknown", "status": "success"},
            ],
        }
        problems = parallel.validate_worker_report(report, expected)
        self.assertEqual(problems["missing"], ["m.C.test_b"])
        self.assertEqual(problems["duplicate"], ["m.C.test_a"])
        self.assertEqual(problems["unknown"], ["m.C.test_unknown"])

    def test_report_malformed_mismatch_and_invalid_status(self):
        problems = parallel.validate_worker_report(
            {"test_ids": ["m.C.test_a"], "results": [{"id": "m.C.test_b", "status": "bogus"}]},
            ["m.C.test_a"],
        )
        self.assertEqual(problems["missing"], ["m.C.test_a"])
        self.assertEqual(problems["unknown"], ["m.C.test_b"])
        self.assertEqual(problems["mismatch"], ["test_ids does not match results"])
        self.assertEqual(parallel.validate_worker_report({}, ["m.C.test_a"])["malformed"],
                         ["results is missing or not a list"])

    def test_invalid_status_stops_dispatch(self):
        started = []
        def start(ids, module, work_dir, index):
            started.append(module)
            return {"test_ids": ids, "module": module, "process": mock.Mock(poll=lambda: 0),
                    "started": time.monotonic()}
        def finish(item, _timeout):
            test_id = item["test_ids"][0]
            return {"test_ids": item["test_ids"], "module": item["module"], "returncode": 0,
                    "timed_out": False, "report": {"test_ids": item["test_ids"],
                    "results": [{"id": test_id, "status": "bogus"}]}}
        with mock.patch.object(parallel, "_start_worker", side_effect=start), \
                mock.patch.object(parallel, "_finish_worker", side_effect=finish):
            self.assertEqual(parallel.run_plan(["a.C.test", "b.C.test"], workers=1), 1)
        self.assertEqual(started, ["a"])

    def test_nonzero_worker_exit_is_failure(self):
        test_id = "fake_module.FakeTest.test_ok"
        started = {
            "test_ids": [test_id], "module": "fake_module", "process": mock.Mock(poll=lambda: 0),
            "started": time.monotonic(),
        }
        finished = {
            "test_ids": [test_id],
            "module": "fake_module",
            "returncode": 7,
            "timed_out": False,
            "report": {
                "test_ids": [test_id],
                "results": [{"id": test_id, "status": "success"}],
            },
        }
        with mock.patch.object(parallel, "_start_worker", return_value=started), \
                mock.patch.object(parallel, "_finish_worker", return_value=finished):
            self.assertEqual(parallel.run_plan([test_id], workers=1), 1)

    def test_timeout_and_crash_are_failures(self):
        test_id = "fake_module.FakeTest.test_timeout"
        started = {
            "test_ids": [test_id], "module": "fake_module", "process": mock.Mock(poll=lambda: 0),
            "started": time.monotonic(),
        }
        finished = {
            "test_ids": [test_id],
            "module": "fake_module",
            "returncode": -9,
            "timed_out": True,
            "report": None,
        }
        with mock.patch.object(parallel, "_start_worker", return_value=started), \
                mock.patch.object(parallel, "_finish_worker", return_value=finished):
            self.assertEqual(parallel.run_plan([test_id], workers=1), 1)

    def test_real_timeout_kills_child_and_avoids_pipe_wait(self):
        with tempfile.TemporaryDirectory() as temp:
            ready = Path(temp) / "ready.txt"
            late = Path(temp) / "late.txt"
            child = "import pathlib,time; pathlib.Path({!r}).write_text('ready'); time.sleep(.7); pathlib.Path({!r}).write_text('late')".format(str(ready), str(late))
            code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',sys.argv[1]]); time.sleep(20)"
            item = self._real_item(temp, code, [child])
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(ready.exists())
            result = parallel._finish_worker(item, watchdog_timeout=.15)
            self.assertTrue(result["timed_out"])
            self.assertIsNotNone(item["process"].poll())
            time.sleep(.9)
            self.assertFalse(late.exists())

    def test_real_timeout_without_job_uses_fallback(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(parallel, "create_anonymous_job", return_value=None), \
                mock.patch.dict(os.environ, {"PYTHONPATH": temp}, clear=False):
            temp_path = Path(temp)
            ready, late = temp_path / "ready.txt", temp_path / "late.txt"
            (temp_path / "fallback_probe.py").write_text(
                "import os,time,unittest,pathlib\n"
                "class FallbackCase(unittest.TestCase):\n"
                "    def test_sleep(self):\n"
                "        pathlib.Path(os.environ['FALLBACK_READY']).write_text('ready')\n"
                "        time.sleep(20)\n"
                "        pathlib.Path(os.environ['FALLBACK_LATE']).write_text('late')\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"FALLBACK_READY": str(ready), "FALLBACK_LATE": str(late)}, clear=False):
                item = parallel._start_worker(
                    ["fallback_probe.FallbackCase.test_sleep"], "fallback_probe", temp_path, 0,
                )
                deadline = time.monotonic() + 3
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                result = parallel._finish_worker(item, watchdog_timeout=.15)
        self.assertTrue(result["timed_out"])
        self.assertIsNotNone(item["process"].poll())
        self.assertFalse(late.exists())
        self.assertTrue(any("fallback" in text for text in result["termination"]))

    def test_real_crash_has_no_report_and_keeps_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp:
            item = self._real_item(temp, "import sys; print('crash-marker', file=sys.stderr); sys.exit(3)")
            result = parallel._finish_worker(item, watchdog_timeout=2)
            self.assertIsNone(result["report"])
            self.assertEqual(result["returncode"], 3)
            self.assertIn("crash-marker", result["stderr"])

    def test_exit_zero_with_empty_results_fails_parent(self):
        with tempfile.TemporaryDirectory() as temp:
            item = self._real_item(temp, "import sys; sys.exit(0)")
            with mock.patch.object(parallel, "_start_worker", return_value=item):
                self.assertEqual(parallel.run_plan(["fake.C.test"], workers=1), 1)

    def test_start_failure_and_diagnostics_are_reported(self):
        output = io.StringIO()
        with mock.patch.object(parallel, "_start_worker", side_effect=OSError("start-marker")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(parallel.run_plan(["fake.C.test"], workers=1), 1)
        self.assertIn("start-marker", output.getvalue())

    def test_failure_output_and_worker_streams_are_reported(self):
        test_id = "fake.C.test"
        started = {"test_ids": [test_id], "module": "fake", "process": mock.Mock(poll=lambda: 0),
                   "started": time.monotonic()}
        finished = {"test_ids": [test_id], "module": "fake", "returncode": 1,
                    "timed_out": False, "report": {"test_ids": [test_id],
                    "results": [{"id": test_id, "status": "failure", "output": "trace-marker"}]},
                    "stdout": "stdout-marker", "stderr": "stderr-marker", "termination": []}
        output = io.StringIO()
        with mock.patch.object(parallel, "_start_worker", return_value=started), \
                mock.patch.object(parallel, "_finish_worker", return_value=finished), \
                contextlib.redirect_stdout(output):
            self.assertEqual(parallel.run_plan([test_id], workers=1), 1)
        text = output.getvalue()
        self.assertIn("trace-marker", text)
        self.assertIn("stdout-marker", text)
        self.assertIn("stderr-marker", text)

    def test_real_run_plan_failure_prints_worker_test_traceback(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.dict(os.environ, {"PYTHONPATH": temp}, clear=False):
            temp_path = Path(temp)
            (temp_path / "diagnostic_probe.py").write_text(
                "import sys,unittest\n"
                "class Failing(unittest.TestCase):\n"
                "    def test_markers(self):\n"
                "        print('stdout-marker')\n"
                "        print('stderr-marker', file=sys.stderr)\n"
                "        self.fail('traceback-marker')\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = parallel.run_plan(
                    ["diagnostic_probe", "diagnostic_probe.Failing.test_markers"],
                    workers=1, watchdog_timeout=5,
                )
        self.assertEqual(result, 1)
        text = output.getvalue()
        for marker in ("Diagnostics:", "suite ID mismatch", "traceback-marker",
                       "stdout-marker", "stderr-marker", "termination:"):
            self.assertIn(marker, text)

    def test_cross_worker_duplicate_sets_failure(self):
        ids = ["a.C.test_a", "b.C.test_b"]
        started = {"test_ids": ids[:1], "module": "a", "process": mock.Mock(poll=lambda: 0),
                   "started": time.monotonic()}
        def start(test_ids, module, work_dir, index):
            return dict(started, test_ids=test_ids, module=module)
        def finish(item, _timeout):
            return {"test_ids": item["test_ids"], "module": item["module"], "returncode": 0,
                    "timed_out": False, "report": {"test_ids": ["a.C.test_a"],
                    "results": [{"id": "a.C.test_a", "status": "success"}]}}
        output = io.StringIO()
        with mock.patch.object(parallel, "_start_worker", side_effect=start), \
                mock.patch.object(parallel, "_finish_worker", side_effect=finish):
            with contextlib.redirect_stdout(output):
                self.assertEqual(parallel.run_plan(ids, workers=2), 1)
        self.assertIn("duplicate across workers", output.getvalue())

    def test_teardown_class_error_is_not_success(self):
        source = (
            "import unittest\n"
            "class CleanupCase(unittest.TestCase):\n"
            "    def test_method(self): pass\n"
            "    @classmethod\n"
            "    def tearDownClass(cls): raise RuntimeError('cleanup-marker')\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            module_path = Path(temp) / "cleanup_probe.py"
            module_path.write_text(source, encoding="utf-8")
            sys.path.insert(0, temp)
            try:
                test_id = "cleanup_probe.CleanupCase.test_method"
                records, ok = parallel.execute_test_ids([test_id])
            finally:
                sys.path.remove(temp)
                sys.modules.pop("cleanup_probe", None)
        self.assertFalse(ok)
        self.assertEqual(records[0]["status"], "error")
        self.assertIn("cleanup-marker", records[0]["output"])

    def test_teardown_module_error_is_not_success(self):
        source = (
            "import unittest\n"
            "class CleanupCase(unittest.TestCase):\n"
            "    def test_method(self): pass\n"
            "def tearDownModule(): raise RuntimeError('module-cleanup-marker')\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "module_cleanup_probe.py"
            path.write_text(source, encoding="utf-8")
            sys.path.insert(0, temp)
            try:
                records, ok = parallel.execute_test_ids(["module_cleanup_probe.CleanupCase.test_method"])
            finally:
                sys.path.remove(temp)
                sys.modules.pop("module_cleanup_probe", None)
        self.assertFalse(ok)
        self.assertEqual(records[0]["status"], "error")
        self.assertIn("module-cleanup-marker", records[0]["output"])

    def test_first_failure_stops_new_module_dispatch(self):
        first = "a_module.FakeTest.test_failure"
        second = "b_module.FakeTest.test_unrun"
        started_modules = []

        def start(ids, module, work_dir, index):
            started_modules.append(module)
            return {
                "test_ids": ids, "module": module, "process": mock.Mock(poll=lambda: 0),
                "started": time.monotonic(),
            }

        def finish(item, _timeout):
            test_id = item["test_ids"][0]
            return {
                "test_ids": item["test_ids"], "module": item["module"], "returncode": 1,
                "timed_out": False,
                "report": {
                    "test_ids": item["test_ids"],
                    "results": [{"id": test_id, "status": "failure"}],
                },
            }

        with mock.patch.object(parallel, "_start_worker", side_effect=start), \
                mock.patch.object(parallel, "_finish_worker", side_effect=finish):
            self.assertEqual(parallel.run_plan([first, second, "c_module.FakeTest.test_unrun"], workers=2), 1)
        self.assertEqual(started_modules, ["a_module", "b_module"])

    def test_exclusive_ids_are_started_before_module_workers(self):
        exclusive = next(iter(parallel.EXCLUSIVE_TEST_IDS))
        ordinary = "fake_module.FakeTest.test_ok"
        calls = []

        def start(ids, module, work_dir, index):
            calls.append((ids, module))
            return {
                "test_ids": ids, "module": module, "process": mock.Mock(poll=lambda: 0),
                "started": time.monotonic(),
            }

        def finish(item, _timeout):
            return {
                "test_ids": item["test_ids"],
                "module": item["module"],
                "returncode": 0,
                "timed_out": False,
                "report": {
                    "test_ids": item["test_ids"],
                    "results": [{"id": item["test_ids"][0], "status": "success"}],
                },
            }

        with mock.patch.object(parallel, "_start_worker", side_effect=start), \
                mock.patch.object(parallel, "_finish_worker", side_effect=finish):
            self.assertEqual(parallel.run_plan([ordinary, exclusive], workers=2), 0)
        self.assertEqual(calls[0][0], [exclusive])
        self.assertEqual(calls[1][0], [ordinary])

    def test_worker_environment_isolated(self):
        base = {
            "ORCH_HOME": "secret-home",
            "ORCH_FLOW_DIR": "flow",
            "ORCH_FLOW_ACCEPT_DIR": "accept",
            "ORCH_LAUNCHER": "launcher",
            "ORCH_TEST_MARKER": "test-marker",
            "DEEPSEEK_API_KEY": "fake-key",
            "FAKE_API_KEY": "fake-key",
            "KEEP_THIS": "kept",
        }
        env = parallel.build_worker_environment(ROOT / "tmp-worker", base)
        for key in (
            "ORCH_HOME", "ORCH_FLOW_DIR", "ORCH_FLOW_ACCEPT_DIR", "ORCH_LAUNCHER",
            "ORCH_TEST_MARKER", "DEEPSEEK_API_KEY", "FAKE_API_KEY",
        ):
            self.assertNotIn(key, env)
        self.assertEqual(env["KEEP_THIS"], "kept")
        self.assertEqual(env["TMP"], str((ROOT / "tmp-worker").resolve()))
        self.assertEqual(env["TEMP"], env["TMP"])
        self.assertEqual(env["TMPDIR"], env["TMP"])


if __name__ == "__main__":
    unittest.main()
