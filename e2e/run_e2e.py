import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORCH_CMD = ROOT / "bin" / "orch.cmd"
FAKE_SECRET = "sk-e2e-fake-secret-1234567890"
PROMPT_MARKER = "E2E_PROMPT_BODY_MARKER"
TERMINAL = {"done", "failed", "cancelled", "timeout"}


def fail(message, proc=None):
    print(f"E2E FAILED: {message}")
    if proc is not None:
        print(f"  rc={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr!r}")
    raise SystemExit(1)


def read_package_version():
    init_path = ROOT / "orch" / "__init__.py"
    try:
        text = init_path.read_text(encoding="utf-8")
    except OSError as exc:
        fail(f"could not read package version from {init_path}: {exc}")
    match = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
    if not match or not match.group(1).strip():
        fail(f"could not parse __version__ from {init_path}")
    return match.group(1).strip()


def run_orch(home, args, timeout=120, expect_ok=True):
    env = os.environ.copy()
    for key in list(env):
        if key.upper() == "DEEPSEEK_API_KEY":
            env.pop(key, None)
    env["ORCH_HOME"] = str(home)
    env["ORCH_PYTHON"] = sys.executable
    env["DEEPSEEK_API_KEY"] = FAKE_SECRET
    proc = subprocess.run(
        [str(ORCH_CMD)] + [str(a) for a in args] + ["--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env,
    )
    if expect_ok and proc.returncode != 0:
        fail(f"command failed: {args}", proc)
    if not expect_ok and proc.returncode == 0:
        fail(f"command unexpectedly succeeded: {args}", proc)
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    if len(lines) != 1:
        fail(f"stdout is not a single JSON object for {args}", proc)
    data = json.loads(lines[0])
    if data.get("ok") is not True:
        fail(f"JSON ok is not true for {args}: {data}", proc)
    return data, proc


def run_raw(home, args, timeout=60):
    env = os.environ.copy()
    env["ORCH_HOME"] = str(home)
    env["ORCH_PYTHON"] = sys.executable
    return subprocess.run(
        [str(ORCH_CMD)] + [str(a) for a in args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env,
    )


def write_prompt(tmp, name, text):
    path = tmp / name
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def wait_task(home, task_id, timeout=45):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        data, _ = run_orch(home, ["task", "status", task_id], timeout=30)
        last = data
        if data.get("status") in TERMINAL:
            return data
        time.sleep(0.2)
    fail(f"task {task_id} did not finish: {last}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="orch_e2e_"))
    home = tmp / "home"
    tracked = []
    expected_version = read_package_version()
    try:
        proc = subprocess.run(
            [str(ORCH_CMD), "--version"], capture_output=True, text=True,
            encoding="utf-8", timeout=30,
            env={**os.environ, "ORCH_PYTHON": sys.executable},
        )
        if proc.returncode != 0 or proc.stdout.strip() != f"orch {expected_version}":
            fail(f"version check (expected orch {expected_version})", proc)
        print("e2e: version ok")

        doctor, _ = run_orch(home, ["doctor"], timeout=120)
        for key in ("python", "home_writable", "sqlite", "git", "config"):
            if not doctor["checks"][key]["ok"]:
                fail(f"doctor check failed: {key}")
        agent_ids = {a["id"] for a in doctor["agents"]}
        if agent_ids != {"mock"}:
            fail(f"unexpected agents: {agent_ids}")
        agents, _ = run_orch(home, ["agent", "list"])
        if len(agents["agents"]) != 1 or agents["agents"][0]["id"] != "mock":
            fail("agent list expected only mock")
        print("e2e: doctor/agent list ok")
        mock_cfg = home / "agents" / "mock.toml"
        mock_text = mock_cfg.read_text(encoding="utf-8")
        if "env_allowlist = []" not in mock_text:
            fail("default mock config missing empty env_allowlist")
        mock_cfg.write_text(
            mock_text.replace(
                "env_allowlist = []", 'env_allowlist = ["DEEPSEEK_API_KEY"]',
            ),
            encoding="utf-8",
        )

        project, _ = run_orch(home, [
            "project", "create", "--parent", str(tmp), "--name", "e2eproj",
            "--kind", "git", "--verify-cmd", "type g1.txt && type g2.txt",
            "--default-agent", "mock",
        ])
        project = project["project"]
        if project["base_ref"] != "main" or not (Path(project["path"]) / ".git").exists():
            fail("project create git failed")
        print("e2e: project create ok")

        p1 = write_prompt(
            tmp, "p1.md",
            f"{PROMPT_MARKER}\nMOCK_WRITE a.txt hello e2e\nMOCK_ECHO_SECRET\nMOCK_FINAL E2E_FIRST\n",
        )
        submit1, _ = run_orch(home, [
            "task", "submit", "--project", project["id"], "--title", "e2e write",
            "--agent", "mock", "--prompt-file", str(p1),
        ])
        if submit1["status"] != "queued":
            fail(f"submit status not queued: {submit1}")
        tid = submit1["task_id"]
        tracked.append(tid)
        status = wait_task(home, tid)
        if status["status"] != "done":
            fail(f"first task not done: {status}")
        result, _ = run_orch(home, ["task", "result", tid, "--full"])
        if "E2E_FIRST" not in result["final_message"]:
            fail(f"unexpected first result: {result}")
        if FAKE_SECRET in json.dumps(result, ensure_ascii=False):
            fail("secret leaked in task result")
        if "[REDACTED]" not in result["final_message"]:
            fail(f"secret not redacted: {result['final_message']}")
        if result["changed_files"] != ["a.txt"]:
            fail(f"unexpected changed files: {result['changed_files']}")
        print("e2e: submit/status/result ok")

        p2 = write_prompt(
            tmp, "p2.md",
            f"{PROMPT_MARKER}\nMOCK_WRITE b.txt second e2e\nMOCK_FINAL E2E_CONTINUE\n",
        )
        cont, _ = run_orch(home, [
            "task", "continue", tid, "--prompt-file", str(p2),
        ])
        if cont["turn_no"] != 2:
            fail(f"continue turn_no: {cont}")
        status2 = wait_task(home, tid)
        if status2["status"] != "done" or status2["turn_count"] != 2:
            fail(f"continue task not done: {status2}")
        result2, _ = run_orch(home, ["task", "result", tid, "--full"])
        if "E2E_CONTINUE" not in result2["final_message"]:
            fail(f"unexpected continue result: {result2}")
        if sorted(result2["changed_files"]) != ["a.txt", "b.txt"]:
            fail(f"continue changed files: {result2['changed_files']}")
        if result2["agent_session_id"] != result["agent_session_id"]:
            fail("continue changed session id")
        print("e2e: continue ok")

        cleanup1, _ = run_orch(home, ["task", "cleanup", tid])
        if not cleanup1["cleaned"] or Path(status2["worktree_path"]).exists():
            fail(f"cleanup failed: {cleanup1}")

        folder_proj, _ = run_orch(home, [
            "project", "create", "--parent", str(tmp), "--name", "e2efolder",
            "--kind", "folder",
        ])
        folder_proj = folder_proj["project"]
        (Path(folder_proj["path"]) / "base.txt").write_text("base\n", encoding="utf-8")
        pf = write_prompt(
            tmp, "pf.md", "MOCK_WRITE rogue.txt bad\nMOCK_FINAL FOLDER_BAD\n",
        )
        folder_submit, _ = run_orch(home, [
            "task", "submit", "--project", folder_proj["id"], "--title", "e2e folder ro",
            "--agent", "mock", "--prompt-file", str(pf), "--permission", "read-only",
        ])
        fid = folder_submit["task_id"]
        tracked.append(fid)
        folder_status = wait_task(home, fid)
        if (folder_status["status"] != "failed"
                or folder_status["error_code"] != "readonly_violation"):
            fail(f"folder readonly violation not detected: {folder_status}")
        snapshot = Path(folder_status["worktree_path"] or "")
        if not snapshot.is_dir() or not (snapshot / "rogue.txt").is_file():
            fail(f"folder snapshot missing rogue write: {folder_status}")
        if (Path(folder_proj["path"]) / "rogue.txt").exists():
            fail("folder readonly task modified source directory")
        folder_cleanup, _ = run_orch(home, ["task", "cleanup", fid])
        if not folder_cleanup["cleaned"] or snapshot.exists():
            fail(f"folder snapshot cleanup failed: {folder_cleanup}")
        print("e2e: folder readonly copy ok")

        group, _ = run_orch(home, [
            "task", "group", "--project", project["id"], "--title", "e2e parallel",
        ])
        gid = group["group_id"]
        tracked.append(gid)
        pg1 = write_prompt(tmp, "pg1.md", "MOCK_WRITE g1.txt one\nMOCK_FINAL G1\n")
        pg2 = write_prompt(tmp, "pg2.md", "MOCK_WRITE g2.txt two\nMOCK_FINAL G2\n")
        child1, _ = run_orch(home, [
            "task", "submit", "--project", project["id"], "--title", "e2e child 1",
            "--agent", "mock", "--prompt-file", str(pg1), "--parent-task", gid,
        ])
        child2, _ = run_orch(home, [
            "task", "submit", "--project", project["id"], "--title", "e2e child 2",
            "--agent", "mock", "--prompt-file", str(pg2), "--parent-task", gid,
        ])
        tracked.extend([child1["task_id"], child2["task_id"]])
        if wait_task(home, child1["task_id"])["status"] != "done":
            fail("child 1 not done")
        if wait_task(home, child2["task_id"])["status"] != "done":
            fail("child 2 not done")
        integ, _ = run_orch(home, ["task", "integrate", gid], timeout=120)
        if integ["status"] != "verified" or integ["verify_status"] != "passed":
            fail(f"integrate failed: {integ}")
        iwt = Path(integ["worktree_path"])
        if not (iwt / "g1.txt").is_file() or not (iwt / "g2.txt").is_file():
            fail("integration worktree missing merged files")
        print("e2e: group/integrate ok")

        cleanup_group, _ = run_orch(home, ["task", "cleanup", gid])
        if not cleanup_group["cleaned"] or iwt.exists():
            fail(f"group cleanup failed: {cleanup_group}")

        dec_list, _ = run_orch(home, ["advisor", "list", "--task", tid])
        attempts = [d["attempt"] for d in dec_list["decisions"]]
        if attempts != [1, 2]:
            fail(f"unexpected advisor attempts: {attempts}")
        adv_status, _ = run_orch(home, ["advisor", "status"])
        if adv_status["decisions_total"] < 4 or adv_status["config"]["mode"] != "shadow":
            fail(f"unexpected advisor status: {adv_status}")
        out_file = tmp / "advisor_export.jsonl"
        exported, _ = run_orch(home, ["advisor", "export", "--out", str(out_file)])
        if exported["rows"] < 4:
            fail(f"unexpected export rows: {exported}")
        export_text = out_file.read_text(encoding="utf-8")
        if FAKE_SECRET in export_text:
            fail("secret leaked into advisor export")
        if PROMPT_MARKER in export_text:
            fail("prompt body leaked into advisor export")
        for line in export_text.splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            for key in ("decision_id", "input", "advice", "outcome", "attempt"):
                if key not in record:
                    fail(f"export missing key {key}")
        print("e2e: advisor ok")

        text_mode = run_raw(home, ["project", "list"])
        if text_mode.returncode != 0 or "e2eproj" not in text_mode.stdout:
            fail("text mode project list failed", text_mode)

        # Clean up only normal tasks still active; terminal/group tasks rely on Job cleanup.
        for task_id in tracked:
            check, _ = run_orch(home, ["task", "status", task_id])
            if check.get("kind") == "task" and check.get("status") in ("queued", "running"):
                run_orch(home, ["task", "cancel", task_id])
        print("E2E PASSED")
        return 0
    finally:
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
