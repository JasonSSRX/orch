from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time


FAKE = r'''import json, os, sys
from pathlib import Path
args = [x for x in sys.argv[1:] if x != "--json"]
key = " ".join(args)
log = os.environ.get("FAKE_ORCH_LOG")
if log:
    with Path(log).open("a", encoding="utf-8") as stream:
        stream.write(key + "\n")
data = json.loads(Path(os.environ["FAKE_ORCH_DATA"]).read_text(encoding="utf-8"))
value = data.get(key)
if value is None:
    for candidate, candidate_value in data.items():
        if key.startswith(candidate + " "):
            value = candidate_value
            break
if value is None:
    print(json.dumps({"ok": False, "error": "missing response"}))
    raise SystemExit(1)
print(json.dumps(value, ensure_ascii=False))
'''


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    temp = Path(tempfile.mkdtemp(prefix="orch-flow-e2e-"))
    exit_code = 1
    try:
        repo = temp / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "e2e@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "E2E"], check=True)
        (repo / ".keep").write_text("e2e\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", ".keep"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
        base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
        subprocess.run(["git", "-C", str(repo), "branch", "-M", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "-qb", "feature"], check=True)
        (repo / ".keep").write_text("feature\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "commit", "-qam", "feature"], check=True)
        target = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
        subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True)
        reports = temp / "reports"
        reports.mkdir()
        review_report = reports / "review_result_t1_e2e.md"
        review_report.write_text("REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: e2e\nREVIEW_BLOCKERS: 无\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
        (reports / "review_meta_t1_e2e.json").write_text(json.dumps({
            "version": 1, "task_id": "t1", "review_task_id": "r1", "target_commit": target,
            "target_branch": "feature", "base_ref": base, "verdict": "PASS", "summary": "e2e",
            "blockers": "无", "report_path": str(review_report), "reviewed_at": "e2e", "prompt_path": "prompt.md",
        }), encoding="utf-8")
        fake_py = temp / "fake.py"
        fake_py.write_text(FAKE, encoding="utf-8")
        prompt = temp / "dispatch-prompt.md"
        prompt.write_text("e2e dispatch prompt\n", encoding="utf-8")
        orch_home = temp / "orch-home"
        orch_home.mkdir()
        (orch_home / "config.toml").write_text("[limits]\nglobal = 5\ncodex = 2\n", encoding="utf-8")
        data = temp / "responses.json"
        fake_log = temp / "fake-orch.log"
        data.write_text(json.dumps({
            "task status t1": {"ok": True, "task": {"project_id": "p1", "status": "done", "base_commit": base, "branch": "feature", "worktree_path": str(repo)}},
            "task status tfail": {"ok": True, "task": {"project_id": "p1", "status": "failed", "base_commit": base, "branch": "feature", "worktree_path": str(repo)}},
            "task status tgroup": {"ok": True, "task": {"project_id": "p1", "kind": "group", "status": "needs_integration", "branch": "feature", "base_commit": base, "worktree_path": str(repo), "worktree_cleaned": 0}},
            "task result t1": {"ok": True, "result": {"project_id": "p1", "changed_files": [".keep"], "diff_stat": ".keep | 2"}},
            "task result tfail": {"ok": True, "result": {"changed_files": []}},
            "task result tgroup": {"ok": True, "result": {"kind": "group", "changed_files": [".keep"], "input_fingerprint": "fp"}},
            "project list": {"ok": True, "projects": [{"id": "p1", "path": str(repo), "base_ref": "main", "verify_cmd": "Write-Output gate-pass"}]},
            "task list --status running": {"ok": True, "tasks": []},
            "task list --status queued": {"ok": True, "tasks": []},
            "task submit --project p1 --title 独立只读审查 t1 --agent opencode --task-type review --permission read-only --base-ref feature --timeout 600 --prompt-file": {"ok": True, "task": {"task_id": "r1"}},
            "agent list": {"ok": True, "agents": [{"id": "codex", "enabled": True, "capabilities": ["workspace_write", "read_only"]}]},
            "agent probe codex": {"ok": True, "id": "codex", "available": True, "error": None},
            "task submit --project p1 --title dispatch auto --agent codex --task-type edit --permission workspace-write --prompt-file": {"ok": True, "task": {"task_id": "d-auto"}},
            "task submit --project p1 --title dispatch explicit --agent claude --task-type review --permission workspace-write --prompt-file": {"ok": True, "task": {"task_id": "d-explicit"}},
        }, ensure_ascii=False), encoding="utf-8")
        if os.name == "nt":
            orch = temp / "fake.cmd"
            orch.write_text(f'@echo off\n"{sys.executable}" "{fake_py}" %*\n', encoding="utf-8")
        else:
            orch = temp / "fake"
            orch.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            orch.chmod(0o755)
        env = os.environ.copy()
        for name in ("ORCH_FLOW_ROUTING", "ORCH_FLOW_ACCEPT_DIR", "ORCH_FLOW_DIR"):
            env.pop(name, None)
        env.update(ORCH_CMD=str(orch), FAKE_ORCH_DATA=str(data), FAKE_ORCH_LOG=str(fake_log), ORCH_FLOW_DIR=str(temp / "reports"), ORCH_HOME=str(orch_home), ORCH_PYTHON=sys.executable)
        entry = root / "bin" / "orch-flow.cmd"
        if os.name == "nt":
            def invoke(*args, invoke_env=None):
                return subprocess.run([str(entry), *args], env=invoke_env or env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        else:
            def invoke(*args, invoke_env=None):
                return subprocess.run([sys.executable, "-m", "orch_flow", *args], cwd=root, env=invoke_env or env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        help_run = invoke("--help")
        default_env = env.copy()
        default_env.pop("ORCH_PYTHON", None)
        default_help_run = invoke("--help", invoke_env=default_env)
        pre_run = invoke("precheck", "t1", "--no-scope-check", "--json")
        review_run = invoke("review", "t1", "--no-wait", "--json")
        invalid_run = invoke("precheck", "t1", "--no-gate")
        failed_precheck_run = invoke("precheck", "tfail", "--allow", ".keep", "--no-gate", "--json")
        group_reject_run = invoke("precheck", "tgroup", "--allow", ".keep", "--no-gate", "--json")
        dispatch_dry_run = invoke("dispatch", "--project", "p1", "--title", "dispatch dry", "--permission", "workspace-write", "--prompt-file", str(prompt), "--dry-run", "--json")
        dispatch_auto_run = invoke("dispatch", "--project", "p1", "--title", "dispatch auto", "--permission", "workspace-write", "--prompt-file", str(prompt), "--json")
        explicit_log_offset = len(fake_log.read_text(encoding="utf-8").splitlines())
        dispatch_explicit_run = invoke("dispatch", "--project", "p1", "--title", "dispatch explicit", "--permission", "workspace-write", "--prompt-file", str(prompt), "--kind", "review", "--agent", "claude", "--routing-file", str(temp / "missing-routing.toml"), "--json")
        explicit_log_end = len(fake_log.read_text(encoding="utf-8").splitlines())
        pre_payload = json.loads(pre_run.stdout) if pre_run.returncode == 0 else {}
        land_dry_run = invoke("land", "t1", "--allow", ".keep", "--precheck-report", pre_payload.get("report_path", "missing.json"), "--json")
        land_apply_run = invoke("land", "t1", "--allow", ".keep", "--precheck-report", pre_payload.get("report_path", "missing.json"), "--apply", "--json")
        if (help_run.returncode != 0 or default_help_run.returncode != 0 or pre_run.returncode != 0
                or review_run.returncode != 0 or invalid_run.returncode != 2 or failed_precheck_run.returncode != 1 or group_reject_run.returncode != 1
                or dispatch_dry_run.returncode != 0 or dispatch_auto_run.returncode != 0 or dispatch_explicit_run.returncode != 0
                or land_dry_run.returncode != 0 or land_apply_run.returncode != 0):
            print(f"exit codes: help={help_run.returncode} default_help={default_help_run.returncode} precheck={pre_run.returncode} review={review_run.returncode} invalid={invalid_run.returncode} failed_precheck={failed_precheck_run.returncode} dispatch_dry={dispatch_dry_run.returncode} dispatch_auto={dispatch_auto_run.returncode} dispatch_explicit={dispatch_explicit_run.returncode} land_dry={land_dry_run.returncode} land_apply={land_apply_run.returncode}")
            print(help_run.stdout + help_run.stderr + default_help_run.stdout + default_help_run.stderr + pre_run.stdout + pre_run.stderr + review_run.stdout + review_run.stderr + invalid_run.stdout + invalid_run.stderr + failed_precheck_run.stdout + failed_precheck_run.stderr + dispatch_dry_run.stdout + dispatch_dry_run.stderr + dispatch_auto_run.stdout + dispatch_auto_run.stderr + dispatch_explicit_run.stdout + dispatch_explicit_run.stderr + land_dry_run.stdout + land_dry_run.stderr + land_apply_run.stdout + land_apply_run.stderr)
        else:
            json.loads(review_run.stdout)
            dry_payload = json.loads(dispatch_dry_run.stdout)
            auto_payload = json.loads(dispatch_auto_run.stdout)
            explicit_payload = json.loads(dispatch_explicit_run.stdout)
            land_payload = json.loads(land_dry_run.stdout)
            apply_payload = json.loads(land_apply_run.stdout)
            group_payload = json.loads(group_reject_run.stdout)
            worktrees = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
            clean_status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
            final_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
            dry_attempts = dry_payload.get("attempts") or []
            dry_selected = dry_payload["capacity"]["selected"]
            explicit_records = fake_log.read_text(encoding="utf-8").splitlines()[explicit_log_offset:explicit_log_end]
            explicit_submits = [line for line in explicit_records if line.startswith("task submit --project p1 --title dispatch explicit ")]
            gate_logs = list((temp / "reports").glob("*_gate.log"))
            maingate_logs = list((temp / "reports").glob("*_maingate.log"))
            if (dry_payload["dry_run"] and dry_payload["task_id"] is None
                    and dry_payload["capacity_policy"] == "least_pressure"
                    and dry_selected == {"agent": "codex", "route_index": 0, "running": 0, "queued": 0, "limit": 2, "free_slots": 2, "full": False, "pressure": 0}
                    and dry_attempts and dry_attempts[0]["decision"] == "selected"
                    and dry_attempts[0]["reason"] == "selected_least_pressure"
                    and dry_attempts[0]["capacity"] == {"running": 0, "queued": 0, "limit": 2, "free_slots": 2, "full": False, "pressure": 0}
                    and auto_payload["task_id"] == "d-auto"
                    and explicit_payload["task_id"] == "d-explicit" and explicit_payload["agent"] == "claude"
                    and explicit_payload["routing_source"] == "explicit" and explicit_payload["capacity_policy"] == "bypass"
                    and len(explicit_submits) == 1
                    and len(explicit_records) == 1
                    and not any("task list --status running" in line or "task list --status queued" in line or line.startswith("agent list") or line.startswith("agent probe ") for line in explicit_records)
                    and land_payload["dry_run"]
                    and land_payload["would_merge"] and not land_payload["applied"]
                    and apply_payload["applied"] and apply_payload["main_gate"]["reused"]
                    and apply_payload["checks"]["main_gate_reused"] and final_head == target
                    and len(gate_logs) == 1 and not maingate_logs
                    and "orch-gate-" not in worktrees and not clean_status and any(item.get("check") == "group_not_verified" for item in group_payload.get("failures", []))):
                exit_code = 0
            else:
                print("orch-flow payload mismatch")
                print(dispatch_dry_run.stdout + dispatch_auto_run.stdout + dispatch_explicit_run.stdout + land_dry_run.stdout + land_apply_run.stdout)
    finally:
        cleanup_error = None

        def remove_readonly(function, path, error):
            try:
                os.chmod(path, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
                function(path)
            except OSError:
                raise error[1]

        for attempt in range(5):
            try:
                shutil.rmtree(temp, onerror=remove_readonly)
                cleanup_error = None
                break
            except FileNotFoundError:
                cleanup_error = None
                break
            except OSError as exc:
                cleanup_error = exc
                if attempt < 4:
                    time.sleep(0.1)
        if cleanup_error is not None:
            print(f"无法清理 E2E 临时目录 {temp}: {cleanup_error}", file=sys.stderr)
            exit_code = 1
    if exit_code == 0:
        print("orch-flow E2E PASSED")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
