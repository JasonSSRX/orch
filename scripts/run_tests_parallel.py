#!/usr/bin/env python3
from __future__ import annotations
import argparse, contextlib, io, json, os, signal, subprocess, sys, tempfile, time, traceback, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; SCRIPT = Path(__file__).resolve()
for _import_path in (ROOT, ROOT / "tests"):
    if str(_import_path) not in sys.path:
        sys.path.insert(0, str(_import_path))
try:
    from orch.process import assign_pid_to_job, close_job_handle, create_anonymous_job, terminate_job_handle
except ImportError:
    assign_pid_to_job = close_job_handle = create_anonymous_job = terminate_job_handle = lambda *_: False
# Source: 2026-12-30 serial full unittest baseline (1223.140s).
WATCHDOG_TIMEOUT_SEC = 1223
DEFAULT_WORKERS = 6
MAX_WORKERS = 8
EXCLUSIVE_TEST_IDS = frozenset(
    {
        "test_advisor.AdvisorTest.test_fallbacks_to_rule_keep_task_running",
        "test_orch_flow_common.CommonDefaultsTest.test_run_orch_kills_process_tree_on_timeout_and_cleans_git_env",
        "test_runtime.RuntimeTest.test_cmd_agent_timeout_kills_subtree_and_keeps_artifacts",
        "test_runtime.RuntimeTest.test_setup_cmd_timeout_kills_process_tree",
        "test_runtime.RuntimeTest.test_run_process_shell_timeout_returns_promptly",
        "test_smoke.SmokeTest.test_smoke_timeout_kills_cmd_subtree",
        "test_worker_logging.StreamLogPumpTest.test_pump_redacts_collects_and_flushes_periodically",
        "test_worker_logging.StreamLogPumpTest.test_close_timeout_stops_collecting_and_cleans_up",
    }
)
_CLEARED_ENV_NAMES = {"ORCH_HOME", "ORCH_FLOW_DIR", "ORCH_FLOW_ACCEPT_DIR", "ORCH_LAUNCHER", "DEEPSEEK_API_KEY"}
def _flatten_suite(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten_suite(item)
        else:
            yield item
def discover_test_ids(start_dir: Path | str = ROOT / "tests") -> list[str]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    suite = unittest.defaultTestLoader.discover(str(start_dir), pattern="test*.py")
    return [test.id() for test in _flatten_suite(suite)]
def select_test_ids(test_ids: list[str], selectors: list[str] | None) -> list[str]:
    if not selectors:
        return list(test_ids)
    return [test_id for test_id in test_ids if any(
        test_id == selector or test_id.startswith(selector + ".") for selector in selectors)]
def worker_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("workers must be an integer from 1 to 8") from exc
    if not 1 <= count <= MAX_WORKERS:
        raise argparse.ArgumentTypeError("workers must be between 1 and 8")
    return count
def build_worker_environment(tmp_dir: Path | str, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    for key in list(env):
        upper = key.upper()
        if (
            upper in _CLEARED_ENV_NAMES
            or upper.startswith("ORCH_FLOW_")
            or upper.startswith("ORCH_TEST_")
            or upper == "DEEPSEEK_API_KEY"
            or upper.endswith("_API_KEY")
            or upper.endswith("_TOKEN")
        ):
            env.pop(key, None)
    path = str(Path(tmp_dir).resolve())
    env["TMP"] = path
    env["TEMP"] = path
    env["TMPDIR"] = path
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
class _RecordingResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.statuses: dict[str, str] = {}
    def _set(self, test, status: str):
        self.statuses[test.id()] = status
    def addSuccess(self, test):
        super().addSuccess(test); self._set(test, "success")
    def addSkip(self, test, reason):
        super().addSkip(test, reason); self._set(test, "skipped")
    def addFailure(self, test, err):
        super().addFailure(test, err); self._set(test, "failure")
    def addError(self, test, err):
        super().addError(test, err); self._set(test, "error")
def execute_test_ids(test_ids: list[str]) -> tuple[list[dict], bool]:
    records = []
    all_ok = True
    loader = unittest.defaultTestLoader
    for requested_id in test_ids:
        output = io.StringIO()
        status = "error"
        try:
            suite = loader.loadTestsFromName(requested_id)
            loaded_ids = [test.id() for test in _flatten_suite(suite)]
            if loaded_ids != [requested_id]:
                output.write(f"suite ID mismatch: expected {requested_id!r}, got {loaded_ids!r}\n")
                records.append({"id": requested_id, "status": "error", "output": output.getvalue()})
                all_ok = False
                continue
            result = _RecordingResult()
            runner = unittest.TextTestRunner(stream=output, verbosity=1, resultclass=lambda *_: result)
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                runner.run(suite)
            status = result.statuses.get(requested_id, "error")
            if not result.wasSuccessful():
                for failed_test, error in result.errors + result.failures:
                    output.write(error if isinstance(error, str) else result._exc_info_to_string(error, failed_test))
                status = "error" if result.errors else "failure"
        except BaseException:
            traceback.print_exc(file=output)
            status = "error"
        if status in {"failure", "error"}:
            all_ok = False
        records.append({"id": requested_id, "status": status, "output": output.getvalue()})
    return records, all_ok
def _write_json_atomic(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)
def worker_main(assignment_path: Path, result_path: Path, tmp_dir: Path) -> int:
    records = []
    ok = False
    try:
        assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
        test_ids = [str(item) for item in assignment["test_ids"]]
        clean_env = build_worker_environment(tmp_dir, os.environ)
        for key in list(os.environ):
            if key not in clean_env:
                os.environ.pop(key, None)
        os.environ.update(clean_env)
        os.chdir(ROOT)
        records, ok = execute_test_ids(test_ids)
        return_code = 0 if ok else 1
    except BaseException:
        output = io.StringIO()
        traceback.print_exc(file=output)
        records = [
            {"id": item, "status": "error", "output": output.getvalue()}
            for item in locals().get("test_ids", [])
        ]
        return_code = 1
    finally:
        _write_json_atomic(
            result_path,
            {"test_ids": [record["id"] for record in records], "results": records, "ok": ok},
        )
    return return_code
def validate_worker_report(report: dict | None, expected_ids: list[str]) -> dict[str, list[str]]:
    expected = list(expected_ids)
    if not isinstance(report, dict) or not isinstance(report.get("results"), list):
        return {"missing": expected, "duplicate": [], "unknown": [],
                "malformed": ["results is missing or not a list"], "mismatch": []}
    rows = report["results"]
    ids = [str(row.get("id")) for row in rows if isinstance(row, dict) and "id" in row]
    malformed = ["result entry has no id" for row in rows if not isinstance(row, dict) or "id" not in row]
    declared = report.get("test_ids")
    if not isinstance(declared, list):
        malformed.append("test_ids is missing or not a list")
        declared = []
    declared = [str(item) for item in declared]
    duplicate = sorted({item for item in ids if ids.count(item) > 1})
    mismatch = [] if declared == ids else ["test_ids does not match results"]
    return {"missing": sorted(set(expected) - set(ids)), "duplicate": duplicate,
            "unknown": sorted(set(ids) - set(expected)), "malformed": malformed,
            "mismatch": mismatch}
_WAIT_LIMIT = 5.0; _DIAGNOSTIC_LIMIT = 8000
def _wait_process(process, timeout: float) -> bool:
    try:
        process.wait(timeout=max(0.01, min(float(timeout), _WAIT_LIMIT)))
        return True
    except subprocess.TimeoutExpired:
        return False
def _terminate_process_tree(process, job_handle=None) -> list[str]:
    details = []
    if os.name == "nt":
        if process.poll() is not None:
            try:
                if job_handle and terminate_job_handle(job_handle): return details
            except Exception as exc:
                details.append(f"Job Object termination failed: {exc}")
            details.append("worker already exited without a usable Job Object")
            return details
        if not job_handle or not terminate_job_handle(job_handle):
            try:
                result = subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True, timeout=_WAIT_LIMIT, check=False,
                )
                if result.returncode:
                    stderr = result.stderr or b""
                    if isinstance(stderr, bytes):
                        stderr = stderr.decode("utf-8", errors="replace")
                    details.append(f"taskkill rc={result.returncode}: {str(stderr).strip()}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                details.append(f"taskkill failed: {exc}")
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError) as exc:
            details.append(f"SIGTERM group failed: {exc}")
        if _wait_process(process, _WAIT_LIMIT):
            try:
                os.killpg(process.pid, 0)
            except (ProcessLookupError, OSError):
                return details
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError) as exc:
                details.append(f"SIGKILL group failed: {exc}")
    if not _wait_process(process, _WAIT_LIMIT):
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError) as exc:
            details.append(f"SIGKILL group failed: {exc}")
        if not _wait_process(process, _WAIT_LIMIT):
            details.append("worker root did not exit after bounded termination")
    return details
def _popen_worker(assignment_path: Path, result_path: Path, tmp_dir: Path,
                  stdout_path: Path, stderr_path: Path):
    command = [sys.executable, str(SCRIPT), "--worker", "--assignment", str(assignment_path),
               "--result", str(result_path), "--tmp-dir", str(tmp_dir)]
    kwargs = {
        "cwd": str(ROOT),
        "env": build_worker_environment(tmp_dir),
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr, **kwargs)
    job_diagnostics = []
    try:
        job = create_anonymous_job()
    except Exception as exc:
        job, job_diagnostics = None, [f"Job Object creation failed: {exc}"]
    if job:
        try:
            assigned = assign_pid_to_job(job, process.pid)
        except Exception as exc:
            assigned = False
            job_diagnostics.append(f"Job Object assignment failed: {exc}")
        if not assigned:
            if not job_diagnostics:
                job_diagnostics.append("Job Object assignment failed")
            close_job_handle(job)
            job = None
    elif not job_diagnostics:
        job_diagnostics.append("Job Object unavailable, using process-tree fallback")
    return process, job, job_diagnostics
def _read_diagnostic(path: Path) -> str:
    try:
        data = path.read_bytes()[-_DIAGNOSTIC_LIMIT:]
        text = data.decode("utf-8", errors="replace")
        return text if len(data) < _DIAGNOSTIC_LIMIT else "[truncated]\n" + text
    except OSError as exc:
        return f"unable to read {path.name}: {exc}"
def _finish_worker(item: dict, watchdog_timeout: float) -> dict:
    process = item["process"]
    started = item["started"]
    timed_out = False
    termination = []
    while True:
        remaining = watchdog_timeout - (time.monotonic() - started)
        if process.poll() is not None:
            timed_out = remaining <= 0
            if timed_out:
                termination = _terminate_process_tree(process, item.get("job_handle"))
            break
        if remaining <= 0:
            timed_out = True
            termination = _terminate_process_tree(process, item.get("job_handle"))
            break
        if not _wait_process(process, min(0.2, remaining)):
            continue
    if not timed_out and process.returncode not in (0, None):
        termination = _terminate_process_tree(process, item.get("job_handle"))
    report = None
    if item["result_path"].is_file():
        try:
            report = json.loads(item["result_path"].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = None
    if item.get("job_handle"):
        close_job_handle(item["job_handle"])
    return {
        "module": item["module"],
        "test_ids": item["test_ids"],
        "returncode": process.returncode,
        "timed_out": timed_out,
        "report": report,
        "stdout": _read_diagnostic(item["stdout_path"]),
        "stderr": _read_diagnostic(item["stderr_path"]),
        "termination": item.get("job_diagnostics", []) + termination,
    }
def _start_worker(test_ids: list[str], module: str, work_dir: Path, index: int) -> dict:
    assignment_path = work_dir / f"assignment_{index}.json"
    result_path = work_dir / f"result_{index}.json"
    stdout_path = work_dir / f"stdout_{index}.log"
    stderr_path = work_dir / f"stderr_{index}.log"
    tmp_dir = work_dir / f"tmp_{index}"
    tmp_dir.mkdir()
    _write_json_atomic(assignment_path, {"test_ids": test_ids})
    process, job_handle, job_diagnostics = _popen_worker(
        assignment_path, result_path, tmp_dir, stdout_path, stderr_path,
    )
    return {
        "module": module,
        "test_ids": test_ids,
        "assignment_path": assignment_path,
        "result_path": result_path,
        "tmp_dir": tmp_dir,
        "stdout_path": stdout_path,
        "stderr_path": stderr_path,
        "job_handle": job_handle,
        "job_diagnostics": job_diagnostics,
        "process": process,
        "started": time.monotonic(),
    }
def _module_groups(test_ids: list[str]) -> list[tuple[str, list[str]]]:
    groups: dict[str, list[str]] = {}
    for test_id in test_ids:
        parts = test_id.rsplit(".", 2)
        module = parts[0] if len(parts) == 3 else test_id.rsplit(".", 1)[0]
        groups.setdefault(module, []).append(test_id)
    return sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
def _clip(text: str) -> str:
    text = str(text or "")
    return text if len(text) <= _DIAGNOSTIC_LIMIT else "[truncated]\n" + text[-_DIAGNOSTIC_LIMIT:]
def run_plan(test_ids: list[str], workers: int = DEFAULT_WORKERS, watchdog_timeout: float = WATCHDOG_TIMEOUT_SEC) -> int:
    exclusive = [test_id for test_id in test_ids if test_id in EXCLUSIVE_TEST_IDS]
    parallel_ids = [test_id for test_id in test_ids if test_id not in EXCLUSIVE_TEST_IDS]
    all_records: dict[str, dict] = {}
    failures: list[str] = []
    unrun: list[str] = []
    diagnostics: list[str] = []
    failure_seen = False
    def consume(item: dict, assigned: list[str]):
        nonlocal failure_seen
        before = len(failures)
        diag_before = len(diagnostics)
        report = item.get("report")
        problems = validate_worker_report(report, assigned)
        for key in ("missing", "duplicate", "unknown", "malformed", "mismatch"):
            for value in problems[key]:
                failures.append(f"{value} ({key})")
        if item.get("timed_out"):
            failures.append(f"{item.get('module', '<worker>')} (timeout)")
        if item.get("returncode") != 0:
            failures.append(f"{item.get('module', '<worker>')} (exit {item.get('returncode')})")
        if item.get("timed_out") or item.get("returncode") not in (0, None):
            diagnostics.append(f"{item.get('module', '<worker>')} stdout:\n{item.get('stdout', '')}\n"
                               f"stderr:\n{item.get('stderr', '')}\ntermination: {item.get('termination', [])}")
        if isinstance(report, dict) and report.get("ok") is False:
            failures.append(f"{item.get('module', '<worker>')} (worker reported failure)")
        if report is None:
            failures.extend(f"{test_id} (missing worker report)" for test_id in assigned)
        elif isinstance(report, dict) and isinstance(report.get("results"), list):
            for result in report["results"]:
                if not isinstance(result, dict) or "id" not in result:
                    continue
                test_id = str(result["id"])
                if test_id in all_records:
                    failures.append(f"{test_id} (duplicate across workers)")
                all_records[test_id] = result
                if result.get("status") in {"failure", "error"}:
                    failures.append(test_id)
                    diagnostics.append(f"{test_id} output:\n{result.get('output', '')}")
                elif result.get("status") not in {"success", "skipped"}:
                    failures.append(f"{test_id} (invalid result status)")
        if len(failures) > before:
            failure_seen = True
            if len(diagnostics) == diag_before:
                diagnostics.append(f"{item.get('module', '<worker>')} stdout:\n{item.get('stdout', '')}\n"
                                   f"stderr:\n{item.get('stderr', '')}")
    if not test_ids:
        print("Parallel test run failed: discovery returned zero tests.")
        return 1
    with tempfile.TemporaryDirectory(prefix="orch-tests-", ignore_cleanup_errors=True) as temporary:
        work_dir = Path(temporary)
        index = 0
        for test_id in exclusive:
            if failure_seen:
                unrun.append(test_id)
                continue
            try:
                item = _start_worker([test_id], f"exclusive:{test_id}", work_dir, index)
            except OSError as exc:
                failures.append(f"{test_id} (worker start: {exc})")
                diagnostics.append(f"{test_id} worker start failed: {exc}")
                failure_seen = True
                continue
            index += 1
            consume(_finish_worker(item, watchdog_timeout), [test_id])
        groups = _module_groups(parallel_ids)
        pending = list(groups)
        active: dict[str, dict] = {}
        while pending or active:
            while not failure_seen and pending and len(active) < workers:
                module, ids = pending.pop(0)
                try:
                    active[module] = _start_worker(ids, module, work_dir, index)
                except OSError as exc:
                    failures.append(f"{module} (worker start: {exc})")
                    diagnostics.append(f"{module} worker start failed: {exc}")
                    unrun.extend(ids)
                    failure_seen = True
                    break
                index += 1
            if not active:
                break
            finished = []
            for module, item in active.items():
                process = item["process"]
                if process.poll() is not None or time.monotonic() - item["started"] >= watchdog_timeout:
                    finished.append(module)
            if not finished:
                time.sleep(0.05)
                continue
            for module in finished:
                item = active.pop(module)
                consume(_finish_worker(item, watchdog_timeout), item["test_ids"])
        for _module, ids in pending:
            unrun.extend(ids)
    expected = set(test_ids)
    actual = set(all_records)
    missing = sorted(expected - actual - set(unrun))
    if missing:
        failures.extend(f"{test_id} (missing final result)" for test_id in missing)
    if len(all_records) != len(actual):
        failures.append("duplicate final result IDs")
    if failures:
        print("Parallel test run failed.")
        print("Failed items:")
        for item in sorted(set(failures)):
            print(f"  {item}")
        if unrun:
            print("Unrun items:")
            for item in sorted(set(unrun)):
                print(f"  {item}")
        if diagnostics:
            print("Diagnostics:")
            for detail in diagnostics:
                print(_clip(detail))
        return 1
    if actual != expected:
        print("Parallel test run failed: result ID set does not match discovery.")
        return 1
    print(f"Parallel test run passed: {len(test_ids)} tests, {workers} workers.")
    return 0
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=worker_count, default=DEFAULT_WORKERS)
    parser.add_argument("--tests", nargs="+", help="test IDs or module/class prefixes to run")
    parser.add_argument("selectors", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--assignment", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--result", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--tmp-dir", type=Path, help=argparse.SUPPRESS)
    return parser
def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = _parser().parse_args(argv)
    if args.worker:
        if not args.assignment or not args.result or not args.tmp_dir:
            print("worker arguments are incomplete", file=sys.stderr)
            return 2
        return worker_main(args.assignment, args.result, args.tmp_dir)
    selectors = list(args.tests or []) + list(args.selectors or [])
    try:
        discovered = discover_test_ids()
    except Exception as exc:
        print(f"test discovery failed: {exc}", file=sys.stderr)
        return 1
    missing_exclusive = sorted(EXCLUSIVE_TEST_IDS - set(discovered))
    if missing_exclusive:
        print("exclusive test IDs missing from discovery:", file=sys.stderr)
        print("\n".join(missing_exclusive), file=sys.stderr)
        return 1
    selected = select_test_ids(discovered, selectors)
    if selectors and not selected:
        print("no tests matched the requested selectors", file=sys.stderr)
        return 2
    if not selectors and not selected:
        print("test discovery returned zero tests", file=sys.stderr)
        return 1
    return run_plan(selected, workers=args.workers)
if __name__ == "__main__":
    raise SystemExit(main())
