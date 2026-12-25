import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from helpers import temp_dir, write_file
from orch import util


class RmtreeReadonlyTest(unittest.TestCase):
    def test_rmtree_readonly_uses_onerror_on_python311_branch(self):
        with mock.patch.object(util, "_rmtree_supports_onexc", return_value=False), \
                mock.patch("orch.util.shutil.rmtree") as rmtree:
            util.rmtree_readonly("fake-tree")
        args, kwargs = rmtree.call_args
        self.assertEqual(args, ("fake-tree",))
        self.assertIn("onerror", kwargs)
        self.assertNotIn("onexc", kwargs)
        self.assertTrue(callable(kwargs["onerror"]))

    def test_rmtree_readonly_removes_readonly_tree_on_python311_branch(self):
        with temp_dir() as tmp:
            root = Path(tmp) / "tree"
            ro = write_file(root / "locked.txt", "x\n")
            os.chmod(ro, stat.S_IREAD)
            try:
                with mock.patch.object(util, "_rmtree_supports_onexc", return_value=False):
                    util.rmtree_readonly(root)
                self.assertFalse(root.exists())
            finally:
                if root.exists():
                    os.chmod(ro, stat.S_IWRITE)

    def test_retry_propagates_original_exception_when_chmod_fails_on_onexc_branch(self):
        original = PermissionError("locked")
        seen = {}

        def fake_rmtree(path, onexc=None, onerror=None):
            seen["path"] = path
            self.assertIsNotNone(onexc)
            self.assertIsNone(onerror)
            onexc(os.unlink, "locked-target", original)

        with mock.patch.object(util, "_rmtree_supports_onexc", return_value=True), \
                mock.patch("orch.util.shutil.rmtree", side_effect=fake_rmtree), \
                mock.patch(
                    "orch.util.os.chmod",
                    side_effect=PermissionError("chmod denied"),
                ) as chmod:
            with self.assertRaises(PermissionError) as ctx:
                util.rmtree_readonly("fake-tree")
        self.assertIs(ctx.exception, original)
        self.assertEqual(seen["path"], "fake-tree")
        chmod.assert_called_once_with("locked-target", stat.S_IWRITE)

    def test_retry_propagates_original_exception_when_chmod_fails_on_onerror_branch(self):
        original = PermissionError("locked")
        seen = {}

        def fake_rmtree(path, onexc=None, onerror=None):
            seen["path"] = path
            self.assertIsNone(onexc)
            self.assertIsNotNone(onerror)
            onerror(os.unlink, "locked-target", (type(original), original, None))

        with mock.patch.object(util, "_rmtree_supports_onexc", return_value=False), \
                mock.patch("orch.util.shutil.rmtree", side_effect=fake_rmtree), \
                mock.patch(
                    "orch.util.os.chmod",
                    side_effect=PermissionError("chmod denied"),
                ) as chmod:
            with self.assertRaises(PermissionError) as ctx:
                util.rmtree_readonly("fake-tree")
        self.assertIs(ctx.exception, original)
        self.assertEqual(seen["path"], "fake-tree")
        chmod.assert_called_once_with("locked-target", stat.S_IWRITE)

    def test_retry_propagates_original_exception_when_retry_func_fails(self):
        original = PermissionError("locked")
        targets = []

        def fail_func(target):
            targets.append(target)
            raise OSError("still busy")

        def fake_rmtree(path, onexc=None, onerror=None):
            callback = onexc or onerror
            self.assertIsNotNone(callback)
            callback(fail_func, "locked-target", original)

        with mock.patch.object(util, "_rmtree_supports_onexc", return_value=True), \
                mock.patch("orch.util.shutil.rmtree", side_effect=fake_rmtree), \
                mock.patch("orch.util.os.chmod") as chmod:
            with self.assertRaises(PermissionError) as ctx:
                util.rmtree_readonly("fake-tree")
        self.assertIs(ctx.exception, original)
        self.assertEqual(targets, ["locked-target"])
        chmod.assert_called_once_with("locked-target", stat.S_IWRITE)


if __name__ == "__main__":
    unittest.main()
