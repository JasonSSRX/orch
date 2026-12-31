from __future__ import annotations

import ast
from pathlib import Path
import re
import unittest

import orch
import orch_flow

ROOT = Path(__file__).resolve().parents[1]
NEW_FILES = {
    "bin/orch-flow.cmd", "routing.toml", "docs/ORCH_FLOW.md", "e2e/orch_flow_e2e.py",
    "orch_flow/__init__.py", "orch_flow/__main__.py", "orch_flow/cli.py", "orch_flow/common.py",
    "orch_flow/land.py", "orch_flow/precheck.py", "orch_flow/review.py", "orch_flow/router.py",
    "tests/orch_flow_support.py", "tests/test_orch_flow_cli.py", "tests/test_orch_flow_common.py",
    "tests/test_orch_flow_e2e.py", "tests/test_orch_flow_guards.py", "tests/test_orch_flow_land.py",
    "tests/test_orch_flow_land_selfguard.py", "tests/test_orch_flow_precheck.py",
    "tests/test_orch_flow_review.py", "tests/test_orch_flow_router.py",
}


def _ps_array(text: str, name: str) -> list[str]:
    match = re.search(rf"\${re.escape(name)}\s*=\s*@\(([\s\S]*?)\n\s*\)", text)
    if not match:
        raise AssertionError(f"missing ${name}")
    return re.findall(r'"([^"]+)"', match.group(1))


def _zip_expected(text: str) -> set[str]:
    match = re.search(r"foreach \(\$expected in @\(([\s\S]*?)\) \{", text)
    if not match:
        raise AssertionError("missing ZIP expected list")
    return set(re.findall(r'"\$packageName/([^\"]+)"', match.group(1)))


def _push_hits(source: str) -> list[str]:
    tree = ast.parse(source)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.strip().lower()
            if re.search(r"\bgit\s+push\b", value) or value == "push":
                hits.append(f"literal at {node.lineno}")
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in {"_git", "run_git"}:
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and arg.value == "push":
                        hits.append(f"git helper at {node.lineno}")
    return hits


def _private_hits(source: str, markers: tuple[str, ...]) -> list[str]:
    lowered = source.lower()
    return [marker for marker in markers if marker.lower() in lowered]


class OrchFlowGuardsTest(unittest.TestCase):
    def test_versions_match_orch(self):
        self.assertEqual(orch_flow.__version__, orch.__version__)

    def test_push_guard_covers_orch_flow_and_detects_samples(self):
        self.assertTrue(_push_hits('x = "git push origin main"'))
        self.assertTrue(_push_hits('x = "push"'))
        self.assertTrue(_push_hits('_git(repo, "push")'))
        self.assertTrue(_push_hits('run_git("push")'))
        hits = [f"{path.name}: {hit}" for path in (ROOT / "orch_flow").glob("*.py") for hit in _push_hits(path.read_text(encoding="utf-8"))]
        self.assertEqual(hits, [])

    def test_private_path_scan_uses_constructed_markers(self):
        markers = ("E:" + "\\" + "Doubao", "E:" + "/" + "Doubao", "_" + "handoff", "@" + "qq.com", "skills" + "\\" + "orch", "skills" + "/" + "orch", "_" + "backup")
        targets = [ROOT / "orch_flow", ROOT / "bin" / "orch-flow.cmd", ROOT / "routing.toml", ROOT / "docs" / "ORCH_FLOW.md", ROOT / "e2e" / "orch_flow_e2e.py", ROOT / "tests" / "orch_flow_support.py", *ROOT.glob("tests/test_orch_flow_*.py")]
        files = [p for target in targets for p in (target.rglob("*") if target.is_dir() else [target])
                 if p.is_file() and "__pycache__" not in p.parts]
        self.assertFalse(_private_hits(Path(__file__).read_text(encoding="utf-8"), markers))
        hits = [(p.relative_to(ROOT).as_posix(), marker) for p in files for marker in _private_hits(p.read_text(encoding="utf-8", errors="ignore"), markers)]
        self.assertEqual(hits, [])
        self.assertEqual(_private_hits("synthetic=" + markers[0], markers), [markers[0]])

    def test_release_lists_match_the_complete_new_file_set(self):
        script = (ROOT / "scripts" / "build_release.ps1").read_text(encoding="utf-8")
        dirs, files = _ps_array(script, "dirWhitelist"), _ps_array(script, "fileWhitelist")
        self.assertIn("orch_flow", dirs)
        self.assertIn("routing.toml", files)
        required_all = {item.replace("\\", "/") for item in _ps_array(script, "requiredFiles")}
        expected_all = _zip_expected(script)
        is_new = lambda item: (
            item.startswith("orch_flow/")
            or item in {"tests/orch_flow_support.py", "bin/orch-flow.cmd", "routing.toml", "docs/ORCH_FLOW.md", "e2e/orch_flow_e2e.py"}
            or item.startswith("tests/test_orch_flow_")
        )
        required_subset = {item for item in required_all if is_new(item)}
        expected_subset = {item for item in expected_all if is_new(item)}
        self.assertEqual(required_subset, NEW_FILES)
        self.assertEqual(expected_subset, NEW_FILES)
        actual = {p.relative_to(ROOT).as_posix() for p in (ROOT / "orch_flow").rglob("*")
                  if p.is_file() and "__pycache__" not in p.parts}
        actual |= {
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / "tests").glob("test_orch_flow_*")
            if p.is_file() and "__pycache__" not in p.parts
        }
        actual |= {"bin/orch-flow.cmd", "routing.toml", "docs/ORCH_FLOW.md", "e2e/orch_flow_e2e.py", "tests/orch_flow_support.py"}
        self.assertEqual(NEW_FILES, actual)


if __name__ == "__main__":
    unittest.main()
