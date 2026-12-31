import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from e2e_support import (
    FAKE_SECRET, ORCH_CMD, PROMPT_MARKER, TERMINAL,
    fail, read_package_version, run_orch, run_raw, wait_task, write_prompt,
)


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

        cfg_path = home / "config.toml"
        cfg_text = cfg_path.read_text(encoding="utf-8")
        if cfg_text.count("exclude = []") != 1:
            fail("default config.toml must contain exactly one exclude = []")
        cfg_path.write_text(
            cfg_text.replace("exclude = []", 'exclude = ["ignored/", "*.log"]'),
            encoding="utf-8", newline="\n",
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

        empty_proj, _ = run_orch(home, [
            "project", "create", "--parent", str(tmp), "--name", "e2eempty",
            "--kind", "folder",
        ])
        empty_id = empty_proj["project"]["id"]
        updated_proj, _ = run_orch(home, [
            "project", "update", empty_id, "--name", "e2eempty2",
            "--setup-cmd", "echo setup", "--verify-cmd", "echo verify",
            "--default-agent", "mock",
        ])
        if (updated_proj["name"] != "e2eempty2"
                or updated_proj["default_agent"] != "mock"
                or updated_proj["project"]["setup_cmd"] != "echo setup"
                or updated_proj["project"]["verify_cmd"] != "echo verify"):
            fail(f"project update mismatch: {updated_proj}")
        removed_proj, _ = run_orch(home, ["project", "remove", empty_id])
        if not removed_proj["removed"] or removed_proj["name"] != "e2eempty2":
            fail(f"project remove mismatch: {removed_proj}")
        print("e2e: project update/remove ok")

        retry_prompt = write_prompt(
            tmp, "retry_fail.md",
            "MOCK_WRITE retry1.txt first\nMOCK_EXIT 1\nMOCK_FINAL E2E_RETRY_FAIL\n",
        )
        retry_submit, _ = run_orch(home, [
            "task", "submit", "--project", project["id"], "--title", "e2e retry",
            "--agent", "mock", "--prompt-file", str(retry_prompt),
        ])
        retry_id = retry_submit["task_id"]
        tracked.append(retry_id)
        failed_wait, _ = run_orch(home, [
            "task", "wait", retry_id, "--timeout", "30s",
        ])
        if failed_wait["status"] != "failed" or failed_wait["error_code"] != "agent_exit_1":
            fail(f"retry initial failure unexpected: {failed_wait}")
        old_session = failed_wait["agent_session_id"]
        retry_prompt2 = write_prompt(
            tmp, "retry_ok.md",
            "MOCK_WRITE retry2.txt second\nMOCK_FINAL E2E_RETRY_OK\n",
        )
        retried, _ = run_orch(home, [
            "task", "retry", retry_id, "--prompt-file", str(retry_prompt2),
            "--timeout", "2m",
        ])
        if retried["status"] != "queued" or retried["turn_no"] != 2:
            fail(f"retry response unexpected: {retried}")
        retry_waited, _ = run_orch(home, [
            "task", "wait", retry_id, "--timeout", "30s",
        ])
        if retry_waited["status"] != "done" or "E2E_RETRY_OK" not in retry_waited["final_message"]:
            fail(f"retry did not succeed: {retry_waited}")
        watched = run_raw(home, ["task", "watch", retry_id, "--json", "--terminal-only", "--timeout", "30s"])
        lines = watched.stdout.splitlines()
        if watched.returncode != 0 or len(lines) != 1 or not lines[0].strip():
            fail("expected one watch event", watched)
        event = json.loads(lines[0])
        if event.get("event") != "terminal" or event.get("status") != "done":
            fail("unexpected watch event", watched)
        retry_status, _ = run_orch(home, ["task", "status", retry_id])
        if (retry_status["turn_count"] != 2 or retry_status["retry_count"] != 1
                or retry_status["agent_session_id"] == old_session):
            fail(f"retry status mismatch: {retry_status}")
        logs2, _ = run_orch(home, ["task", "logs", retry_id, "--tail", "5"])
        if (logs2["turn_no"] != 2 or logs2["status"] != "done"
                or "E2E_RETRY_OK" not in logs2["result"]):
            fail(f"logs latest turn unexpected: {logs2}")
        for key in ("events", "stderr", "result", "events_truncated",
                    "stderr_truncated", "result_truncated"):
            if key not in logs2:
                fail(f"logs payload missing {key}: {logs2}")
        logs1, _ = run_orch(home, ["task", "logs", retry_id, "--turn", "1", "--tail", "5"])
        if logs1["turn_no"] != 1 or logs1["status"] != "failed":
            fail(f"logs turn 1 unexpected: {logs1}")
        print("e2e: wait/retry/logs ok")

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

        ex_proj, _ = run_orch(home, [
            "project", "create", "--parent", str(tmp), "--name", "e2eexclude",
            "--kind", "folder",
        ])
        ex_proj = ex_proj["project"]
        ex_src = Path(ex_proj["path"])
        (ex_src / "ignored").mkdir(parents=True)
        (ex_src / "keep.txt").write_text("keep\n", encoding="utf-8")
        (ex_src / "ignored" / "secret.txt").write_text("secret\n", encoding="utf-8")
        (ex_src / "debug.log").write_text("debug\n", encoding="utf-8")
        px = write_prompt(
            tmp, "pex.md",
            "MOCK_WRITE trace.log changed\nMOCK_WRITE ignored/note.txt created\n"
            "MOCK_FINAL E2E_EXCLUDE_OK\n",
        )
        ex_submit, _ = run_orch(home, [
            "task", "submit", "--project", ex_proj["id"], "--title", "e2e folder exclude",
            "--agent", "mock", "--prompt-file", str(px), "--permission", "read-only",
        ])
        ex_id = ex_submit["task_id"]
        tracked.append(ex_id)
        ex_status = wait_task(home, ex_id)
        ex_result, _ = run_orch(home, ["task", "result", ex_id, "--full"])
        if ex_status["status"] != "done" or "E2E_EXCLUDE_OK" not in ex_result["final_message"]:
            fail(f"folder exclude readonly task failed: {ex_status} {ex_result}")
        ex_snap = Path(ex_status["worktree_path"] or "")
        if not ex_snap.is_dir() or not (ex_snap / "keep.txt").is_file():
            fail(f"folder exclude snapshot missing keep.txt: {ex_status}")
        if ((ex_snap / "ignored" / "secret.txt").exists()
                or (ex_snap / "debug.log").exists()):
            fail(f"folder exclude snapshot contains excluded files: {ex_status}")
        iso_path = home / "runs" / ex_id / "isolation.json"
        try:
            iso = json.loads(iso_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            fail(f"folder exclude isolation.json unreadable: {exc}")
        if (iso.get("mode") != "copy" or iso.get("exclude") != ["ignored/", "*.log"]
                or not iso.get("baseline_hash")):
            fail(f"folder exclude isolation.json unexpected: {iso}")
        for rel, expected in (("keep.txt", "keep\n"), ("ignored/secret.txt", "secret\n"),
                              ("debug.log", "debug\n")):
            src_file = ex_src / rel
            if not src_file.is_file() or src_file.read_text(encoding="utf-8") != expected:
                fail(f"folder exclude source changed: {rel}")
        if (not (ex_snap / "trace.log").is_file()
                or not (ex_snap / "ignored" / "note.txt").is_file()):
            fail(f"folder exclude writes missing in snapshot: {ex_status}")
        if ((ex_src / "trace.log").exists()
                or (ex_src / "ignored" / "note.txt").exists()):
            fail("folder exclude task wrote excluded files into source directory")
        ex_cleanup, _ = run_orch(home, ["task", "cleanup", ex_id])
        if not ex_cleanup["cleaned"] or ex_snap.exists():
            fail(f"folder exclude cleanup failed: {ex_cleanup}")
        print("e2e: folder readonly exclude ok")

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

        cfg_file = home / "config.toml"
        original_cfg = cfg_file.read_text(encoding="utf-8")
        if "mock = 3" not in original_cfg:
            fail("default config.toml missing mock = 3")
        cfg_file.write_text(original_cfg.replace("mock = 3", "mock = 1", 1), encoding="utf-8")
        try:
            block_prompt = write_prompt(tmp, "pblock.md", "MOCK_SLEEP 5\nMOCK_FINAL BLOCK\n")
            blocker, _ = run_orch(home, [
                "task", "submit", "--project", project["id"], "--title", "e2e blocker",
                "--agent", "mock", "--prompt-file", str(block_prompt),
            ])
            blocker_id = blocker["task_id"]
            tracked.append(blocker_id)
            deadline = time.time() + 20
            while time.time() < deadline:
                bstat, _ = run_orch(home, ["task", "status", blocker_id])
                if bstat["status"] == "running":
                    break
                if bstat["status"] in TERMINAL:
                    fail(f"blocker finished early: {bstat}")
                time.sleep(0.1)
            else:
                fail("priority blocker did not reach running")
            low_prompt = write_prompt(
                tmp, "plow.md", "MOCK_SLEEP 1.5\nMOCK_FINAL PRIORITY_LOW\n",
            )
            high_prompt = write_prompt(
                tmp, "phigh.md", "MOCK_SLEEP 1.5\nMOCK_FINAL PRIORITY_HIGH\n",
            )
            low, _ = run_orch(home, [
                "task", "submit", "--project", project["id"], "--title", "e2e low",
                "--agent", "mock", "--prompt-file", str(low_prompt), "--priority", "low",
            ])
            high, _ = run_orch(home, [
                "task", "submit", "--project", project["id"], "--title", "e2e high",
                "--agent", "mock", "--prompt-file", str(high_prompt), "--priority", "high",
            ])
            low_id = low["task_id"]
            high_id = high["task_id"]
            tracked.extend([low_id, high_id])
            first_claimed = None
            low_stat = high_stat = None
            deadline = time.time() + 20
            while time.time() < deadline:
                low_stat, _ = run_orch(home, ["task", "status", low_id])
                high_stat, _ = run_orch(home, ["task", "status", high_id])
                if high_stat["status"] != "queued":
                    first_claimed = "high"
                    break
                if low_stat["status"] != "queued":
                    first_claimed = "low"
                    break
                time.sleep(0.1)
            if first_claimed != "high":
                fail(
                    f"priority order wrong: first={first_claimed} low={low_stat} high={high_stat}",
                )
            if low_stat["status"] != "queued":
                fail(f"low priority was not held back: {low_stat}")
            wait_task(home, high_id)
            wait_task(home, low_id)
            print("e2e: priority scheduling ok")
        finally:
            cfg_file.write_text(original_cfg, encoding="utf-8")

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
