import io
import json
import os
import time
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.helpers import temp_dir
from orch import cli, db, security
from orch.config import ensure_home
from orch.errors import OrchError
from orch.observe_ops import format_watch_event, watch_task
from orch.orphan_ops import ORPHAN_GRACE_SEC


TID = "task_12345678"
HOME = Path("home")
FIELDS = {
    "event", "task_id", "kind", "status", "error_code", "turn_id", "turn_no",
    "heartbeat_at", "elapsed_sec", "observed_at",
}
TERMINAL_FIELDS = {"exit_code", "duration_ms", "artifacts_dir", "result_path", "diff_path"}


def snapshot(status, heartbeat="h1", turn_no=1, **changes):
    turn = {
        "id": f"turn_{turn_no}", "turn_no": turn_no, "status": status,
        "run_dir": str(HOME / "runs" / TID / f"turn_{turn_no}"),
        "exit_code": 0, "duration_ms": 0, "session_id": "hidden_session",
    }
    return {
        "id": TID, "kind": "task", "status": status, "error_code": None,
        "heartbeat_at": heartbeat, "turn_count": turn_no, "latest_turn": turn,
        "elapsed_sec": 7, "exit_code": None, "duration_ms": 123,
        "final_message": "hidden_result", "prompt": "hidden_body", "final_message_chars": 13,
        "changed_files": ["hidden_name"], "diff_stat": "hidden_diff", **changes,
    }


@contextmanager
def polling(snapshots):
    with mock.patch("orch.observe_ops.task_status", side_effect=snapshots) as poll, \
            mock.patch("orch.observe_ops.time") as clock:
        clock.monotonic.return_value = 100

        def sleep(seconds):
            clock.monotonic.return_value += seconds

        clock.sleep.side_effect = sleep
        yield poll, clock


def stream(**options):
    return watch_task(None, {}, HOME, TID, **options)


class WatchEventsTest(unittest.TestCase):
    def test_transitions_heartbeat_and_unchanged_snapshots(self):
        queued = snapshot("queued")
        running = snapshot("running", "h2")
        beat = snapshot("running", "h3")
        done = snapshot("done", "h4")
        with polling([queued, queued, running, dict(running, elapsed_sec=9), beat, beat, done]) as (poll, clock):
            events = list(stream())
            self.assertEqual(poll.call_count, 7)
            self.assertEqual(clock.sleep.call_args_list, [mock.call(1)] * 6)
        self.assertEqual([e["event"] for e in events], ["status", "status", "heartbeat", "terminal"])
        self.assertEqual([e["status"] for e in events], ["queued", "running", "running", "done"])
        self.assertEqual([e["heartbeat_at"] for e in events], ["h1", "h2", "h3", "h4"])
        for event in events[:-1]:
            self.assertEqual(set(event), FIELDS)
        for event in events:
            self.assertRegex(event["observed_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_error_or_turn_change_takes_precedence_over_heartbeat(self):
        snapshots = [
            snapshot("running"), snapshot("running", "h2", error_code="retrying"),
            snapshot("running", "h3", 2, error_code="retrying"), snapshot("done", "h4", 2),
        ]
        with polling(snapshots):
            events = list(stream())
        self.assertEqual([e["event"] for e in events], ["status", "status", "status", "terminal"])
        self.assertEqual(events[1]["error_code"], "retrying")
        self.assertEqual(events[2]["turn_id"], "turn_2")

    def test_first_terminal_is_complete_and_does_not_follow_retry(self):
        for status in ("done", "failed", "timeout", "cancelled"):
            with self.subTest(status=status):
                payload = snapshot(status, error_code=None if status == "done" else status)
                with polling([payload, snapshot("queued", turn_no=2)]) as (poll, clock), \
                        mock.patch("orch.observe_ops.task_result") as result:
                    event, = stream()
                    poll.assert_called_once_with(None, {}, HOME, TID)
                    result.assert_not_called()
                    clock.sleep.assert_not_called()
                self.assertEqual(set(event), FIELDS | TERMINAL_FIELDS)
                run = HOME / "runs" / TID / "turn_1"
                self.assertEqual(event, {
                    "event": "terminal", "task_id": TID, "kind": "task", "status": status,
                    "error_code": payload["error_code"], "turn_id": "turn_1", "turn_no": 1,
                    "heartbeat_at": "h1", "elapsed_sec": 7, "observed_at": event["observed_at"],
                    "exit_code": 0, "duration_ms": 0, "artifacts_dir": str(run),
                    "result_path": str(run / "result.md"), "diff_path": str(run / "diff.patch"),
                })

    def test_task_row_fallback_with_missing_values_or_no_turn(self):
        payload = snapshot("failed", exit_code=8, duration_ms=42)
        payload["latest_turn"].update(exit_code=None, duration_ms=None, run_dir=None)
        for turn in (payload["latest_turn"], None):
            with self.subTest(turn=turn), polling([dict(payload, latest_turn=turn)]):
                event, = stream()
                self.assertEqual(event["event"], "terminal")
                self.assertEqual((event["exit_code"], event["duration_ms"]), (8, 42))
                self.assertEqual(event["artifacts_dir"], str(HOME / "runs" / TID))
                self.assertEqual(event["turn_id"], "turn_1" if turn else None)
                self.assertEqual(event["turn_no"], 1 if turn else None)

    def test_terminal_only_suppresses_status_and_heartbeat(self):
        with polling([snapshot("queued"), snapshot("running"), snapshot("running", "h2"),
                      snapshot("done")]):
            event, = stream(terminal_only=True)
        self.assertEqual(event["event"], "terminal")

    def test_mixed_snapshots_do_not_replace_last_fingerprint_or_heartbeat(self):
        running = snapshot("running")
        stale_status = snapshot("failed", "h2", latest_turn=snapshot("queued")["latest_turn"])
        stale_count = snapshot("done", "h3", 2, turn_count=1)
        stale_beat = snapshot("running", "h2", turn_count=2)
        snapshots = [
            running, stale_status, stale_count, stale_beat, running,
            stale_beat, snapshot("running", "h2"), snapshot("done", "h4", 2),
        ]
        with polling(snapshots) as (poll, clock):
            events = list(stream())
            self.assertEqual(poll.call_count, len(snapshots))
            self.assertEqual(clock.sleep.call_count, len(snapshots) - 1)
        self.assertEqual([e["event"] for e in events], ["status", "heartbeat", "terminal"])
        self.assertEqual(events[-1]["turn_id"], "turn_2")

    def test_invalid_duration_rejected_before_polling(self):
        for option in ("timeout", "interval"):
            for value in ("0", "0s", "-1", -1, "bad", "9" * 400):
                with self.subTest(option=option, value=value), polling([]) as (poll, _):
                    with self.assertRaises(OrchError) as caught:
                        list(stream(**{option: value}))
                    self.assertEqual(caught.exception.code, "invalid_argument")
                    poll.assert_not_called()

    def test_group_rejected_and_not_found_propagated(self):
        with polling([{"kind": "group"}]), self.assertRaises(OrchError) as caught:
            list(stream())
        self.assertEqual(caught.exception.code, "invalid_argument")
        missing = OrchError("not_found", "missing")
        with polling([missing]), self.assertRaises(OrchError) as caught:
            list(stream())
        self.assertIs(caught.exception, missing)

    def test_first_poll_counts_toward_timeout_and_last_sleep_is_shortened(self):
        def poll(*args):
            if first:
                first.pop()
                clock.monotonic.return_value += 2
            return snapshot("running")

        first = [True]
        with polling(poll) as (_, clock):
            events = stream(interval="3s", timeout="6s")
            self.assertEqual(next(events)["event"], "status")
            with self.assertRaises(OrchError) as caught:
                next(events)
            self.assertEqual(clock.sleep.call_args_list, [mock.call(3), mock.call(1)])
        self.assertEqual(caught.exception.code, "wait_timeout")
        self.assertEqual(caught.exception.message, f"timed out waiting for task: {TID}")
        self.assertEqual(caught.exception.data, {"task_id": TID, "status": "running", "timeout_sec": 6})

    def test_mixed_timeout_uses_last_consistent_status_or_current_raw_status(self):
        bad = snapshot("failed", turn_count=2)
        for initial, expected in ((snapshot("queued"), "queued"), (snapshot("done", turn_count=3), "failed")):
            with self.subTest(expected=expected), polling([initial, bad]) as (_, clock):
                with self.assertRaises(OrchError) as caught:
                    next(stream(timeout="1s", interval="4s", terminal_only=True))
                clock.sleep.assert_called_once_with(1)
                self.assertEqual(caught.exception.code, "wait_timeout")
                self.assertEqual(caught.exception.data["status"], expected)

    def test_mixed_first_snapshot_then_consistent_terminal_at_deadline(self):
        mixed = snapshot("failed", latest_turn=snapshot("queued", turn_no=2)["latest_turn"])
        with polling([mixed, snapshot("done", turn_no=2)]):
            event, = stream(timeout="1s")
        self.assertEqual((event["event"], event["status"], event["turn_no"]), ("terminal", "done", 2))

    def test_redaction_preserves_json_and_hides_secrets_in_text(self):
        secret = "fake_watch_env_value"
        self.addCleanup(security.clear_secret_cache)
        with mock.patch.dict(os.environ, {"WATCH_TEST_SECRET": secret}):
            security.refresh_secret_cache()
            for value in ("api_key=abcdefgh", 'api_key="quoted_fake_value"', secret):
                with self.subTest(value=value), polling([snapshot("failed", error_code=value)]):
                    event, = stream()
                    line = format_watch_event(event)
                    self.assertEqual(json.loads(line)["error_code"], "[REDACTED]")
                    human = format_watch_event(event, False)
                    self.assertIn("error=[REDACTED]", human)
                    for marker in ("abcdefgh", "quoted_fake_value", secret, "hidden_"):
                        self.assertNotIn(marker, line + human)


class WatchCliTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(temp_dir()))
        self.enterContext(mock.patch.dict(os.environ, {"ORCH_HOME": str(root / "home")}))
        self.home = ensure_home()

    def invoke(self, *args, code=0, flushes=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(out, "flush", wraps=out.flush) as flush:
            result = cli.main(["task", *args])
        self.assertEqual(result, code, (out.getvalue(), err.getvalue()))
        if flushes is not None:
            self.assertEqual(flush.call_count, flushes)
        if "--json" in args or code == 0:
            self.assertEqual(err.getvalue(), "")
        for marker in ("final_message", "prompt", "hidden_", "abcdefgh", "quoted_fake_value"):
            self.assertNotIn(marker, out.getvalue() + err.getvalue())
        lines = out.getvalue().splitlines()
        if "--json" in args:
            return [json.loads(line) for line in lines]
        return lines, err.getvalue()

    def test_json_text_and_terminal_only(self):
        snapshots = [
            snapshot("running", error_code="api_key=abcdefgh"),
            snapshot("done", error_code='api_key="quoted_fake_value"'),
        ]
        with polling(snapshots) as (_, clock):
            start, end = self.invoke("watch", TID, "--json", "--interval", "3s", flushes=2)
            clock.sleep.assert_called_once_with(3)
        self.assertEqual((start["event"], end["event"]), ("status", "terminal"))
        self.assertEqual(set(start), FIELDS)
        self.assertEqual(set(end), FIELDS | TERMINAL_FIELDS)
        for event in (start, end):
            self.assertEqual(event["error_code"], "[REDACTED]")
        with polling(snapshots):
            lines, _ = self.invoke("watch", TID, flushes=2)
        self.assertEqual(len(lines), 2)
        self.assertIn(f"event task={TID} status=running", lines[0])
        self.assertIn("error=[REDACTED]", lines[0])
        self.assertIn("exit_code=0 result_path=", lines[1])
        with polling(snapshots):
            event, = self.invoke("watch", "--json", TID, "--terminal-only", flushes=1)
        self.assertEqual(event["event"], "terminal")

    def test_timeout_after_multiple_events_and_human_stderr(self):
        snapshots = [snapshot("queued"), snapshot("running"), snapshot("running")]
        with polling(snapshots):
            first, second, error = self.invoke("watch", TID, "--timeout", "2s", "--json", code=1)
        self.assertEqual([(e["event"], e["status"]) for e in (first, second)],
                         [("status", "queued"), ("status", "running")])
        self.assertEqual(set(error), {"ok", "error"})
        self.assertFalse(error["ok"])
        self.assertEqual(error["error"]["code"], "wait_timeout")
        self.assertEqual(error["error"]["data"], {"task_id": TID, "status": "running", "timeout_sec": 2})
        with polling(snapshots):
            lines, err = self.invoke("watch", TID, "--timeout", "2s", "--terminal-only", code=1)
        self.assertEqual(lines, [])
        self.assertIn("ERROR [wait_timeout]", err)

    def test_group_invalid_duration_and_argparse_errors(self):
        with polling([{"kind": "group"}]):
            error, = self.invoke("watch", TID, "--json", code=1)
        self.assertEqual(error["error"]["code"], "invalid_argument")
        for extra, code in ((["--timeout", "0"], 1), (["--interval", "bad"], 1), (["--timeout"], 2)):
            with self.subTest(extra=extra):
                error, = self.invoke("watch", TID, "--json", *extra, code=code)
                self.assertEqual(error["error"]["code"], "invalid_argument")

    def test_midstream_error_terminates_without_retry(self):
        for exc, expected in ((OrchError("not_found", "missing"), "not_found"),
                              (RuntimeError("unavailable"), "internal_error")):
            with self.subTest(code=expected), polling([snapshot("queued"), exc]) as (poll, _):
                event, error = self.invoke("watch", TID, "--json", code=1)
                self.assertEqual(event["event"], "status")
                self.assertFalse(error["ok"])
                self.assertEqual(error["error"]["code"], expected)
                self.assertEqual(poll.call_count, 2)

    def test_skips_orphan_reconciliation_only_for_watch(self):
        with mock.patch("orch.orphan_ops.reconcile_orphans") as reconcile:
            with polling([snapshot("done")]):
                self.invoke("watch", TID, "--json")
            reconcile.assert_not_called()
            self.invoke("list", "--json")
            reconcile.assert_called_once()

    def prepare_done_task(self):
        stamp = "2020-01-01T00:00:00Z"
        worktree = self.home / "worktrees" / "proj_watch" / TID
        worktree.mkdir(parents=True)
        run = self.home / "runs" / TID / "turn_1"
        run.mkdir(parents=True)
        with closing(db.connect(self.home)) as conn:
            conn.execute(
                "INSERT INTO projects (id, name, path, kind, created_at)"
                " VALUES ('proj_watch', 'watch', ?, 'folder', ?)", (str(self.home.parent), stamp),
            )
            conn.execute(
                "INSERT INTO tasks (id, project_id, kind, title, task_type, status, turn_count,"
                " worktree_path, created_at, updated_at)"
                " VALUES (?, 'proj_watch', 'task', 'watch', 'review', 'done', 1, ?, ?, ?)",
                (TID, str(worktree), stamp, stamp),
            )
            conn.execute(
                "INSERT INTO task_turns (id, task_id, turn_no, run_dir, status, exit_code,"
                " duration_ms, created_at) VALUES ('turn_1', ?, 1, ?, 'done', 0, 42, ?)",
                (TID, str(run), stamp),
            )
        return run, worktree

    def task_rows(self):
        with closing(db.connect(self.home)) as conn:
            return (db.fetchall(conn, "SELECT * FROM tasks"),
                    db.fetchall(conn, "SELECT * FROM task_turns"),
                    db.fetchall(conn, "SELECT * FROM advisor_decisions"))

    def test_real_watch_preserves_rows_worktree_and_expired_orphan(self):
        run, worktree = self.prepare_done_task()
        orphan = self.home / "runs" / "task_00000000"
        orphan.mkdir()
        old = time.time() - 2 * ORPHAN_GRACE_SEC
        os.utime(orphan, (old, old))
        before = self.task_rows()
        event, = self.invoke("watch", TID, "--json", "--terminal-only", "--timeout", "1s")
        self.assertEqual((event["event"], event["status"]), ("terminal", "done"))
        self.assertEqual((event["turn_id"], event["exit_code"], event["duration_ms"]), ("turn_1", 0, 42))
        self.assertEqual(event["artifacts_dir"], str(run))
        self.assertEqual(self.task_rows(), before)
        self.assertTrue(worktree.is_dir())
        self.assertTrue(orphan.is_dir())
        self.invoke("list", "--json")
        self.assertFalse(orphan.exists())

    def test_reconnect_after_cleanup_has_same_terminal_business_key(self):
        self.prepare_done_task()
        before, = self.invoke("watch", TID, "--json", "--timeout", "1s")
        self.invoke("cleanup", TID, "--json")
        after, = self.invoke("watch", TID, "--json", "--timeout", "1s")
        self.assertNotEqual(before["heartbeat_at"], after["heartbeat_at"])
        keys = ("task_id", "event", "status", "error_code", "turn_id")
        self.assertEqual(tuple(before[k] for k in keys), (TID, "terminal", "done", None, "turn_1"))
        self.assertEqual(tuple(before[k] for k in keys), tuple(after[k] for k in keys))
