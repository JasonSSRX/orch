"""仓库守卫：守住核心层适配器边界、禁止自动 push、版本/文档/发布白名单一致。"""

import ast
import html
import re
import tomllib
import unicodedata
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE_AGENT_NAMES = {"codex", "trae", "opencode", "dsh", "mock", "generic", "claude"}
SKIP_DIR_NAMES = {
    ".git", "dist", "orch-data", ".orch-data", "__pycache__",
    ".pytest_cache", ".venv", "venv", "node_modules",
}
GIT_PUSH_RE = re.compile(r"\bgit\s+push\b", re.IGNORECASE)
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
LOCAL_MD_REF_RE = re.compile(
    r"(?:docs|prompts)[/\\][A-Za-z0-9._-]+(?:[/\\][A-Za-z0-9._-]+)*\.md"
)
VERSION_RE = re.compile(r"(?<![\d.])0\.\d+\.\d+(?![\d.])")
VERSIONED_DOC_CONFIG_NAMES = (
    "README.md", "AGENTS.md", "CONTRIBUTING.md", "VISION.md", "SECURITY.md",
    "CLAUDE.md", "pyproject.toml", "project_guard.json", "orch/__init__.py",
)


def _read(path):
    return Path(path).read_text(encoding="utf-8")


def _core_py_files():
    return sorted(
        path for path in (ROOT / "orch").glob("*.py")
        if path.name != "mock_exec.py"
    )


def _production_py_files():
    files = list((ROOT / "orch").glob("*.py"))
    files += list((ROOT / "orch" / "adapters").glob("*.py"))
    return sorted(set(files))


def _markdown_files():
    found = []
    for path in ROOT.rglob("*.md"):
        if any(part in SKIP_DIR_NAMES for part in path.relative_to(ROOT).parts):
            continue
        found.append(path)
    return sorted(found)


def _outside_fences(text):
    lines = []
    fence = None
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is None:
            lines.append(line)
    return lines


def _slugify(heading):
    text = html.unescape(heading)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.strip().lower()
    kept = []
    for ch in text:
        category = unicodedata.category(ch)
        if ch in " -" or category[0] in ("L", "N", "M") or category == "Pc":
            kept.append(ch)
    return "".join(kept).replace(" ", "-")


def _heading_slug_list(text):
    used = set()
    slugs = []
    for line in _outside_fences(text):
        match = HEADING_RE.match(line)
        if not match:
            continue
        base = _slugify(match.group(2))
        slug = base
        suffix = 1
        while slug in used:
            slug = f"{base}-{suffix}"
            suffix += 1
        used.add(slug)
        slugs.append(slug)
    return slugs


def _heading_slugs(path):
    return set(_heading_slug_list(_read(path)))


def _extract_links(path):
    links = []
    for line in _outside_fences(_read(path)):
        links.extend(match.group(1) for match in MD_LINK_RE.finditer(line))
    return links


def _ps_array(text, name):
    match = re.search(rf"\${re.escape(name)}\s*=\s*@\(([\s\S]*?)\n\s*\)", text)
    if not match:
        raise AssertionError(f"PowerShell array ${name} not found")
    return re.findall(r'"([^"]+)"', match.group(1))


def _versioned_doc_config_files():
    files = [ROOT / name for name in VERSIONED_DOC_CONFIG_NAMES]
    files += sorted((ROOT / "docs").glob("*.md"))
    files += sorted((ROOT / "prompts").glob("*.md"))
    files += sorted((ROOT / "scripts").glob("*.ps1"))
    files += sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    return sorted({path for path in files if path.is_file()})


def _stale_version_refs(text, version):
    stale = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in VERSION_RE.finditer(line):
            token = match.group(0)
            before = line[:match.start()].rstrip()
            if before.endswith(("<", "<=", ">", ">=", "~", "~=", "^")):
                continue
            if token != version:
                stale.append((lineno, token))
    return stale


def _attr_chain(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return []
    parts.append(node.id)
    return list(reversed(parts))


def _core_agent_binding_offenders(source):
    tree = ast.parse(source)
    offenders = set()
    adapters_aliases = {"adapters"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if "adapters" in parts:
                    after = parts[parts.index("adapters") + 1:]
                    if after and after[0] in CORE_AGENT_NAMES:
                        offenders.add((node.lineno, alias.name))
                    if parts[-1] == "adapters":
                        adapters_aliases.add(alias.asname or parts[0])
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            parts = module.split(".") if module else []
            if "adapters" in parts:
                after = parts[parts.index("adapters") + 1:]
                if after and after[0] in CORE_AGENT_NAMES:
                    offenders.add((node.lineno, module))
            if parts and parts[-1] == "adapters":
                for alias in node.names:
                    if alias.name in CORE_AGENT_NAMES:
                        offenders.add((node.lineno, f"adapters.{alias.name}"))
                    elif alias.name == "adapters":
                        adapters_aliases.add(alias.asname or "adapters")
            else:
                for alias in node.names:
                    if alias.name == "adapters":
                        adapters_aliases.add(alias.asname or "adapters")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in CORE_AGENT_NAMES
        ):
            offenders.add((node.lineno, f"literal {node.value!r}"))
        if isinstance(node, ast.Attribute):
            chain = _attr_chain(node)
            for index in range(len(chain) - 1):
                left, right = chain[index], chain[index + 1]
                if right not in CORE_AGENT_NAMES:
                    continue
                if left == "adapters" or left in adapters_aliases:
                    offenders.add((node.lineno, ".".join(chain)))
    return sorted(offenders)


def _rmtree_callback_offenders(source, rel, allowed_funcs=()):
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree)
               for child in ast.iter_child_nodes(parent)}
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "rmtree":
            continue
        owner = None
        cursor = parents.get(node)
        while cursor is not None and owner is None:
            if isinstance(cursor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = cursor.name
            cursor = parents.get(cursor)
        for kw in node.keywords:
            if kw.arg in ("onexc", "onerror") and owner not in allowed_funcs:
                offenders.append(f"{rel}:{node.lineno}: rmtree({kw.arg}=)")
    return offenders


class RepoGuardsTest(unittest.TestCase):
    def test_core_modules_do_not_bind_builtin_agents(self):
        offenders = []
        for path in _core_py_files():
            rel = path.relative_to(ROOT).as_posix()
            for lineno, detail in _core_agent_binding_offenders(_read(path)):
                offenders.append(f"{rel}:{lineno}: {detail}")
        self.assertEqual(offenders, [])

    def test_core_agent_binding_guard_detects_attribute_chains(self):
        cases = [
            "import orch.adapters as a\nx = a.codex\n",
            "from orch import adapters as a\nx = a.trae.Capabilities\n",
            "import orch.adapters\nx = orch.adapters.dsh.DshAdapter\n",
            "from . import adapters as a\nx = a.mock\n",
            "from .adapters import generic\n",
            "import orch.adapters.mock\n",
            "x = 'codex'\n",
        ]
        for source in cases:
            self.assertTrue(_core_agent_binding_offenders(source), source)
        allowed = (
            "from .adapters import default_limits, AgentAdapter\n"
            "import orch.adapters as a\n"
            "x = a.default_limits\n"
        )
        self.assertEqual(_core_agent_binding_offenders(allowed), [])

    def test_github_slug_rules_and_duplicate_collisions(self):
        self.assertEqual(
            _slugify("orch — 产品边界（VISION）"), "orch--产品边界vision",
        )
        self.assertEqual(
            _slugify("AGENTS — orch 开发协作规则"), "agents--orch-开发协作规则",
        )
        self.assertEqual(
            _slugify("Keep `code` & snake_case-1!"), "keep-code--snake_case-1",
        )
        self.assertEqual(
            _heading_slug_list("# A\n\n# A\n\n# A-1\n"), ["a", "a-1", "a-1-1"],
        )
        self.assertEqual(
            _heading_slug_list("# A\n# A\n# A\n"), ["a", "a-1", "a-2"],
        )
        self.assertEqual(_slugify("A &amp; B"), "a--b")
        self.assertEqual(_slugify("Cafe\u0301"), "cafe\u0301")

    def test_stale_version_guard_flags_old_and_allows_ranges(self):
        self.assertEqual(_stale_version_refs("current 0.2.3", "0.2.3"), [])
        self.assertEqual(_stale_version_refs("| `< 0.2.0` | 否 |", "0.2.3"), [])
        self.assertEqual(_stale_version_refs("~=0.2.0", "0.2.3"), [])
        self.assertEqual(_stale_version_refs("~= 0.2.0", "0.2.3"), [])
        self.assertEqual(
            _stale_version_refs("old 0.2.2", "0.2.3"), [(1, "0.2.2")],
        )

    def test_production_code_never_auto_pushes(self):
        offenders = []
        for path in _production_py_files():
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(_read(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if GIT_PUSH_RE.search(node.value) or node.value.strip().lower() == "push":
                        offenders.append(f"{rel}:{node.lineno}: {node.value!r}")
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if "run_git" not in str(name):
                    continue
                for arg in node.args:
                    for sub in ast.walk(arg):
                        if (
                            isinstance(sub, ast.Constant)
                            and isinstance(sub.value, str)
                            and sub.value.strip().lower() == "push"
                        ):
                            offenders.append(f"{rel}:{node.lineno}: run_git push")
        self.assertEqual(offenders, [])

    def test_rmtree_callback_kwargs_only_in_util(self):
        offenders = []
        for path in _production_py_files():
            rel = path.relative_to(ROOT).as_posix()
            if rel == "orch/util.py":
                continue
            offenders.extend(_rmtree_callback_offenders(_read(path), rel))
        self.assertEqual(offenders, [])
        util_source = _read(ROOT / "orch" / "util.py")
        self.assertEqual(
            _rmtree_callback_offenders(util_source, "orch/util.py", {"rmtree_readonly"}), [],
        )
        util_funcs = {n.name for n in ast.walk(ast.parse(util_source))
                      if isinstance(n, ast.FunctionDef)}
        self.assertIn("rmtree_readonly", util_funcs)
        ok = {"rmtree_readonly"}
        for sample in (
            "import shutil\nshutil.rmtree(path, onexc=cb)\n",
            "from shutil import rmtree\nrmtree(path, onerror=cb)\n",
            "import shutil\ndef other():\n    shutil.rmtree(path, onerror=cb)\n",
        ):
            self.assertTrue(_rmtree_callback_offenders(sample, "sample.py", ok), sample)
        for sample in (
            "import shutil\nshutil.rmtree(path, ignore_errors=True)\n",
            "import shutil\ndef rmtree_readonly(path):\n"
            "    shutil.rmtree(path, onexc=cb)\n",
        ):
            self.assertEqual(_rmtree_callback_offenders(sample, "sample.py", ok), [], sample)

    def test_versions_are_consistent(self):
        text = _read(ROOT / "orch" / "__init__.py")
        match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.M)
        self.assertIsNotNone(match)
        version = match.group(1)
        pyproject = tomllib.loads(_read(ROOT / "pyproject.toml"))
        self.assertEqual(pyproject["project"]["version"], version)
        script = _read(ROOT / "scripts" / "build_release.ps1")
        default_version = re.search(r'\[string\]\$Version\s*=\s*"([^"]+)"', script)
        self.assertIsNotNone(default_version)
        self.assertEqual(default_version.group(1), version)
        readme = _read(ROOT / "README.md")
        for expected in (
            f"v{version}", f"orch {version}", f"orch-v{version}-win64.zip",
        ):
            self.assertIn(expected, readme)
        for name in ("test_portability.py", "test_smoke.py"):
            self.assertIn(f"orch {version}", _read(ROOT / "tests" / name))
        for test_path in sorted((ROOT / "tests").glob("*.py")):
            for found in re.findall(r"orch \d+\.\d+\.\d+", _read(test_path)):
                self.assertEqual(found, f"orch {version}", test_path.name)
        self.assertIn(
            f"orch-v{version}-win64.zip", _read(ROOT / "AGENTS.md"),
        )
        contributing = _read(ROOT / "CONTRIBUTING.md")
        self.assertIn(f"orch-v{version}-win64.zip", contributing)
        self.assertIn(f"`{version}`", contributing)
        self.assertIn(f"v{version}", contributing)
        stale = []
        for path in _versioned_doc_config_files():
            rel = path.relative_to(ROOT).as_posix()
            for lineno, token in _stale_version_refs(_read(path), version):
                stale.append(f"{rel}:{lineno}: {token}")
        self.assertEqual(stale, [])

    def test_markdown_relative_links_and_anchors_resolve(self):
        slug_cache = {}
        offenders = []
        for md in _markdown_files():
            rel = md.relative_to(ROOT).as_posix()
            for raw_target in _extract_links(md):
                target = raw_target.strip()
                if target.startswith("<") and target.endswith(">"):
                    target = target[1:-1]
                if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target):
                    continue
                if target.startswith("#"):
                    target_path = md
                    anchor = target[1:]
                else:
                    path_part, _, anchor = target.partition("#")
                    if not path_part:
                        continue
                    target_path = (md.parent / path_part).resolve()
                    if not target_path.exists():
                        offenders.append(f"{rel}: missing link target {target}")
                        continue
                if anchor and target_path.suffix.lower() == ".md":
                    if target_path not in slug_cache:
                        slug_cache[target_path] = _heading_slugs(target_path)
                    if anchor not in slug_cache[target_path]:
                        offenders.append(f"{rel}: missing anchor #{anchor} in {target}")
        self.assertEqual(offenders, [])

    def test_local_markdown_path_references_exist(self):
        offenders = []
        for directory in ("orch", "scripts", ".github", "bin"):
            base = ROOT / directory
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts:
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                rel = path.relative_to(ROOT).as_posix()
                for match in LOCAL_MD_REF_RE.finditer(text):
                    ref = match.group(0).replace("\\", "/")
                    if not (ROOT / ref).is_file():
                        offenders.append(f"{rel}: missing {ref}")
        self.assertEqual(offenders, [])

    def test_release_whitelist_includes_mainagent_docs_and_guard(self):
        script = _read(ROOT / "scripts" / "build_release.ps1")
        dirs = _ps_array(script, "dirWhitelist")
        files = _ps_array(script, "fileWhitelist")
        required = _ps_array(script, "requiredFiles")
        self.assertIn("prompts", dirs)
        self.assertIn("e2e", dirs)
        self.assertIn("CLAUDE.md", files)
        for item in (
            "CLAUDE.md", "docs\\MAIN_AGENT.md",
            "prompts\\mainagent-bootstrap.md", "tests\\test_repo_guards.py",
            "e2e\\run_e2e.py", "e2e\\e2e_support.py",
            "examples\\agents\\workbuddy.toml",
            "scripts\\run_tests_parallel.py", "prompts\\task-context-packet.md",
            "tests\\test_run_tests_parallel.py", "tests\\test_mainagent_prompt_contract.py",
        ):
            self.assertIn(item, required)
        zip_expected = re.search(
            r"foreach \(\$expected in @\(([\s\S]*?)\)\) \{", script
        )
        self.assertIsNotNone(zip_expected)
        for item in (
            "$packageName/e2e/run_e2e.py", "$packageName/e2e/e2e_support.py",
            "$packageName/examples/agents/workbuddy.toml",
            "$packageName/scripts/run_tests_parallel.py", "$packageName/prompts/task-context-packet.md",
            "$packageName/tests/test_run_tests_parallel.py", "$packageName/tests/test_mainagent_prompt_contract.py",
        ):
            self.assertIn(f'"{item}"', zip_expected.group(1))
        readme = _read(ROOT / "README.md")
        adapters = _read(ROOT / "docs" / "ADAPTERS.md")
        examples = sorted((ROOT / "examples" / "agents").glob("*.toml"))
        self.assertTrue(examples)
        for example in examples:
            self.assertIn(example.name, readme)
            self.assertIn(example.name, adapters)

    def test_claude_md_is_pointer_only(self):
        text = _read(ROOT / "CLAUDE.md")
        for token in (
            "AGENTS.md", "docs/MAIN_AGENT.md", "prompts/mainagent-bootstrap.md",
        ):
            self.assertIn(token, text)
        non_empty = [line for line in text.splitlines() if line.strip()]
        self.assertLessEqual(len(non_empty), 8)
        for line in non_empty:
            self.assertFalse(line.lstrip().startswith("## "))
            self.assertFalse(line.lstrip().startswith("- "))

    def test_readme_and_agents_expose_mainagent_entry(self):
        readme = _read(ROOT / "README.md")
        agents = _read(ROOT / "AGENTS.md")
        for token in (
            "MainAgent 推荐使用豆包工作", "docs/MAIN_AGENT.md",
            "prompts/mainagent-bootstrap.md",
        ):
            self.assertIn(token, readme)
        for token in ("docs/MAIN_AGENT.md", "prompts/mainagent-bootstrap.md"):
            self.assertIn(token, agents)
        lines = _outside_fences(readme)
        marker_index = next(
            (
                i for i, line in enumerate(lines)
                if line.strip() == "**MainAgent 推荐使用豆包工作。**"
            ),
            None,
        )
        self.assertIsNotNone(marker_index)
        first_h2 = next(
            (i for i, line in enumerate(lines) if line.startswith("## ")), len(lines),
        )
        self.assertLess(marker_index, first_h2)


if __name__ == "__main__":
    unittest.main()
