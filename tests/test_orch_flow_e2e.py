from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class OrchFlowE2ETest(unittest.TestCase):
    def test_packaged_entry_end_to_end(self):
        root = Path(__file__).resolve().parents[1]
        script = root / "e2e" / "orch_flow_e2e.py"
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            env = os.environ.copy()
            for name in tuple(env):
                if name.startswith("ORCH_FLOW_"):
                    env.pop(name)
            env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home / "local"), PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run([sys.executable, str(script)], cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("orch-flow E2E PASSED", result.stdout)


if __name__ == "__main__":
    unittest.main()
