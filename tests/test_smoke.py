import json
import subprocess
import time
import tomllib
import unittest
from pathlib import Path

from helpers import (
    ORCH_CMD, ROOT, orch_json, run_orch, temp_dir, wait_dead, write_cmd_hang_agent,
    write_config, write_file,
)


class SmokeTest(unittest.TestCase):
    def test_version_via_real_entry(self):
        proc = subprocess.run(
            [str(ORCH_CMD), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "orch 0.2.0")

    def test_home_defaults_created_and_not_overwritten(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            data, _ = orch_json(home, ["agent", "list"])
            self.assertTrue(data["ok"])
            for sub in ("agents", "advisors", "models", "datasets", "runs", "worktrees"):
                self.assertTrue((home / sub).is_dir(), sub)
            self.assertTrue((home / "state.db").is_file())
            config_path = home / "config.toml"
            self.assertTrue(config_path.is_file())
            cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["limits"]["global"], 3)
            self.assertEqual(cfg["timeouts"]["task_sec"], 1800)
            self.assertEqual(cfg["advisor"]["provider"], "rule")
            self.assertEqual(cfg["advisor"]["mode"], "shadow")
            self.assertEqual(cfg["advisor"]["active_fields"], ["timeout_hint_sec"])
            self.assertEqual(cfg["folders"]["readonly_mode"], "copy")
            self.assertEqual(cfg["cli"]["preview_chars"], 6000)
            agent_files = sorted(p.name for p in (home / "agents").glob("*.toml"))
            self.assertEqual(agent_files, ["mock.toml"])
            ids = [a["id"] for a in data["agents"]]
            self.assertEqual(ids, ["mock"])
            caps = {a["id"]: a["capabilities"] for a in data["agents"]}
            self.assertIn("exec_json", caps["mock"])
            self.assertEqual(data["agents"][0]["source"], "builtin")
            mock_cfg = home / "agents" / "mock.toml"
            mock_cfg_data = tomllib.loads(mock_cfg.read_text(encoding="utf-8"))
            self.assertEqual(mock_cfg_data["env_allowlist"], [])
            # 真实 agent 配置从 examples 复制，不在首次运行时自动生成
            codex_example = ROOT / "examples" / "agents" / "codex.toml"
            codex_dst = home / "agents" / "codex.toml"
            codex_dst.write_text(codex_example.read_text(encoding="utf-8"), encoding="utf-8")
            listed, _ = orch_json(home, ["agent", "list"])
            by_id = {a["id"]: a for a in listed["agents"]}
            self.assertEqual(set(by_id), {"codex", "mock"})
            self.assertEqual(by_id["codex"]["source"], "builtin")
            self.assertIn("full_access", by_id["codex"]["capabilities"])
            codex_cfg = tomllib.loads(codex_dst.read_text(encoding="utf-8"))
            self.assertIn("DEEPSEEK_API_KEY", codex_cfg["env_allowlist"])
            self.assertIn("OPENAI_API_KEY", codex_cfg["env_allowlist"])
            # custom edits must survive later commands
            config_path.write_text(config_path.read_text(encoding="utf-8") + "\n# keep-me\n", encoding="utf-8")
            mock_cfg.write_text(mock_cfg.read_text(encoding="utf-8") + "# keep-agent\n", encoding="utf-8")
            missing_cmd = str(Path(tmp) / "missing-codex.exe")
            orch_json(home, ["agent", "list"], extra_env={"ORCH_CODEX_CMD": missing_cmd})
            orch_json(home, ["doctor"], extra_env={"ORCH_CODEX_CMD": missing_cmd})
            self.assertIn("# keep-me", config_path.read_text(encoding="utf-8"))
            self.assertIn("# keep-agent", mock_cfg.read_text(encoding="utf-8"))

    def test_doctor_and_agent_probe_smoke(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            data, proc = orch_json(home, ["doctor"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(data["ok"])
            for key in ("python", "home_writable", "sqlite", "git", "config", "agent_configs"):
                self.assertTrue(data["checks"][key]["ok"], key)
            agent_ids = {a["id"] for a in data["agents"]}
            self.assertEqual(agent_ids, {"mock"})
            for agent in data["agents"]:
                self.assertEqual(
                    set(agent.keys()), {"id", "enabled", "available", "version", "error"},
                )
            self.assertEqual(data["advisor"]["provider"], "rule")
            self.assertEqual(data["advisor"]["mode"], "shadow")
            self.assertIn("fallback_count", data["advisor"])

            # 复制 codex 示例后应能发现，且缺失命令时给出 hint
            codex_dst = home / "agents" / "codex.toml"
            codex_dst.write_text(
                (ROOT / "examples" / "agents" / "codex.toml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            missing_cmd = str(Path(tmp) / "no-such-codex.exe")
            listed, _ = orch_json(
                home, ["agent", "list"], extra_env={"ORCH_CODEX_CMD": missing_cmd},
            )
            by_id = {a["id"]: a for a in listed["agents"]}
            self.assertEqual(by_id["codex"]["command"], missing_cmd)
            self.assertEqual(by_id["codex"]["source"], "builtin")
            probe_missing, proc = orch_json(
                home, ["agent", "probe", "codex"],
                extra_env={"ORCH_CODEX_CMD": missing_cmd}, expect_ok=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(probe_missing["available"])
            self.assertIn("ORCH_CODEX_CMD", probe_missing["hint"])
            self.assertIn("codex.toml", probe_missing["hint"])
            doctor2, proc2 = orch_json(
                home, ["doctor"], extra_env={"ORCH_CODEX_CMD": missing_cmd},
            )
            self.assertEqual(proc2.returncode, 0)
            self.assertTrue(doctor2["ok"])
            codex_entry = {a["id"]: a for a in doctor2["agents"]}["codex"]
            self.assertFalse(codex_entry["available"])
            self.assertIn("ORCH_CODEX_CMD", codex_entry["hint"])

            probe, proc = orch_json(home, ["agent", "probe", "mock"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(probe["available"])
            self.assertEqual(probe["version"], "0.1.0")
            self.assertEqual(probe["id"], "mock")
            self.assertNotIn("hint", probe)

            bad, proc = orch_json(home, ["agent", "probe", "nope"], expect_ok=False)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"]["code"], "not_found")

            smoke, proc = orch_json(home, ["agent", "smoke", "mock"], timeout=60)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(smoke["ok"])
            self.assertEqual(smoke["exit_code"], 0)
            self.assertTrue(smoke["final_message"])
            self.assertTrue(smoke["session_id"])
            self.assertTrue(any((home / "runs").glob("_smoke_mock_*")))
            # smoke must not create project/task rows
            from helpers import query_rows
            self.assertEqual(query_rows(home, "SELECT COUNT(*) AS c FROM tasks")[0]["c"], 0)
            self.assertEqual(query_rows(home, "SELECT COUNT(*) AS c FROM projects")[0]["c"], 0)

    def test_smoke_timeout_kills_cmd_subtree(self):
        from orch.agent_ops import agent_smoke
        from orch.config import load_config
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            orch_json(home, ["agent", "list"])
            cmd, pid_file, marker = write_cmd_hang_agent(tmp_path, "smokehang")
            write_file(
                home / "agents" / "codex.toml",
                "id = \"codex\"\nkind = \"codex\"\nenabled = true\n"
                f"command = {json.dumps(str(cmd))}\n"
                "capabilities = [\"exec_json\", \"resume\", \"read_only\", \"workspace_write\"]\n",
            )
            start = time.monotonic()
            result = agent_smoke(load_config(home), home, "codex", timeout_sec=3)
            self.assertLess(time.monotonic() - start, 10)
            self.assertTrue(result["timed_out"], result)
            self.assertFalse(result["ok"])
            self.assertTrue(pid_file.is_file())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            wait_dead(child_pid, timeout=3)
            self.assertFalse(marker.exists())
            meta_path = Path(result["artifacts_dir"]) / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertTrue(meta["timed_out"])

    def test_partial_config_override_merges_defaults(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            write_config(home, "[cli]\npreview_chars = 25\n")
            data, _ = orch_json(home, ["doctor"])
            self.assertTrue(data["checks"]["config"]["ok"])
            doctor_proc = run_orch(home, ["advisor", "status"])
            self.assertEqual(doctor_proc.returncode, 0)
            status, _ = orch_json(home, ["advisor", "status"])
            self.assertEqual(status["config"]["mode"], "shadow")


if __name__ == "__main__":
    unittest.main()
