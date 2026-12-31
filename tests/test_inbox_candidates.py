import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orch.errors import OrchError
from orch.inbox_evidence import find_latest_candidate, validate_candidate
from orch.inbox_ops import collect_inbox


class CandidateMatrixTest(unittest.TestCase):
    stamp = "20261230_123456_123456_ab12cd34"

    def task(self, root, *, branch="main", task_id="task_a", project_id="p"):
        return {
            "id": task_id, "project_id": project_id, "parent_task_id": None,
            "kind": "task", "agent_id": "a", "task_type": "review",
            "permission": "workspace-write", "status": "done", "error_code": None,
            "branch": branch, "worktree_path": str(root), "worktree_cleaned": 0,
            "created_at": "1", "updated_at": "2026-12-30T11:00:00+00:00",
        }

    def pair(self, root, *, verdict="PASS", branch="main", commit=None, reviewed=None, **changes):
        root = Path(root)
        report = root / f"review_result_task_a_{self.stamp}.md"
        meta = root / f"review_meta_task_a_{self.stamp}.json"
        report.write_text(f"REVIEW_VERDICT: {verdict}\n", encoding="utf-8")
        data = {
            "task_id": "task_a", "report_path": str(report), "verdict": verdict,
            "target_commit": commit or "a" * 40, "target_branch": branch,
            "reviewed_at": reviewed or "2026-12-30T12:00:00+00:00",
        }
        data.update(changes)
        meta.write_text(json.dumps(data), encoding="utf-8")
        return report, meta

    def snapshot(self, task, project=None, turns=None):
        return {"tasks": [task], "turns": turns or [], "projects": [project or {
            "id": "p", "kind": "git", "path": task["worktree_path"],
        }]}

    def collect_one(self, root, task, project=None, turns=None):
        with patch("orch.inbox_ops.snapshot_database", return_value=self.snapshot(task, project, turns)):
            return collect_inbox(root, {"limits": {}}, reports_dir=root)["items"][0]

    def test_reports_stat_errors_are_invalid_without_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp)
            for error in (PermissionError("denied"), OSError("broken")):
                with patch.object(Path, "stat", side_effect=error):
                    pair, state, reason = find_latest_candidate(reports, "task_a")
                self.assertEqual((pair, state, reason), (None, False, "review_evidence_invalid"))

    def test_candidate_directory_and_symlink_are_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / f"review_result_task_a_{self.stamp}.md"
            meta = root / f"review_meta_task_a_{self.stamp}.json"
            report.mkdir()
            meta.mkdir()
            pair, state, reason = find_latest_candidate(root, "task_a")
            self.assertEqual((pair, state, reason), ((report, meta), True, None))
            task = self.task(root)
            item = self.collect_one(root, task)
            self.assertEqual((item["code"], item["reason"]), ("review_missing", "review_pair_incomplete"))
            shutil_path = root / "regular.md"
            shutil_path.write_text("x", encoding="utf-8")
            report.rmdir()
            meta.rmdir()
            report.write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
            meta.write_text(json.dumps({}), encoding="utf-8")
            real_lstat = Path.lstat
            def lstat(*args):
                path = args[0] if args else report
                if path == report:
                    return SimpleNamespace(st_mode=stat.S_IFLNK)
                return real_lstat(path)
            with patch.object(Path, "lstat", side_effect=lstat):
                state, reason, _ = validate_candidate(self.task(root), (report, meta), [], {"kind": "git", "path": str(root)})
            self.assertEqual((state, reason), ("missing", "review_pair_incomplete"))

    def test_both_missing_collects_reports_directory_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item = self.collect_one(root, self.task(root))
            self.assertEqual(item["reason"], "review_report_missing")
            self.assertEqual(item["evidence"], [str(root.resolve())])

    def test_metadata_validation_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = self.task(root)
            fields = ["task_id", "report_path", "verdict", "target_commit", "target_branch", "reviewed_at"]
            for field in fields:
                report, meta = self.pair(root)
                data = json.loads(meta.read_text(encoding="utf-8"))
                data.pop(field)
                meta.write_text(json.dumps(data), encoding="utf-8")
                state, reason, _ = validate_candidate(task, (report, meta), [], {"kind": "git", "path": str(root)})
                expected = "review_timestamp_invalid" if field == "reviewed_at" else "review_evidence_invalid"
                self.assertEqual((state, reason), ("missing", expected) if field == "reviewed_at" else ("invalid", expected), field)
            report, meta = self.pair(root)
            meta.write_text("{bad", encoding="utf-8")
            self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "review_evidence_invalid")
            report, meta = self.pair(root, target_branch="other")
            self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "review_evidence_invalid")
            report, meta = self.pair(root, target_commit="g" * 40)
            self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "review_evidence_invalid")
            report, meta = self.pair(root, target_commit="a" * 39)
            self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "review_evidence_invalid")
            report, meta = self.pair(root, verdict="NEEDS_CHANGES")
            data = json.loads(meta.read_text(encoding="utf-8"))
            data["verdict"] = "PASS"
            meta.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "review_evidence_invalid")

    def test_samefile_failure_and_watermarks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = self.task(root)
            report, meta = self.pair(root)
            with patch("orch.inbox_evidence.os.path.samefile", side_effect=OSError("samefile")):
                self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": str(root)})[1], "review_evidence_invalid")
            with patch("orch.inbox_evidence.subprocess.run", side_effect=[
                SimpleNamespace(returncode=0, stdout=""),
                SimpleNamespace(returncode=0, stdout="a" * 40),
            ]):
                state, reason, _ = validate_candidate(task, (report, meta), [], {"kind": "git", "path": str(root)})
            self.assertEqual((state, reason), ("ready", "review_pass_ready_for_land_preflight"))
            report, meta = self.pair(root, reviewed="2026-12-30T12:00:00+00:00")
            bad_turn = [{"task_id": "task_a", "turn_no": 1, "finished_at": "bad"}]
            self.assertEqual(validate_candidate(task, (report, meta), bad_turn, {"kind": "git", "path": root})[1], "review_timestamp_invalid")

    def test_collect_reports_pair_timestamp_and_commit_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = self.task(root)
            report = root / f"review_result_task_a_{self.stamp}.md"
            report.write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
            self.assertEqual(self.collect_one(root, task)["reason"], "review_pair_incomplete")
            report, meta = self.pair(root, reviewed="bad")
            self.assertEqual(self.collect_one(root, task)["reason"], "review_timestamp_invalid")
            report, meta = self.pair(root, commit="a" * 40)
            with patch("orch.inbox_evidence.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="b" * 40)):
                item = self.collect_one(root, task)
            self.assertEqual((item["code"], item["reason"]), ("review_stale", "review_commit_mismatch"))

    def test_pass_closure_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                ({"kind": "folder", "path": str(root)}, "main", None, "branch_tip_unverifiable"),
                ({"kind": "git", "path": str(root / "gone")}, "main", None, "branch_tip_unverifiable"),
                ({"kind": "git", "path": str(root)}, "", None, "branch_tip_unverifiable"),
                ({"kind": "git", "path": str(root)}, "-main", None, "branch_tip_unverifiable"),
            ]
            for project, branch, run_side_effect, expected in cases:
                task = self.task(root, branch=branch)
                report, meta = self.pair(root, branch=branch)
                with patch("orch.inbox_evidence.subprocess.run", side_effect=run_side_effect) as run:
                    state, reason, _ = validate_candidate(task, (report, meta), [], project)
                self.assertEqual((state, reason), ("stale", expected))
                if branch in ("", "-main"):
                    run.assert_not_called()
            task = self.task(root)
            report, meta = self.pair(root)
            for result in (SimpleNamespace(returncode=1, stdout=""), SimpleNamespace(returncode=0, stdout="bad")):
                with patch("orch.inbox_evidence.subprocess.run", return_value=result):
                    self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "branch_tip_unverifiable")
            with patch("orch.inbox_evidence.subprocess.run", side_effect=OSError("git missing")):
                self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "branch_tip_unverifiable")
            with patch("orch.inbox_evidence.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)):
                self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})[1], "branch_tip_unverifiable")

    def test_lowercase_64_hex_tip_is_ready_and_priority_is_metadata_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = self.task(root)
            report, meta = self.pair(root, commit="a" * 64)
            with patch("orch.inbox_evidence.subprocess.run", side_effect=[
                SimpleNamespace(returncode=0, stdout=""),
                SimpleNamespace(returncode=0, stdout="A" * 64),
            ]) as git_run:
                self.assertEqual(validate_candidate(task, (report, meta), [], {"kind": "git", "path": str(root)})[0], "ready")
            self.assertEqual(git_run.call_count, 2)
            bad = dict(task, branch=123)
            report, meta = self.pair(root, target_branch="main", reviewed="bad")
            state, reason, _ = validate_candidate(bad, (report, meta), [], {"kind": "git", "path": root})
            self.assertEqual((state, reason), ("invalid", "review_evidence_invalid"))

    def test_rev_parse_nonzero_and_failures_after_valid_branch_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = self.task(root)
            report, meta = self.pair(root)
            cases = [
                (SimpleNamespace(returncode=1, stdout="a" * 40), "branch_tip_unverifiable"),
                (subprocess.TimeoutExpired("git", 1), "branch_tip_unverifiable"),
                (OSError("git unavailable"), "branch_tip_unverifiable"),
            ]
            for failure, expected in cases:
                with patch("orch.inbox_evidence.subprocess.run", side_effect=[
                    SimpleNamespace(returncode=0, stdout=""), failure,
                ]) as run:
                    state, reason, _ = validate_candidate(task, (report, meta), [], {"kind": "git", "path": str(root)})
                self.assertEqual((state, reason), ("stale", expected))
                self.assertEqual(run.call_count, 2)
            report, meta = self.pair(root, target_branch=123)
            state, reason, _ = validate_candidate(task, (report, meta), [], {"kind": "git", "path": root})
            self.assertEqual((state, reason), ("invalid", "review_evidence_invalid"))


if __name__ == "__main__":
    unittest.main()
