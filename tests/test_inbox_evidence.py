import tempfile
import unittest
import os
import stat
import json
import subprocess
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orch.inbox_evidence import (
    candidate_name_matches,
    candidate_evidence,
    continuation,
    find_latest_candidate,
    parse_time,
    resolve_reports_dir,
    safe_run_result,
    validate_candidate,
    validate_allow_file,
)
from orch.errors import OrchError


class InboxEvidenceTest(unittest.TestCase):
    def test_candidate_names_are_strict_and_escaped(self):
        stamp = "20261230_123456_123456_ab12cd34"
        self.assertEqual(
            candidate_name_matches(f"review_result_task*a_{stamp}.md", "task*a"),
            ("report", stamp),
        )
        self.assertIsNone(candidate_name_matches(f"review_result_task_a_{stamp}.json", "task_a"))
        self.assertIsNone(candidate_name_matches(f"review_result_task_a_{stamp.upper()}.md", "task_a"))
        self.assertIsNone(candidate_name_matches(f"review_result_task_a_{stamp}.md.bak", "task_a"))

    def test_candidate_name_special_ids_and_similar_prefixes(self):
        stamp = "20261230_123456_123456_ab12cd34"
        task_id = "task*?[x]"
        self.assertEqual(
            candidate_name_matches(f"review_result_{task_id}_{stamp}.md", task_id),
            ("report", stamp),
        )
        self.assertIsNone(candidate_name_matches(
            f"review_result_task_a_{stamp}.md", "task_a_b",
        ))
        self.assertIsNone(candidate_name_matches(
            f"review_result_task_a_{stamp[:-1]}g.md", "task_a",
        ))

    def test_invalid_turn_does_not_construct_result_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(
                safe_run_result(tmp, "task_a", [{"task_id": "task_a", "turn_no": "bad"}])
            )
            result = Path(tmp) / "runs" / "task_a" / "turn_2" / "result.md"
            result.parent.mkdir(parents=True)
            result.write_text("result", encoding="utf-8")
            found = safe_run_result(
                tmp,
                "task_a",
                [
                    {"task_id": "task_a", "turn_no": "bad"},
                    {"task_id": "task_a", "turn_no": "2"},
                ],
            )
            self.assertEqual(found, result)

    def test_continuation_contract(self):
        logical, executable, cwd, env, command = continuation(
            ["orch-flow", "review", "task_a", "--json"], Path("C:/orch home")
        )
        self.assertEqual(logical[0], "orch-flow")
        self.assertEqual(executable[1:4], ["-X", "utf8", "-m"])
        self.assertEqual(executable[4], "orch_flow")
        self.assertEqual(command, "orch-flow review task_a --json")
        self.assertEqual(env["ORCH_HOME"], "C:\\orch home")
        self.assertTrue(Path(cwd).is_absolute())

    def test_allow_file_requires_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "allow.txt"
            path.write_text("", encoding="utf-8")
            self.assertEqual(validate_allow_file(str(path)), str(path.resolve()))
            with self.assertRaises(OrchError) as caught:
                validate_allow_file(str(Path(tmp) / "missing"))
            self.assertEqual(caught.exception.code, "invalid_argument")
            with self.assertRaises(OrchError) as caught:
                validate_allow_file("")
            self.assertEqual(caught.exception.code, "invalid_argument")
            with patch("orch.inbox_evidence.os.stat") as stat_call, patch(
                "orch.inbox_evidence.os.path.realpath"
            ) as realpath_call:
                with self.assertRaises(OrchError) as caught:
                    validate_allow_file("bad\x00path")
            self.assertEqual(caught.exception.code, "invalid_argument")
            stat_call.assert_not_called()
            realpath_call.assert_not_called()

    def test_relative_allow_file_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allow = root / "allow file.txt"
            allow.write_text("ok", encoding="utf-8")
            old_cwd = Path.cwd()
            os.chdir(root)
            try:
                self.assertEqual(validate_allow_file("allow file.txt"), str(allow.resolve()))
            finally:
                os.chdir(old_cwd)

    def test_allow_file_uses_one_regular_stat_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "allow.txt"
            path.write_text("allow", encoding="utf-8")
            real_stat = os.stat
            expected = str(path.resolve())
            with patch("orch.inbox_evidence.os.stat", wraps=real_stat) as checked:
                self.assertEqual(validate_allow_file(str(path)), expected)
            self.assertEqual(checked.call_count, 1)
            with patch("orch.inbox_evidence.os.stat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR)):
                with self.assertRaises(OrchError) as caught:
                    validate_allow_file(str(path))
            self.assertEqual(caught.exception.code, "invalid_argument")

    def test_candidate_directory_races_have_distinct_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "reports"
            reports.mkdir()
            with patch.object(Path, "iterdir", side_effect=FileNotFoundError):
                pair, state, reason = find_latest_candidate(reports, "task_a")
            self.assertIsNone(pair)
            self.assertFalse(state)
            self.assertEqual(reason, "review_report_missing")
            with patch.object(Path, "iterdir", side_effect=OSError("denied")):
                pair, state, reason = find_latest_candidate(reports, "task_a")
            self.assertIsNone(pair)
            self.assertTrue(state)
            self.assertEqual(reason, "review_evidence_invalid")

    def test_missing_and_non_directory_reports_have_no_evidence_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            pair, state, reason = find_latest_candidate(missing, "task_a")
            self.assertEqual((pair, state, reason), (None, False, "review_report_missing"))
            file_path = Path(tmp) / "file"
            file_path.write_text("x", encoding="utf-8")
            pair, state, reason = find_latest_candidate(file_path, "task_a")
            self.assertEqual((pair, state, reason), (None, False, "review_report_missing"))

    def test_parse_time_requires_timezone(self):
        self.assertIsNone(parse_time("2026-12-30T12:00:00"))
        self.assertIsNone(parse_time("not-a-time"))
        parsed = parse_time("2026-12-30T12:00:00Z")
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_candidate_evidence_filters_links_and_keeps_directory_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "reports"
            reports.mkdir()
            report = reports / "report.md"
            report.write_text("x", encoding="utf-8")
            link = reports / "link.md"
            try:
                link.symlink_to(report)
            except (OSError, NotImplementedError):
                link = None
            pair = (report, link)
            evidence = candidate_evidence(pair, reports)
            self.assertEqual(evidence, [str(report)])
            missing = candidate_evidence((reports / "gone.md", None), reports)
            self.assertEqual(missing, [str(reports)])

    def test_validate_candidate_missing_timestamp_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "report.md"
            meta = root / "meta.json"
            report.write_text("REVIEW_VERDICT: NEEDS_CHANGES\n", encoding="utf-8")
            meta.write_text(json.dumps({
                "task_id": "task_a", "report_path": str(report),
                "verdict": "NEEDS_CHANGES", "target_commit": "a" * 40,
                "target_branch": "main", "reviewed_at": "no-zone",
            }), encoding="utf-8")
            task = {"id": "task_a", "branch": "main", "updated_at": "no-zone"}
            state, reason, verdict = validate_candidate(
                task, (report, meta), [], {"kind": "git", "path": tmp},
            )
            self.assertEqual((state, reason, verdict), (
                "missing", "review_timestamp_invalid", "NEEDS_CHANGES",
            ))
            meta.write_text("{bad", encoding="utf-8")
            state, reason, verdict = validate_candidate(
                task, (report, meta), [], {"kind": "git", "path": tmp},
            )
            self.assertEqual((state, reason, verdict), (
                "invalid", "review_evidence_invalid", None,
            ))

    def test_latest_pair_ignores_malformed_and_mismatched_names(self):
        stamp = "20261230_123456_123456_ab12cd34"
        older = "20261229_123456_123456_ab12cd34"
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp)
            (reports / f"review_result_task_a_{older}.md").write_text("old", encoding="utf-8")
            (reports / f"review_meta_task_a_{older}.json").write_text("{}", encoding="utf-8")
            (reports / f"review_result_task_a_{stamp}.json").write_text("wrong", encoding="utf-8")
            (reports / f"review_meta_task_a_{stamp}.md").write_text("wrong", encoding="utf-8")
            (reports / "review_result_task_a_bad.md").write_text("bad", encoding="utf-8")
            pair, state, reason = find_latest_candidate(reports, "task_a")
            self.assertTrue(state)
            self.assertIsNone(reason)
            self.assertEqual(pair, (reports / f"review_result_task_a_{older}.md", reports / f"review_meta_task_a_{older}.json"))

    def test_validate_needs_changes_does_not_call_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp)
            report = reports / "report.md"
            meta = reports / "meta.json"
            report.write_text("REVIEW_VERDICT: NEEDS_CHANGES\n\nREVIEW_VERDICT: NEEDS_CHANGES\n", encoding="utf-8")
            meta.write_text(
                '{"task_id":"task_a","report_path":"%s","verdict":"NEEDS_CHANGES",'
                '"target_commit":"%s","target_branch":"main",'
                '"reviewed_at":"2026-12-30T12:00:00+00:00"}'
                % (report.as_posix(), "a" * 40), encoding="utf-8",
            )
            task = {"id": "task_a", "branch": "main", "updated_at": "2026-12-30T11:00:00+00:00"}
            with patch("orch.inbox_evidence.subprocess.run") as run:
                state, reason, verdict = validate_candidate(task, (report, meta), [], {"kind": "git", "path": tmp})
            self.assertEqual((state, reason, verdict), ("needs_changes", "review_verdict_needs_changes", "NEEDS_CHANGES"))
            run.assert_not_called()

    def test_validate_pass_checks_tip_and_clears_git_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp)
            report = reports / "report.md"
            meta = reports / "meta.json"
            report.write_text("REVIEW_VERDICT: PASS\n\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
            meta.write_text(
                '{"task_id":"task_a","report_path":"%s","verdict":"PASS",'
                '"target_commit":"%s","target_branch":"refs/heads/main",'
                '"reviewed_at":"2026-12-30T12:00:00+00:00"}'
                % (report.as_posix(), "a" * 40), encoding="utf-8",
            )
            task = {"id": "task_a", "branch": "refs/heads/main", "updated_at": "2026-12-30T11:00:00+00:00"}
            calls = []

            def fake_run(argv, **kwargs):
                calls.append((argv, kwargs))
                return SimpleNamespace(returncode=0, stdout="a" * 40)

            with patch.dict(os.environ, {"GIT_DIR": "bad", "GIT_CONFIG_GLOBAL": "bad"}, clear=False):
                with patch("orch.inbox_evidence.subprocess.run", side_effect=fake_run):
                    state, reason, verdict = validate_candidate(task, (report, meta), [], {"kind": "git", "path": tmp})
            self.assertEqual((state, reason, verdict), ("ready", "review_pass_ready_for_land_preflight", "PASS"))
            self.assertEqual(len(calls), 2)
            for _, kwargs in calls:
                self.assertTrue(all(not key.upper().startswith("GIT_") for key in kwargs["env"]))

    def test_validate_timestamp_uses_latest_turn_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.md"
            meta = Path(tmp) / "meta.json"
            report.write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
            meta.write_text(
                '{"task_id":"task_a","report_path":"%s","verdict":"PASS",'
                '"target_commit":"%s","target_branch":"main",'
                '"reviewed_at":"2026-12-30T12:00:00+00:00"}'
                % (report.as_posix(), "a" * 40), encoding="utf-8",
            )
            task = {"id": "task_a", "branch": "main", "updated_at": "2026-12-30T09:00:00+00:00"}
            turns = [
                {"task_id": "task_a", "turn_no": 1, "finished_at": "2026-12-30T10:00:00+00:00"},
                {"task_id": "task_a", "turn_no": 2, "finished_at": "2026-12-30T13:00:00+00:00"},
            ]
            state, reason, _ = validate_candidate(task, (report, meta), turns, {"kind": "folder", "path": tmp})
            self.assertEqual((state, reason), ("stale", "review_before_latest_turn"))

    def test_default_reports_directory_and_invalid_values(self):
        with patch.dict(os.environ, {"ORCH_FLOW_DIR": "", "LOCALAPPDATA": "C:/local"}, clear=False):
            self.assertEqual(
                resolve_reports_dir(),
                Path("C:/local/orch-flow/reports").resolve(),
            )
        with patch.dict(os.environ, {"ORCH_FLOW_DIR": "C:/flow/reports"}, clear=False):
            self.assertEqual(resolve_reports_dir(), Path("C:/flow/reports").resolve())
        with self.assertRaises(OrchError) as caught:
            resolve_reports_dir("bad\x00path")
        self.assertEqual(caught.exception.code, "inbox_read_failed")
        with patch("orch.inbox_evidence.Path.home", side_effect=RuntimeError("home unavailable")):
            with patch.dict(os.environ, {"ORCH_FLOW_DIR": "", "LOCALAPPDATA": ""}, clear=False):
                with self.assertRaises(OrchError) as caught:
                    resolve_reports_dir()
        self.assertEqual(caught.exception.code, "inbox_read_failed")

    def test_candidate_pair_missing_side_keeps_existing_evidence(self):
        stamp = "20261230_123456_123456_ab12cd34"
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp)
            report = reports / f"review_result_task_a_{stamp}.md"
            report.write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
            pair, state, reason = find_latest_candidate(reports, "task_a")
            self.assertEqual(pair, (report, None))
            self.assertTrue(state)
            self.assertIsNone(reason)
            from orch.inbox_evidence import candidate_evidence
            self.assertEqual(candidate_evidence(pair, reports), [str(report)])

    def test_verdict_parser_is_strict(self):
        from orch.inbox_evidence import _first_last_verdict
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.md"
            cases = {
                "REVIEW_VERDICT: PASS\n": "PASS",
                "\ufeffREVIEW_VERDICT: PASS\n": None,
                "```\nREVIEW_VERDICT: PASS\n```\n": None,
                "REVIEW_VERDICT: PASS\nREVIEW_VERDICT: NEEDS_CHANGES\n": None,
                "review_verdict: PASS\n": None,
            }
            for content, expected in cases.items():
                path.write_text(content, encoding="utf-8")
                self.assertEqual(_first_last_verdict(path), expected)

    def test_validate_pass_failure_reasons_and_hex_tip(self):
        from orch.inbox_evidence import validate_candidate
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "report.md"
            meta = root / "meta.json"
            report.write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
            metadata = {
                "task_id": "task_a", "report_path": str(report), "verdict": "PASS",
                "target_commit": "a" * 64, "target_branch": "main",
                "reviewed_at": "2026-12-30T12:00:00+00:00",
            }
            meta.write_text(json.dumps(metadata), encoding="utf-8")
            task = {"id": "task_a", "branch": "main", "updated_at": "2026-12-30T11:00:00+00:00"}
            def fake_run(argv, **kwargs):
                return SimpleNamespace(returncode=0, stdout="a" * 64)
            with patch("orch.inbox_evidence.subprocess.run", side_effect=fake_run):
                state, reason, _ = validate_candidate(task, (report, meta), [], {"kind": "git", "path": tmp})
            self.assertEqual((state, reason), ("ready", "review_pass_ready_for_land_preflight"))
            with patch("orch.inbox_evidence.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)):
                state, reason, _ = validate_candidate(task, (report, meta), [], {"kind": "git", "path": tmp})
            self.assertEqual((state, reason), ("stale", "branch_tip_unverifiable"))
            bad_task = dict(task, branch=123)
            state, reason, _ = validate_candidate(bad_task, (report, meta), [], {"kind": "git", "path": tmp})
            self.assertEqual((state, reason), ("invalid", "review_evidence_invalid"))

    def test_invalid_metadata_precedes_invalid_pass_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.md"
            meta = Path(tmp) / "meta.json"
            report.write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
            metadata = {
                "task_id": "task_a", "report_path": str(report), "verdict": "PASS",
                "target_commit": "a" * 40, "target_branch": "main",
                "reviewed_at": "bad-time",
            }
            meta.write_text(json.dumps(metadata), encoding="utf-8")
            task = {"id": "task_a", "branch": 123, "updated_at": "bad-time"}
            state, reason, _ = validate_candidate(task, (report, meta), [], {"kind": "git", "path": tmp})
            self.assertEqual((state, reason), ("invalid", "review_evidence_invalid"))

    def test_pathlike_conversion_errors_are_mapped(self):
        class BrokenPath:
            def __fspath__(self):
                raise RuntimeError("path conversion failed")

        with self.assertRaises(OrchError) as caught:
            resolve_reports_dir(BrokenPath())
        self.assertEqual(caught.exception.code, "inbox_read_failed")

    def test_unsafe_task_ids_do_not_touch_runs_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            for task_id in ("../escape", "task/a", "task\\a", "task\x00a", "", "."):
                self.assertIsNone(safe_run_result(tmp, task_id, [{"task_id": task_id, "turn_no": 1}]))


if __name__ == "__main__":
    unittest.main()
