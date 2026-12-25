import json
import os
import threading
import time
import unittest
from pathlib import Path

from helpers import (
    create_project, execute_sql, orch_json, submit, temp_dir, wait_task, write_file,
)
from orch.errors import OrchError
from orch.group_lock import acquire_group_lock, lock_dir_for
from orch.process import process_start_token


def _write_owner(lock_dir, pid, token, run_id, group_id, created_ms=1):
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / "owner.json").write_text(
        json.dumps({
            "pid": pid, "token": token, "run_id": run_id,
            "created_ms": created_ms, "group_id": group_id,
        }),
        encoding="utf-8",
    )


class GroupLockTest(unittest.TestCase):
    def test_live_lock_busy_release_and_run_id_mismatch(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            lock = acquire_group_lock(home, "g1", "run-owner")
            owner = json.loads((lock.lock_dir / "owner.json").read_text(encoding="utf-8"))
            self.assertEqual(owner["pid"], os.getpid())
            self.assertEqual(owner["token"], process_start_token(os.getpid()))
            self.assertEqual(owner["run_id"], "run-owner")
            self.assertEqual(owner["group_id"], "g1")
            with self.assertRaises(OrchError) as ctx:
                acquire_group_lock(home, "g1", "run-other")
            self.assertEqual(ctx.exception.code, "group_busy")

            _write_owner(lock.lock_dir, os.getpid(), owner["token"], "new-owner", "g1")
            self.assertFalse(lock.release())
            self.assertTrue(lock.lock_dir.is_dir())
            self.assertEqual(
                json.loads((lock.lock_dir / "owner.json").read_text(encoding="utf-8"))["run_id"],
                "new-owner",
            )

            other = acquire_group_lock(home, "g2", "other-run")
            self.assertTrue(other.release())
            self.assertFalse(other.lock_dir.exists())

    def test_dead_wrong_token_and_stale_corrupt_lock_reclaimed(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            dead = lock_dir_for(home, "dead")
            _write_owner(dead, 999999, "dead-token", "old", "dead")
            lock = acquire_group_lock(home, "dead", "new-1")
            self.assertEqual(
                json.loads((lock.lock_dir / "owner.json").read_text(encoding="utf-8"))["run_id"],
                "new-1",
            )
            lock.release()

            wrong = lock_dir_for(home, "wrong")
            _write_owner(wrong, os.getpid(), "wrong-token", "old", "wrong")
            lock = acquire_group_lock(home, "wrong", "new-2")
            self.assertEqual(lock.owner["run_id"], "new-2")
            lock.release()

            for label, token in (("none-token", None), ("empty-token", "")):
                live = lock_dir_for(home, label)
                _write_owner(live, os.getpid(), token, "live", label)
                with self.assertRaises(OrchError) as ctx:
                    acquire_group_lock(home, label, "new-token-run")
                self.assertEqual(ctx.exception.code, "group_busy")

            fresh = lock_dir_for(home, "fresh")
            fresh.mkdir(parents=True)
            with self.assertRaises(OrchError) as ctx:
                acquire_group_lock(home, "fresh", "new-3")
            self.assertEqual(ctx.exception.code, "group_busy")
            old_time = time.time() - 5
            os.utime(fresh, (old_time, old_time))
            lock = acquire_group_lock(home, "fresh", "new-3")
            self.assertEqual(lock.owner["run_id"], "new-3")
            lock.release()

            corrupt = lock_dir_for(home, "corrupt")
            corrupt.mkdir(parents=True)
            (corrupt / "owner.json").write_text("{broken", encoding="utf-8")
            os.utime(corrupt, (old_time, old_time))
            lock = acquire_group_lock(home, "corrupt", "new-4")
            self.assertEqual(lock.owner["run_id"], "new-4")
            lock.release()

    def test_concurrent_acquire_only_one_wins(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            count = 6
            barrier = threading.Barrier(count)
            release = threading.Event()
            done = threading.Event()
            results = []
            threads = []

            def worker(index):
                barrier.wait()
                try:
                    lock = acquire_group_lock(home, "race", f"run-{index}")
                    results.append(("ok", index))
                    if len(results) == count:
                        done.set()
                    release.wait(timeout=5)
                    lock.release()
                except OrchError as exc:
                    results.append(("error", exc.code))
                    if len(results) == count:
                        done.set()

            for i in range(count):
                thread = threading.Thread(target=worker, args=(i,))
                threads.append(thread)
                thread.start()
            self.assertTrue(done.wait(timeout=5))
            release.set()
            for thread in threads:
                thread.join(timeout=5)
            wins = [item for item in results if item[0] == "ok"]
            errors = [item[1] for item in results if item[0] == "error"]
            self.assertEqual(len(wins), 1, results)
            self.assertEqual(errors, ["group_busy"] * (count - 1))
            self.assertFalse(lock_dir_for(home, "race").exists())

    def test_concurrent_stale_reclaim_only_one_wins(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            lock_dir = lock_dir_for(home, "stale-race")
            _write_owner(lock_dir, 999999, "dead", "old-owner", "stale-race")
            count = 6
            barrier = threading.Barrier(count)
            release = threading.Event()
            done = threading.Event()
            results = []
            threads = []

            def worker(index):
                barrier.wait()
                try:
                    lock = acquire_group_lock(home, "stale-race", f"reclaim-{index}")
                    results.append(("ok", index))
                    if len(results) == count:
                        done.set()
                    release.wait(timeout=5)
                    lock.release()
                except OrchError as exc:
                    results.append(("error", exc.code))
                    if len(results) == count:
                        done.set()

            for i in range(count):
                thread = threading.Thread(target=worker, args=(i,))
                threads.append(thread)
                thread.start()
            self.assertTrue(done.wait(timeout=5), results)
            release.set()
            for thread in threads:
                thread.join(timeout=5)
            wins = [item for item in results if item[0] == "ok"]
            errors = [item[1] for item in results if item[0] == "error"]
            self.assertEqual(len(wins), 1, results)
            self.assertEqual(errors, ["group_busy"] * (count - 1), results)
            self.assertFalse(lock_dir.exists())


class GroupLockFlowTest(unittest.TestCase):
    def test_cli_group_ops_respect_lock_and_cleanup_guard(self):
        with temp_dir() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            project = create_project(home, tmp_path, "plock", "git")
            group, _ = orch_json(
                home, ["task", "group", "--project", project["id"], "--title", "lock flow"],
            )
            gid = group["group_id"]
            p1 = write_file(tmp_path / "p1.txt", "MOCK_WRITE a.txt AAA\nMOCK_FINAL A\n")
            child, _ = submit(home, project["id"], "child", p1, extra=["--parent-task", gid])
            cid = child["task_id"]
            self.assertEqual(wait_task(home, cid)["status"], "done")
            p2 = write_file(tmp_path / "p2.txt", "MOCK_FINAL CONT\n")

            lock = acquire_group_lock(home, gid, "manual-hold")
            pnew = write_file(tmp_path / "pnew.txt", "MOCK_WRITE b.txt BBB\nMOCK_FINAL B\n")
            data, _ = submit(
                home, project["id"], "blocked child", pnew,
                extra=["--parent-task", gid], expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "group_busy")
            data, _ = orch_json(
                home, ["task", "continue", cid, "--prompt-file", str(p2)],
                expect_ok=False,
            )
            self.assertEqual(data["error"]["code"], "group_busy")
            data, _ = orch_json(home, ["task", "integrate", gid], expect_ok=False)
            self.assertEqual(data["error"]["code"], "group_busy")
            data, _ = orch_json(home, ["task", "cleanup", gid], expect_ok=False)
            self.assertEqual(data["error"]["code"], "group_busy")
            lock.release()

            child2, _ = submit(
                home, project["id"], "after release", pnew, extra=["--parent-task", gid],
            )
            cid2 = child2["task_id"]
            self.assertEqual(wait_task(home, cid2)["status"], "done")
            cont, _ = orch_json(
                home, ["task", "continue", cid, "--prompt-file", str(p2)],
            )
            self.assertEqual(cont["status"], "queued")
            self.assertEqual(wait_task(home, cid)["status"], "done")
            cleaned, _ = orch_json(home, ["task", "cleanup", gid])
            self.assertTrue(cleaned["cleaned"])

            dead = lock_dir_for(home, gid)
            _write_owner(dead, 999999, "dead", "stale-run", gid)
            integ, _ = orch_json(home, ["task", "integrate", gid], timeout=90)
            self.assertEqual(integ["status"], "verified", integ)
            self.assertFalse(dead.exists())
            integ_wt = Path(integ["worktree_path"])
            self.assertTrue(integ_wt.is_dir())

            execute_sql(home, "UPDATE tasks SET status = 'integrating' WHERE id = ?", (gid,))
            data, _ = orch_json(home, ["task", "cleanup", gid], expect_ok=False)
            self.assertEqual(data["error"]["code"], "cannot_cleanup")
            self.assertTrue(integ_wt.is_dir())
            status2, _ = orch_json(home, ["task", "status", cid2])
            child_wt = Path(status2["worktree_path"])
            data, _ = orch_json(home, ["task", "cleanup", cid2], expect_ok=False)
            self.assertEqual(data["error"]["code"], "cannot_cleanup")
            self.assertTrue(child_wt.is_dir())

    def test_integrate_flags_are_mutually_exclusive(self):
        with temp_dir() as tmp:
            home = Path(tmp) / "home"
            data, proc = orch_json(
                home, ["task", "integrate", "task_missing", "--continue", "--reset"],
                expect_ok=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(data["error"]["code"], "invalid_argument")


if __name__ == "__main__":
    unittest.main()
