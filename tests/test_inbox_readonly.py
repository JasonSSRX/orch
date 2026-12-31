import sqlite3
import tempfile
import unittest
import os
import shutil
from pathlib import Path
from unittest.mock import patch

from orch import db
from orch.errors import OrchError
from orch import inbox_snapshot
from orch.inbox_snapshot import snapshot_database


class InboxReadonlyTest(unittest.TestCase):
    def _home_with_db(self, root):
        home = Path(root) / "home"
        reports = Path(root) / "reports"
        home.mkdir()
        reports.mkdir()
        db.init_db(home)
        conn = sqlite3.connect(home / "state.db")
        conn.execute(
            "INSERT INTO projects(id,name,path,kind,created_at) VALUES(?,?,?,?,?)",
            ("p", "project", str(home), "folder", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
        conn.close()
        return home, reports

    def test_snapshot_reads_rows_without_changing_source_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            reports = Path(tmp) / "reports"
            home.mkdir()
            reports.mkdir()
            db.init_db(home)
            conn = sqlite3.connect(home / "state.db")
            conn.execute(
                "INSERT INTO projects(id,name,path,kind,created_at) VALUES(?,?,?,?,?)",
                ("p", "project", str(home), "folder", "2026-01-01T00:00:00+00:00"),
            )
            conn.commit()
            conn.close()
            before = (home / "state.db").read_bytes()
            (home / "state.db-shm").write_bytes(b"sentinel")
            before_shm = (home / "state.db-shm").read_bytes()
            result = snapshot_database(home, reports)
            self.assertEqual(result["projects"][0]["id"], "p")
            self.assertEqual((home / "state.db").read_bytes(), before)
            self.assertEqual((home / "state.db-shm").read_bytes(), before_shm)
            self.assertFalse(any(reports.iterdir()))

    def test_missing_database_has_stable_error_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OrchError) as caught:
                snapshot_database(Path(tmp) / "home", Path(tmp) / "reports")
            self.assertEqual(caught.exception.code, "db_missing")

    def test_old_schema_and_corrupt_database_have_stable_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            conn = sqlite3.connect(home / "state.db")
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
            conn.close()
            with self.assertRaises(OrchError) as caught:
                snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_db_version")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            reports = Path(tmp) / "reports"
            home.mkdir()
            reports.mkdir()
            (home / "state.db").write_bytes(b"not sqlite")
            with self.assertRaises(OrchError) as caught:
                snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")

    def test_sqlite_connect_only_receives_temporary_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            real_connect = sqlite3.connect
            paths = []

            def connect(path, *args, **kwargs):
                paths.append(Path(path))
                return real_connect(path, *args, **kwargs)

            with patch.object(inbox_snapshot.sqlite3, "connect", side_effect=connect):
                snapshot_database(home, reports)
            self.assertTrue(paths)
            self.assertTrue(all(home not in path.parents and path != home / "state.db" for path in paths))
            self.assertTrue(all("attempt_" in str(path.parent) for path in paths))

    def test_attempt_cleanup_failure_stops_after_first_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            real_rmtree = shutil.rmtree
            attempts = []

            def fail_attempt(path, *args, **kwargs):
                if Path(path).name.startswith("attempt_"):
                    attempts.append(Path(path))
                    raise OSError("attempt cleanup denied")
                return real_rmtree(path, *args, **kwargs)

            with patch.object(inbox_snapshot.shutil, "rmtree", side_effect=fail_attempt):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            self.assertEqual(len(attempts), 1)

    def test_attempt_cleanup_preserves_existing_orch_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            real_rmtree = shutil.rmtree

            def fail_attempt(path, *args, **kwargs):
                if Path(path).name.startswith("attempt_"):
                    raise OSError("attempt cleanup denied")
                return real_rmtree(path, *args, **kwargs)

            with patch.object(inbox_snapshot, "_read_copy", side_effect=OrchError("inbox_db_version", "old")):
                with patch.object(inbox_snapshot.shutil, "rmtree", side_effect=fail_attempt):
                    with self.assertRaises(OrchError) as caught:
                        snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_db_version")

    def test_unstable_sources_retry_three_times_then_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            signatures = []
            for _ in range(3):
                signatures.extend([
                    (("state.db", 1, 1, "a"), False),
                    (("state.db", 2, 1, "a"), False),
                ])
            with patch.object(inbox_snapshot, "_source_signature", side_effect=signatures) as source:
                with patch.object(inbox_snapshot, "_copy_sources"):
                    with self.assertRaises(OrchError) as caught:
                        snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")
            self.assertEqual(source.call_count, 6)

    def test_journal_disappearing_between_attempts_can_stabilize(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            stable = (("state.db", 1, 1, "a"), False)
            signatures = [(("state.db", 1, 1, "a"), True), (("state.db", 1, 1, "a"), True), stable, stable]
            with patch.object(inbox_snapshot, "_source_signature", side_effect=signatures):
                with patch.object(inbox_snapshot, "_copy_sources"):
                    with patch.object(inbox_snapshot, "_read_copy", return_value={"tasks": [], "turns": [], "projects": []}):
                        result = snapshot_database(home, reports)
            self.assertEqual(result["tasks"], [])

    def test_no_gettempdir_and_no_cwd_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            with patch.object(tempfile, "gettempdir", side_effect=AssertionError("must not call")):
                snapshot_database(home, reports)
            with patch.dict(os.environ, {"TMPDIR": str(home), "TEMP": str(home), "TMP": str(home)}, clear=False):
                candidates = inbox_snapshot._temp_candidates(home, reports)
            self.assertTrue(all(home not in candidate.parents and candidate != home for candidate in candidates))

    def test_parent_temp_root_is_allowed_and_no_attempt_remains(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            home = parent / "home"
            reports = parent / "reports"
            home, reports = self._home_with_db(parent)
            before = set(parent.iterdir())
            with patch.dict(os.environ, {"TMPDIR": str(parent), "TEMP": "", "TMP": ""}, clear=False):
                snapshot_database(home, reports)
            self.assertEqual(set(parent.iterdir()), before)

    def test_wal_copy_is_read_and_source_wal_stays_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            reports = Path(tmp) / "reports"
            home.mkdir()
            reports.mkdir()
            db.init_db(home)
            conn = sqlite3.connect(home / "state.db")
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            conn.execute(
                "INSERT INTO projects(id,name,path,kind,created_at) VALUES(?,?,?,?,?)",
                ("wal-project", "project", str(home), "folder", "2026-01-01T00:00:00+00:00"),
            )
            conn.commit()
            wal = home / "state.db-wal"
            self.assertTrue(wal.exists())
            wal_bytes = wal.read_bytes()
            result = snapshot_database(home, reports)
            self.assertEqual(wal.read_bytes(), wal_bytes)
            self.assertEqual(result["projects"][0]["id"], "wal-project")
            conn.close()

    def test_real_wal_disappearing_after_first_copy_retries_without_stale_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            reports = Path(tmp) / "reports"
            home.mkdir()
            reports.mkdir()
            db.init_db(home)
            conn = sqlite3.connect(home / "state.db")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "INSERT INTO projects(id,name,path,kind,created_at) VALUES(?,?,?,?,?)",
                ("wal-retry", "project", str(home), "folder", "2026-01-01T00:00:00+00:00"),
            )
            conn.commit()
            wal_path = home / "state.db-wal"
            self.assertGreater(wal_path.stat().st_size, 0)
            real_signature = inbox_snapshot._source_signature
            calls = {"count": 0}

            def signature(source_home):
                calls["count"] += 1
                if calls["count"] == 2:
                    conn.close()
                return real_signature(source_home)

            opened = []
            real_connect = sqlite3.connect

            def connect(path, *args, **kwargs):
                opened.append(Path(path))
                return real_connect(path, *args, **kwargs)

            with patch.object(inbox_snapshot, "_source_signature", side_effect=signature), \
                    patch.object(inbox_snapshot.sqlite3, "connect", side_effect=connect):
                result = snapshot_database(home, reports)
            self.assertEqual(result["projects"][0]["id"], "wal-retry")
            self.assertGreaterEqual(calls["count"], 4)
            self.assertTrue(all("attempt_" in str(path.parent) for path in opened))
            self.assertFalse(any(path.name == "state.db-wal" for path in home.iterdir()))

    def test_source_signature_file_not_found_retries_then_accepts(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            real_signature = inbox_snapshot._source_signature
            calls = {"count": 0}

            def signature(path):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise FileNotFoundError("wal disappeared")
                return real_signature(path)

            with patch.object(inbox_snapshot, "_source_signature", side_effect=signature):
                result = snapshot_database(home, reports)
            self.assertEqual(result["projects"][0]["id"], "p")
            self.assertGreaterEqual(calls["count"], 3)

    def test_all_temp_candidates_excluded_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, reports = self._home_with_db(tmp)
            with patch.object(inbox_snapshot, "_temp_candidates", return_value=[]):
                with self.assertRaises(OrchError) as caught:
                    snapshot_database(home, reports)
            self.assertEqual(caught.exception.code, "inbox_read_failed")


if __name__ == "__main__":
    unittest.main()
