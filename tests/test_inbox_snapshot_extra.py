import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orch import db
from orch.errors import OrchError
from orch import inbox_snapshot
from orch.inbox_snapshot import snapshot_database


class SnapshotExtraTest(unittest.TestCase):
    def make_home(self, root):
        home = Path(root) / "home"
        reports = Path(root) / "reports"
        home.mkdir()
        reports.mkdir()
        db.init_db(home)
        return home, reports

    def test_copy_stage_file_not_found_retries_and_three_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            real_copy = inbox_snapshot._copy_sources
            calls = {"n": 0}

            def copy(source, attempt, signature):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise FileNotFoundError("source vanished during copy")
                return real_copy(source, attempt, signature)

            with patch.object(inbox_snapshot, "_copy_sources", side_effect=copy):
                result = snapshot_database(home, reports)
            self.assertEqual(result["tasks"], [])
            self.assertEqual(calls["n"], 2)

            calls["n"] = 0
            with patch.object(inbox_snapshot, "_copy_sources", side_effect=FileNotFoundError) as copy_mock, \
                    patch.object(inbox_snapshot.time, "sleep"):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            self.assertEqual(copy_mock.call_count, 3)

    def test_copy_validation_file_not_found_retries_and_three_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            real_digest = inbox_snapshot._sha256
            calls = {"n": 0}

            def digest(path):
                if Path(path).parent.name.startswith("attempt_"):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise FileNotFoundError("copy disappeared")
                return real_digest(path)

            with patch.object(inbox_snapshot, "_sha256", side_effect=digest):
                result = snapshot_database(home, reports)
            self.assertEqual(result["tasks"], [])
            self.assertGreaterEqual(calls["n"], 2)

            def missing_copy(path):
                if Path(path).parent.name.startswith("attempt_"):
                    raise FileNotFoundError("copied file disappeared")
                return real_digest(path)
            with patch.object(inbox_snapshot, "_sha256", side_effect=missing_copy) as digest_mock, \
                    patch.object(inbox_snapshot.time, "sleep"):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            self.assertEqual(sum(1 for call in digest_mock.call_args_list
                                 if Path(call.args[0]).parent.name.startswith("attempt_")), 3)

    def test_persistent_nonempty_journal_fails_after_three_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            journal = home / "state.db-journal"
            journal.write_bytes(b"busy")
            with patch.object(inbox_snapshot, "_source_signature", wraps=inbox_snapshot._source_signature) as signature, \
                    patch.object(inbox_snapshot.time, "sleep"):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(signature.call_count, 6)
            self.assertEqual(caught.exception.code, "inbox_read_failed")

    def test_empty_journal_and_empty_wal_are_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            (home / "state.db-journal").write_bytes(b"")
            (home / "state.db-wal").write_bytes(b"")
            result = snapshot_database(home, reports)
            self.assertEqual(result["projects"], [])

    def test_sqlite_connect_and_read_failures_are_wrapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            with patch.object(inbox_snapshot.sqlite3, "connect", side_effect=sqlite3.OperationalError("locked")):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            with patch.object(inbox_snapshot, "_read_copy", side_effect=sqlite3.DatabaseError("bad read")):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")

    def fake_connection(self, version, *, rollback_error=False, close_error=False):
        class Cursor:
            def __init__(self, rows=()):
                self.rows = list(rows)

            def fetchone(self):
                return self.rows[0] if self.rows else None

            def fetchall(self):
                return list(self.rows)

            def close(self):
                return None

        class Connection:
            def execute(self, sql):
                if sql == "PRAGMA user_version":
                    return Cursor([(version,)])
                if sql.startswith("SELECT"):
                    return Cursor()
                return Cursor()

            def rollback(self):
                if rollback_error:
                    raise sqlite3.Error("rollback failed")

            def close(self):
                if close_error:
                    raise sqlite3.Error("close failed")

        return Connection()

    def test_rollback_is_swallowed_and_close_failure_has_priority(self):
        with patch.object(inbox_snapshot.sqlite3, "connect", return_value=self.fake_connection(
                db.SCHEMA_VERSION, rollback_error=True)):
            result = inbox_snapshot._read_copy(Path("copy.db"))
        self.assertEqual(result["tasks"], [])
        with patch.object(inbox_snapshot.sqlite3, "connect", return_value=self.fake_connection(
                db.SCHEMA_VERSION, close_error=True)):
            with self.assertRaises(OrchError) as caught:
                inbox_snapshot._read_copy(Path("copy.db"))
        self.assertEqual(caught.exception.code, "inbox_read_failed")
        with patch.object(inbox_snapshot.sqlite3, "connect", return_value=self.fake_connection(
                db.SCHEMA_VERSION - 1, close_error=True)):
            with self.assertRaises(OrchError) as caught:
                inbox_snapshot._read_copy(Path("copy.db"))
        self.assertEqual(caught.exception.code, "inbox_db_version")

        calls = {"rollback": 0, "close": 0}
        class BrokenConnection:
            def execute(self, sql):
                if sql == "PRAGMA user_version":
                    return type("Cursor", (), {"fetchone": lambda self: (db.SCHEMA_VERSION,)})()
                raise OrchError("inbox_db_version", "original")
            def rollback(self):
                calls["rollback"] += 1
            def close(self):
                calls["close"] += 1
                raise sqlite3.Error("close")
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            real_temp = tempfile.TemporaryDirectory
            roots = []
            def recording_temp(*args, **kwargs):
                obj = real_temp(*args, **kwargs)
                roots.append(Path(obj.name))
                return obj
            with patch.object(inbox_snapshot.tempfile, "TemporaryDirectory", side_effect=recording_temp), \
                    patch.object(inbox_snapshot.sqlite3, "connect", return_value=BrokenConnection()):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_db_version")
            self.assertEqual(calls, {"rollback": 1, "close": 1})
            self.assertTrue(roots)
            self.assertFalse(roots[0].exists())

    def test_outer_cleanup_failure_keeps_success_or_existing_error(self):
        class FailingTemporary:
            def __init__(self, path):
                self.name = str(path)

            def cleanup(self):
                raise OSError("root cleanup denied")

        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            root = Path(tmp) / "snapshot-root"
            root.mkdir()
            with patch.object(inbox_snapshot.tempfile, "TemporaryDirectory", return_value=FailingTemporary(root)):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            shutil.rmtree(root, ignore_errors=True)

        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            root = Path(tmp) / "snapshot-root"
            root.mkdir()
            with patch.object(inbox_snapshot.tempfile, "TemporaryDirectory", return_value=FailingTemporary(root)), \
                    patch.object(inbox_snapshot, "_read_copy", side_effect=OrchError("inbox_db_version", "old")):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_db_version")
            shutil.rmtree(root, ignore_errors=True)

    def test_reports_descendant_tmp_is_filtered_and_parent_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            reports = base / "reports"
            home.mkdir()
            reports.mkdir()
            db.init_db(home)
            inside = reports / "tmp"
            inside.mkdir()
            with patch.dict(os.environ, {"TMPDIR": str(inside), "TEMP": str(inside), "TMP": str(inside)}, clear=False):
                candidates = inbox_snapshot._temp_candidates(home, reports)
            self.assertNotIn(inside.resolve(), candidates)
            with patch.dict(os.environ, {"TMPDIR": str(base), "TEMP": str(base), "TMP": str(base)}, clear=False):
                self.assertIn(base.resolve(), inbox_snapshot._temp_candidates(home, reports))
            before = set(reports.iterdir())
            with patch.dict(os.environ, {"TMPDIR": str(reports), "TEMP": str(reports), "TMP": str(reports)}, clear=False):
                snapshot_database(home, reports)
            self.assertEqual(set(reports.iterdir()), before)

    def test_temp_directory_factory_records_safe_creation_for_all_boundaries(self):
        real_temp = tempfile.TemporaryDirectory
        with real_temp() as tmp:
            base = Path(tmp).resolve()
            home, reports = self.make_home(base)
            inside = reports / "inner"
            inside.mkdir()
            safe = base / "safe-temp"
            safe.mkdir()
            cases = [
                ({"TMPDIR": str(reports), "TEMP": str(safe), "TMP": str(reports)}, reports),
                ({"TMPDIR": str(inside), "TEMP": str(safe), "TMP": str(safe)}, reports),
                ({"TMPDIR": str(inside), "TEMP": str(safe), "TMP": str(inside)}, inside),
                ({"TMPDIR": str(base), "TEMP": str(safe), "TMP": str(safe)}, reports),
                ({"TMPDIR": str(safe), "TEMP": str(safe), "TMP": str(safe)}, reports),
            ]
            created = []
            def recording_temp(*args, **kwargs):
                obj = real_temp(*args, **kwargs)
                created.append(Path(obj.name).resolve())
                return obj
            for index, (env_values, selected_reports) in enumerate(cases):
                env_values = dict(env_values)
                with patch.object(inbox_snapshot.tempfile, "TemporaryDirectory", side_effect=recording_temp), \
                        patch.object(inbox_snapshot.tempfile, "tempdir", None), \
                        patch.dict(os.environ, env_values, clear=False):
                    snapshot_database(home, selected_reports)
            self.assertEqual(len(created), len(cases))
            for path in created:
                self.assertFalse(path == home.resolve() or home.resolve() in path.parents)
                self.assertFalse(path == reports.resolve() or reports.resolve() in path.parents)
            self.assertEqual([path.parent for path in created], [safe.resolve(), safe.resolve(), safe.resolve(), base.resolve(), safe.resolve()])

    def test_all_real_candidates_excluded_does_not_fall_back_to_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            reports = base / "reports"
            home, reports = self.make_home(base)
            created = []
            real_temp = tempfile.TemporaryDirectory
            def recording_temp(*args, **kwargs):
                obj = real_temp(*args, **kwargs)
                created.append(Path(obj.name).resolve())
                return obj
            with patch.dict(os.environ, {"TMPDIR": str(home), "TEMP": str(reports), "TMP": str(reports)}, clear=False), \
                    patch.object(inbox_snapshot, "_resolved", return_value=home.resolve()), \
                    patch.object(inbox_snapshot.tempfile, "TemporaryDirectory", side_effect=recording_temp):
                self.assertEqual(inbox_snapshot._temp_candidates(home, reports), [])
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            self.assertEqual(created, [])

    def test_all_candidates_existing_but_unavailable_never_try_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            cwd = Path.cwd().resolve()
            with patch.dict(os.environ, {"TMPDIR": tmp, "TEMP": tmp, "TMP": tmp}, clear=False), \
                    patch.object(inbox_snapshot.tempfile, "TemporaryDirectory", side_effect=OSError("unavailable")) as factory:
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            self.assertGreater(factory.call_count, 0)
            self.assertFalse(any(Path(call.kwargs.get("dir", cwd)).resolve() == cwd for call in factory.call_args_list))

    def test_systemroot_blank_or_relative_is_not_a_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self.make_home(tmp)
            with patch.object(inbox_snapshot.os, "name", "nt"), \
                    patch.object(inbox_snapshot.Path, "home", return_value=Path(tmp) / "user"):
                for value in ("", "   ", "relative-root"):
                    with patch.dict(os.environ, {"SYSTEMROOT": value, "TMPDIR": "", "TEMP": "", "TMP": ""}, clear=False):
                        candidates = inbox_snapshot._temp_candidates(home, reports)
                    self.assertFalse(any(str(Path("relative-root") / "Temp") in str(path) for path in candidates))


if __name__ == "__main__":
    unittest.main()
