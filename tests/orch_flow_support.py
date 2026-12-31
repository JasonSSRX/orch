from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


FAKE_ORCH = r'''import json, os, sys
from pathlib import Path
args = [x for x in sys.argv[1:] if x != "--json"]
key = " ".join(args)
log = os.environ.get("FAKE_ORCH_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args, ensure_ascii=False) + "\n")
source = Path(os.environ["FAKE_ORCH_DATA"])
data = json.loads(source.read_text(encoding="utf-8"))
value = data.get(key)
if value is None:
    for candidate, candidate_value in data.items():
        if key.startswith(candidate + " "):
            value = candidate_value
            break
if isinstance(value, list):
    state = Path(str(source) + ".state")
    index = int(state.read_text() or "0") if state.exists() else 0
    value = value[min(index, len(value) - 1)]
    state.write_text(str(index + 1), encoding="utf-8")
if value is None:
    print(json.dumps({"ok": False, "error": "missing fake response: " + key}, ensure_ascii=True))
    raise SystemExit(1)
print(json.dumps(value, ensure_ascii=True))
'''


def make_fake_orch(directory: Path, responses: dict) -> Path:
    script = directory / "fake_orch.py"
    script.write_text(FAKE_ORCH, encoding="utf-8")
    data = directory / "responses.json"
    data.write_text(json.dumps(responses, ensure_ascii=False), encoding="utf-8")
    if os.name == "nt":
        command = directory / "fake_orch.cmd"
        command.write_text(f'@echo off\n"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        command = directory / "fake_orch"
        command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        command.chmod(command.stat().st_mode | stat.S_IEXEC)
    os.environ["ORCH_CMD"] = str(command)
    os.environ["FAKE_ORCH_DATA"] = str(data)
    return command


def git_run(directory: Path, *args: str) -> str:
    completed = subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, text=True)
    return completed.stdout.strip()


def make_git_repo(directory: Path) -> tuple[str, str]:
    git_run(directory, "init", "-q")
    git_run(directory, "config", "user.email", "test@example.invalid")
    git_run(directory, "config", "user.name", "Test")
    (directory / "a.py").write_text("print('base')\n", encoding="utf-8")
    git_run(directory, "add", "a.py")
    git_run(directory, "commit", "-qm", "base")
    base = git_run(directory, "rev-parse", "HEAD")
    git_run(directory, "checkout", "-qb", "feature")
    (directory / "a.py").write_text("print('changed')\n", encoding="utf-8")
    git_run(directory, "commit", "-qam", "change")
    return base, "feature"


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old_env = os.environ.copy()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.old_env)
        self.temp.cleanup()
