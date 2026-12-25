import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

try:
    from helpers import (
        create_project, execute_sql, orch_json, query_rows, run_orch, submit,
        temp_dir, wait_task, write_config, write_file,
    )
except ImportError:
    from tests.helpers import (
        create_project, execute_sql, orch_json, query_rows, run_orch, submit,
        temp_dir, wait_task, write_config, write_file,
    )
from orch.config import load_config
from orch import db
from orch.errors import OrchError
from orch.retention import auto_prune_after_submit, prune_tasks
from orch.util import run_git


def _iso_days_ago(days):
    stamp = datetime.now(timezone.utc) - timedelta(days=days)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert_task(home, project_id, task_id, *, kind="task", status="done",
                 updated_at=None, worktree_path=None, branch=None,
                 parent_task_id=None, worktree_cleaned=0):
    stamp = updated_at or _iso_days_ago(0)
    execute_sql(
        home,
        "INSERT INTO tasks (id, project_id, parent_task_id, kind, title, agent_id,"
        " task_type, status, branch, worktree_path, worktree_cleaned, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            task_id, project_id, parent_task_id, kind, f"title {task_id}", "mock",
            "integration" if kind == "group" else "edit", status, branch,
            worktree_path, worktree_cleaned, stamp, stamp,
        ),
    )


def _make_worktree(home, project_id, task_id, content="worktree marker\n"):
    path = Path(home) / "worktrees" / project_id / task_id
    write_file(path / "marker.txt", content)
    return path


def _make_group_worktree(home, project_id, group_id):
    path = Path(home) / "worktrees" / project_id / f"integration-{group_id}"
    write_file(path / "marker.txt", "integration marker\n")
    return path


def _make_run_dir(home, task_id):
    path = Path(home) / "runs" / task_id / "turn_1" / "result.md"
    write_file(path, "kept artifact\n")
    return path


def _make_branch(project, branch):
    proc = run_git(["branch", branch], cwd=project["path"])
    if proc.returncode != 0:
        raise AssertionError(f"git branch failed: {proc.stderr}")


def _branch_names(project):
    proc = run_git(["branch", "--list"], cwd=project["path"])
    if proc.returncode != 0:
        raise AssertionError(f"git branch --list failed: {proc.stderr}")
    return proc.stdout


class RetentionConfigTest(unittest.TestCase):
    def test_defaults_template_and_validation(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            cfg = load_config(home)
            self.assertEqual(
                cfg["retention"],
                {"keep_days": 14, "keep_latest": 10, "auto_prune": True},
            )

            orch_json(home, ["agent", "list"])
            template = (home / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[retention]", template)
            self.assertIn("keep_days = 14", template)
            self.assertIn("keep_latest = 10", template)
            self.assertIn("auto_prune = true", template)

            cases = [
                ('[retention]\nkeep_days = 0\n', "retention.keep_days"),
                ('[retention]\nkeep_days = true\n', "retention.keep_days"),
                ('[retention]\nkeep_latest = -1\n', "retention.keep_latest"),
                ('[retention]\nkeep_latest = false\n', "retention.keep_latest"),
                ('[retention]\nauto_prune = "yes"\n', "retention.auto_prune"),
                ('retention = "bad"\n', "retention"),
            ]
            for text, field in cases:
                with self.subTest(field=field, text=text):
                    write_file(home / "config.toml", text)
                    with self.assertRaises(OrchError) as ctx:
                        load_config(home)
                    self.assertEqual(ctx.exception.code, "config_invalid")
                    self.assertIn(field, ctx.exception.message)

    def test_old_config_without_retention_deep_merges_defaults(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            write_file(
                home / "config.toml",
                "[limits]\nglobal = 2\n\n[cli]\npreview_chars = 1234\n",
            )
            cfg = load_config(home)
            self.assertEqual(cfg["limits"]["global"], 2)
            self.assertEqual(cfg["cli"]["preview_chars"], 1234)
            self.assertEqual(
                cfg["retention"],
                {"keep_days": 14, "keep_latest": 10, "auto_prune": True},
            )


class RetentionPruneTest(unittest.TestCase):
    def test_apply_continues_after_failures_and_redacts_messages(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[retention]\nkeep_latest = 0\n")
            project = create_project(home, tmp_path, "failures", "git")
            old = _iso_days_ago(30)
            for task_id in ("task_success", "task_false", "task_error"):
                _insert_task(
                    home, project["id"], task_id, updated_at=old,
                    worktree_path=str(tmp_path / f"wt_{task_id}"),
                )
            cfg = load_config(home)
            conn = db.connect(home)
            calls = []

            def fake_cleanup(_conn, _cfg, _home, task_id):
                calls.append(task_id)
                if task_id == "task_error":
                    raise OrchError("cleanup_failed", "boom sk-fake1234567890")
                if task_id == "task_false":
                    return {"cleaned": False, "message": "isolation=hash"}
                return {"cleaned": True}

            try:
                with mock.patch("orch.retention.cleanup_task", side_effect=fake_cleanup):
                    result = prune_tasks(
                        conn, cfg, home, apply=True, older_than="1d",
                        project_id=project["id"],
                    )
            finally:
                conn.close()
            self.assertEqual(set(calls), {"task_success", "task_false", "task_error"})
            self.assertFalse(result["dry_run"])
            self.assertEqual(result["cleaned"], ["task_success"])
            failed = {item["task_id"]: item for item in result["failed"]}
            self.assertEqual(failed["task_false"]["error_code"], "not_cleaned")
            self.assertEqual(failed["task_false"]["message"], "isolation=hash")
            self.assertEqual(failed["task_error"]["error_code"], "cleanup_failed")
            self.assertNotIn("sk-fake1234567890", failed["task_error"]["message"])
            self.assertIn("[REDACTED]", failed["task_error"]["message"])

    def test_auto_prune_returns_none_when_disabled_or_no_candidates(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[retention]\nkeep_latest = 0\n")
            create_project(home, tmp_path, "auto_empty", "git")
            cfg = load_config(home)
            conn = db.connect(home)
            try:
                self.assertIsNone(auto_prune_after_submit(conn, cfg, home))
                cfg["retention"]["auto_prune"] = False
                with mock.patch(
                    "orch.retention.prune_tasks",
                    side_effect=AssertionError("prune should not run"),
                ):
                    self.assertIsNone(auto_prune_after_submit(conn, cfg, home))
            finally:
                conn.close()

    def test_prune_dry_run_apply_and_idempotent(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[retention]\nkeep_latest = 0\n")
            project = create_project(home, tmp_path, "prune", "git")
            task_id = "task_old_dry"
            branch = f"task/{task_id}-slug"
            wt = _make_worktree(home, project["id"], task_id)
            run_file = _make_run_dir(home, task_id)
            root_file = write_file(Path(project["path"]) / "keep.txt", "keep root\n")
            _make_branch(project, branch)
            _insert_task(
                home, project["id"], task_id, updated_at=_iso_days_ago(30),
                worktree_path=str(wt), branch=branch,
            )

            dry, proc = orch_json(home, ["task", "prune"])
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["policy"], {
                "keep_days": 14, "keep_latest": 0,
                "older_than_sec": 14 * 86400, "auto_prune": True,
            })
            self.assertEqual(dry["cleaned"], [])
            self.assertEqual(dry["failed"], [])
            self.assertEqual(len(dry["candidates"]), 1)
            cand = dry["candidates"][0]
            self.assertEqual(cand["task_id"], task_id)
            self.assertEqual(cand["kind"], "task")
            self.assertEqual(cand["project_id"], project["id"])
            self.assertEqual(cand["status"], "done")
            self.assertEqual(cand["worktree_path"], str(wt))
            self.assertGreaterEqual(cand["age_sec"], 30 * 86400 - 60)
            self.assertTrue(wt.is_dir())
            self.assertTrue(run_file.is_file())
            self.assertTrue(root_file.is_file())
            self.assertEqual(
                query_rows(home, "SELECT worktree_cleaned FROM tasks WHERE id = ?", (task_id,))[0],
                {"worktree_cleaned": 0},
            )

            applied, _ = orch_json(home, ["task", "prune", "--apply"])
            self.assertFalse(applied["dry_run"])
            self.assertEqual([c["task_id"] for c in applied["candidates"]], [task_id])
            self.assertEqual(applied["cleaned"], [task_id])
            self.assertEqual(applied["failed"], [])
            self.assertFalse(wt.exists())
            self.assertTrue(run_file.is_file())
            self.assertTrue(root_file.is_file())
            self.assertIn(branch, _branch_names(project))
            self.assertEqual(
                query_rows(home, "SELECT worktree_cleaned FROM tasks WHERE id = ?", (task_id,))[0],
                {"worktree_cleaned": 1},
            )
            self.assertEqual(
                len(query_rows(home, "SELECT id FROM tasks WHERE id = ?", (task_id,))), 1,
            )

            again, _ = orch_json(home, ["task", "prune", "--apply"])
            self.assertEqual(again["candidates"], [])
            self.assertEqual(again["cleaned"], [])
            self.assertEqual(again["failed"], [])

    def test_keep_latest_protects_newest_tasks(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "keep", "git")
            rows = [
                ("task_keep_oldest", 40),
                ("task_keep_middle", 30),
                ("task_keep_newest", 20),
            ]
            worktrees = {}
            for task_id, days in rows:
                wt = _make_worktree(home, project["id"], task_id)
                worktrees[task_id] = wt
                _insert_task(
                    home, project["id"], task_id, updated_at=_iso_days_ago(days),
                    worktree_path=str(wt),
                )

            dry, _ = orch_json(home, ["task", "prune", "--keep-latest", "2"])
            self.assertEqual([c["task_id"] for c in dry["candidates"]], ["task_keep_oldest"])
            self.assertEqual(dry["policy"]["keep_latest"], 2)
            self.assertTrue(all(path.is_dir() for path in worktrees.values()))

            applied, _ = orch_json(
                home, ["task", "prune", "--keep-latest", "2", "--apply"],
            )
            self.assertEqual(applied["cleaned"], ["task_keep_oldest"])
            self.assertFalse(worktrees["task_keep_oldest"].exists())
            self.assertTrue(worktrees["task_keep_middle"].is_dir())
            self.assertTrue(worktrees["task_keep_newest"].is_dir())
            states = {
                row["id"]: row["worktree_cleaned"]
                for row in query_rows(home, "SELECT id, worktree_cleaned FROM tasks")
            }
            self.assertEqual(states, {
                "task_keep_oldest": 1,
                "task_keep_middle": 0,
                "task_keep_newest": 0,
            })

    def test_active_and_unresolved_excluded_groups_included(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[retention]\nkeep_latest = 0\n")
            project = create_project(home, tmp_path, "active", "git")
            old = _iso_days_ago(30)

            for task_id, status in (("task_queued", "queued"), ("task_running", "running")):
                wt = _make_worktree(home, project["id"], task_id)
                _insert_task(
                    home, project["id"], task_id, status=status, updated_at=old,
                    worktree_path=str(wt),
                )

            active_groups = (
                ("group_open", "open"),
                ("group_needs", "needs_integration"),
                ("group_integrating", "integrating"),
            )
            for group_id, status in active_groups:
                wt = _make_group_worktree(home, project["id"], group_id)
                _insert_task(
                    home, project["id"], group_id, kind="group", status=status,
                    updated_at=old, worktree_path=str(wt),
                )
                child_id = f"task_child_{group_id}"
                child_wt = _make_worktree(home, project["id"], child_id)
                _insert_task(
                    home, project["id"], child_id, updated_at=old,
                    worktree_path=str(child_wt), parent_task_id=group_id,
                )

            verified_wt = _make_group_worktree(home, project["id"], "group_verified")
            _insert_task(
                home, project["id"], "group_verified", kind="group",
                status="verified", updated_at=old, worktree_path=None,
                branch="integration/group_verified",
            )
            failed_wt = _make_group_worktree(home, project["id"], "group_failed")
            _insert_task(
                home, project["id"], "group_failed", kind="group",
                status="failed", updated_at=old, worktree_path="",
                branch="integration/group_failed",
            )

            dry, _ = orch_json(home, ["task", "prune"])
            candidate_ids = {item["task_id"] for item in dry["candidates"]}
            self.assertEqual(candidate_ids, {"group_verified", "group_failed"})
            self.assertTrue(verified_wt.is_dir())
            self.assertTrue(failed_wt.is_dir())

            applied, _ = orch_json(home, ["task", "prune", "--apply"])
            self.assertEqual(set(applied["cleaned"]), {"group_verified", "group_failed"})
            self.assertEqual(applied["failed"], [])
            self.assertFalse(verified_wt.exists())
            self.assertFalse(failed_wt.exists())
            for group_id, _ in active_groups:
                self.assertTrue(
                    (home / "worktrees" / project["id"] / f"integration-{group_id}").is_dir()
                )
                self.assertTrue(
                    (home / "worktrees" / project["id"] / f"task_child_{group_id}").is_dir()
                )
            for task_id in ("task_queued", "task_running"):
                self.assertTrue((home / "worktrees" / project["id"] / task_id).is_dir())
            states = {
                row["id"]: row["worktree_cleaned"]
                for row in query_rows(home, "SELECT id, worktree_cleaned FROM tasks")
            }
            self.assertEqual(states["group_verified"], 1)
            self.assertEqual(states["group_failed"], 1)
            for group_id, _ in active_groups:
                self.assertEqual(states[group_id], 0)
                self.assertEqual(states[f"task_child_{group_id}"], 0)
            self.assertEqual(states["task_queued"], 0)
            self.assertEqual(states["task_running"], 0)

    def test_cli_overrides_project_filter_and_invalid_arguments(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            write_config(home, "[retention]\nkeep_latest = 0\n")
            project_a = create_project(home, tmp_path, "proj_a", "git")
            project_b = create_project(home, tmp_path, "proj_b", "git")
            wt_a_old = _make_worktree(home, project_a["id"], "task_a_30d")
            wt_a_new = _make_worktree(home, project_a["id"], "task_a_2d")
            wt_b_old = _make_worktree(home, project_b["id"], "task_b_30d")
            _insert_task(
                home, project_a["id"], "task_a_30d",
                updated_at=_iso_days_ago(30), worktree_path=str(wt_a_old),
            )
            _insert_task(
                home, project_a["id"], "task_a_2d",
                updated_at=_iso_days_ago(2), worktree_path=str(wt_a_new),
            )
            _insert_task(
                home, project_b["id"], "task_b_30d",
                updated_at=_iso_days_ago(30), worktree_path=str(wt_b_old),
            )

            default_a, _ = orch_json(home, ["task", "prune", "--project", project_a["id"]])
            self.assertEqual(
                [c["task_id"] for c in default_a["candidates"]], ["task_a_30d"],
            )
            override, _ = orch_json(
                home,
                ["task", "prune", "--project", project_a["id"], "--older-than", "1d"],
            )
            self.assertEqual(
                {c["task_id"] for c in override["candidates"]},
                {"task_a_30d", "task_a_2d"},
            )
            self.assertEqual(override["policy"]["older_than_sec"], 86400)
            self.assertTrue(wt_a_old.is_dir())
            self.assertTrue(wt_a_new.is_dir())
            self.assertTrue(wt_b_old.is_dir())

            for args in (
                ["task", "prune", "--older-than", "abc", "--apply"],
                ["task", "prune", "--keep-latest", "-1", "--apply"],
            ):
                with self.subTest(args=args):
                    data, proc = orch_json(home, args, expect_ok=False)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertFalse(data["ok"])
                    self.assertEqual(data["error"]["code"], "invalid_argument")
            self.assertTrue(wt_a_old.is_dir())
            self.assertTrue(wt_a_new.is_dir())
            self.assertTrue(wt_b_old.is_dir())

    def test_auto_prune_true_and_false_on_cli_submit(self):
        for auto_prune in (True, False):
            with self.subTest(auto_prune=auto_prune), temp_dir() as tmp:
                tmp_path = Path(tmp)
                home = tmp_path / "home"
                flag = "true" if auto_prune else "false"
                write_config(
                    home,
                    f"[retention]\nauto_prune = {flag}\nkeep_latest = 0\n",
                )
                project = create_project(home, tmp_path, f"auto_{flag}", "git")
                old_id = "task_old_auto"
                old_branch = "task/old-auto"
                wt = _make_worktree(home, project["id"], old_id)
                run_file = _make_run_dir(home, old_id)
                root_file = write_file(Path(project["path"]) / "keep.txt", "root file\n")
                _make_branch(project, old_branch)
                _insert_task(
                    home, project["id"], old_id, updated_at=_iso_days_ago(30),
                    worktree_path=str(wt), branch=old_branch,
                )

                prompt = write_file(tmp_path / "prompt.txt", "MOCK_FINAL AUTO_OK\n")
                resp, proc = submit(home, project["id"], "auto submit", prompt)
                self.assertEqual(proc.returncode, 0)
                old_row = query_rows(
                    home, "SELECT worktree_cleaned FROM tasks WHERE id = ?", (old_id,),
                )[0]
                if auto_prune:
                    self.assertIn("pruned", resp)
                    self.assertEqual(resp["pruned"]["cleaned"], [old_id])
                    self.assertEqual(resp["pruned"]["failed"], [])
                    self.assertFalse(wt.exists())
                    self.assertEqual(old_row["worktree_cleaned"], 1)
                else:
                    self.assertNotIn("pruned", resp)
                    self.assertNotIn("prune_error", resp)
                    self.assertTrue(wt.exists())
                    self.assertEqual(old_row["worktree_cleaned"], 0)

                status = wait_task(home, resp["task_id"])
                self.assertEqual(status["status"], "done", status)
                self.assertTrue(Path(status["worktree_path"]).is_dir())
                self.assertTrue(run_file.is_file())
                self.assertTrue(root_file.is_file())
                branches = _branch_names(project)
                self.assertIn(old_branch, branches)
                self.assertIn(resp["branch"], branches)
                self.assertEqual(
                    len(query_rows(home, "SELECT id FROM tasks WHERE id = ?", (old_id,))), 1,
                )


if __name__ == "__main__":
    unittest.main()
