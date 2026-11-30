from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from collections import Counter
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from catalog.official_tools import TOOL_CATALOG


ROOT = Path(__file__).resolve().parents[1]
CURRENT_STATE = ROOT / "docs" / "CURRENT_STATE.md"
README = ROOT / "README.md"
CHANGXIANG_REPLICA_MATRIX = ROOT / "docs" / "changxiang_replica_matrix.md"
CHANGXIANG_PUSH_ROLLOUT = ROOT / "docs" / "changxiang_push_v2_rollout.md"
CHANGXIANG_SYNC_POLICY = ROOT / "docs" / "changxiang_sync_policy.md"
SCRIPT_REGISTRY = ROOT / "tool_library" / "script_registry.json"
ROUTE_SNAPSHOT = ROOT / "tests" / "route_snapshot.json"
TEMPLATES = ROOT / "templates"
AGENT_BOOTSTRAP = ROOT / ".runtime" / "agent_bootstrap.json"
PUBLIC_AGENT_BOOTSTRAP = ROOT / "docs" / "agent_bootstrap.example.json"
HISTORICAL_POINTERS = {
    ROOT / "交接总结-工具站重构产品资料库瘦身-2026-06-17.md": (
        ROOT / "docs" / "archive" / "交接总结-工具站重构产品资料库瘦身-2026-06-17.md"
    ),
    ROOT / "网站重构执行计划-Codex修订版.md": (
        ROOT / "docs" / "archive" / "网站重构执行计划-Codex修订版.md"
    ),
}
BLANKET_REVISE_FIRST_PATTERNS = (
    re.compile(r"(?:修改|改动|施工).{0,16}(?:必须|一律|绝对).{0,16}(?:先|首先).{0,16}final_revise", re.I),
    re.compile(r"(?:必须|一律|绝对).{0,16}(?:先|首先).{0,16}(?:在|进入).{0,16}final_revise", re.I),
    re.compile(r"期望路径必须是.{0,40}final_revise", re.I),
)
MARKDOWN_FENCE_OPEN = re.compile(r"^[ ]{0,3}(?P<marker>`{3,}|~{3,})")
MARKDOWN_BLOCKQUOTE = re.compile(r"^[ \t]{0,3}(?:>[ \t]{0,3})+")
HISTORICAL_QUOTE_MARKER = re.compile(
    r"^(?:(?:注|说明|备注|引用)[：:]\s*)?(?:以下(?:为|是)\s*)?"
    r"[\[【(（]?"
    r"(?:历史(?:规则|记录|说明|原文|引用)?|旧规则|旧版规则|原文|已归档|归档记录|"
    r"(?:该段|以下内容)?仅供追溯|当时规则|已经过期)"
    r"[\]】)）]?(?=$|[：:，,。；;\s])"
)
QUOTE_CURRENT_TRANSITION = re.compile(
    r"^(?:当前|现行|现在|今后|以后|后续|从此|本次|最新|新规则|强制要求|必须遵守)"
)
MARKDOWN_HEADING = re.compile(r"^(?P<marker>#{1,6})\s+(?P<title>.+?)\s*$")
EXPLICIT_HISTORICAL_SECTION = re.compile(r"历史(?:候选|线上|证据)")


def _bootstrap_contract_errors(bootstrap: dict) -> list[str]:
    """Return field labels only: private bootstrap values must never enter logs."""
    errors = []
    read_order = bootstrap.get("recommended_read_order")
    if not isinstance(read_order, list) or len(read_order) < 6 or not all(isinstance(x, str) for x in read_order):
        errors.append("recommended_read_order.structure")
    else:
        for valid, label in (
            ("正式 checkout" in read_order[0], "formal_checkout_first"),
            (re.search(r"HEAD.*status.*origin.*upstream", read_order[1]), "git_before_edit"),
            ("受控文件清单" in read_order[2], "controlled_scope_before_edit"),
            ("敏感配置" not in " ".join(read_order[:3]), "no_early_sensitive_read"),
        ):
            if not valid:
                errors.append(f"recommended_read_order.{label}")
    root = bootstrap.get("project_root")
    governance = bootstrap.get("release_governance")
    governance = governance if isinstance(governance, dict) else {}
    if not isinstance(root, str) or not Path(root).is_absolute() or governance.get("authority") != root:
        errors.append("release_governance.authority")
    final_revise = governance.get("final_revise")
    final_revise = final_revise if isinstance(final_revise, dict) else {}
    if final_revise.get("mode") != "fail_closed":
        errors.append("release_governance.final_revise.mode")
    required = final_revise.get("required")
    if not isinstance(required, list) or len(required) < 4 or not all(isinstance(x, str) and x for x in required):
        errors.append("release_governance.final_revise.required")
    sensitive = bootstrap.get("sensitive_config_access")
    sensitive = sensitive if isinstance(sensitive, dict) else {}
    if sensitive.get("mode") != "minimum_required_only":
        errors.append("sensitive_config_access.mode")
    if sensitive.get("never_first_read") is not True:
        errors.append("sensitive_config_access.never_first_read")
    return errors


def _table_number(document: str, label: str) -> int:
    match = re.search(rf"^\| {re.escape(label)} \| ([0-9,]+)(?: 行)? \|", document, re.MULTILINE)
    if not match:
        raise AssertionError(f"CURRENT_STATE 缺少可解析指标: {label}")
    return int(match.group(1).replace(",", ""))


def _without_fenced_code(lines: list[str]) -> list[str]:
    """Remove fenced blocks before any blockquote marker is interpreted."""

    prose: list[str] = []
    fence_character = ""
    fence_length = 0
    for line in lines:
        if fence_character:
            closing_fence = re.compile(
                rf"^[ ]{{0,3}}{re.escape(fence_character)}{{{fence_length},}}[ \t]*$"
            )
            if closing_fence.match(line):
                fence_character = ""
                fence_length = 0
            continue

        opening_fence = MARKDOWN_FENCE_OPEN.match(line)
        if opening_fence:
            marker = opening_fence.group("marker")
            fence_character = marker[0]
            fence_length = len(marker)
            continue

        prose.append(line)
    return prose


def _normalized_quote_line(line: str) -> str:
    normalized = line.strip()
    normalized = re.sub(r"^(?:#{1,6}|[-+*])\s*", "", normalized)
    return re.sub(r"[*_`~]", "", normalized).strip()


def _current_quote_lines(quoted_lines: list[str]) -> list[str]:
    """Apply the ordered historical-to-current state machine to one quote block."""

    prose_lines = _without_fenced_code(quoted_lines)
    first_nonempty = next(
        (index for index, line in enumerate(prose_lines) if _normalized_quote_line(line)),
        None,
    )
    if first_nonempty is None:
        return []

    first_line = _normalized_quote_line(prose_lines[first_nonempty])
    if not HISTORICAL_QUOTE_MARKER.search(first_line):
        return prose_lines

    # The first historical marker line is always archived prose. A transition
    # may resume current policy only from a later line, never from that marker.
    for index in range(first_nonempty + 1, len(prose_lines)):
        normalized_line = _normalized_quote_line(prose_lines[index])
        if QUOTE_CURRENT_TRANSITION.search(normalized_line):
            return prose_lines[index:]
    return []


def _governance_prose(document: str) -> str:
    """Return current prose while excluding examples and historical quotations."""

    lines = _without_fenced_code(document.splitlines())
    prose: list[str] = []
    line_index = 0
    while line_index < len(lines):
        if not MARKDOWN_BLOCKQUOTE.match(lines[line_index]):
            prose.append(lines[line_index])
            line_index += 1
            continue

        quoted_lines: list[str] = []
        while line_index < len(lines) and MARKDOWN_BLOCKQUOTE.match(lines[line_index]):
            quoted_lines.append(MARKDOWN_BLOCKQUOTE.sub("", lines[line_index], count=1))
            line_index += 1

        prose.extend(_current_quote_lines(quoted_lines))

    return "\n".join(prose)


def _blanket_revise_first_findings(document: str) -> list[str]:
    prose = _governance_prose(document)
    return [pattern.pattern for pattern in BLANKET_REVISE_FIRST_PATTERNS if pattern.search(prose)]


def _without_explicit_historical_sections(document: str) -> str:
    """Remove dated history sections without treating ``全历史`` as archived."""

    current_lines: list[str] = []
    skipped_heading_level: int | None = None
    for line in document.splitlines():
        heading = MARKDOWN_HEADING.match(line)
        heading_level = len(heading.group("marker")) if heading else None

        if skipped_heading_level is not None:
            if heading_level is None or heading_level > skipped_heading_level:
                continue
            skipped_heading_level = None

        if heading and EXPLICIT_HISTORICAL_SECTION.search(heading.group("title")):
            skipped_heading_level = heading_level
            continue

        current_lines.append(line)
    return "\n".join(current_lines)


def _formal_menu_leaf_counts() -> tuple[int, Counter[str]]:
    tree = build_formal_q8_menu_tree()
    counts: Counter[str] = Counter()

    def visit(nodes: list[dict[str, object]]) -> None:
        for node in nodes:
            children = node.get("data")
            if isinstance(children, list) and children:
                visit(children)
                continue
            node_type = str(node.get("type") or "")
            if node_type in {"module", "analysis", "customize"}:
                counts[node_type] += 1

    visit(tree)
    return len(tree), counts


def _readme_changxiang_section(document: str) -> str:
    start_marker = "畅想镜像推送是机器接口"
    end_marker = "个人263邮箱接入"
    start = document.index(start_marker)
    end = document.index(end_marker, start)
    return document[start:end]


class DocsConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.current_state = CURRENT_STATE.read_text(encoding="utf-8")
        cls.readme = README.read_text(encoding="utf-8")
        registry = json.loads(SCRIPT_REGISTRY.read_text(encoding="utf-8"))
        cls.scripts = [
            metadata
            for metadata in dict(registry.get("scripts") or {}).values()
            if isinstance(metadata, dict) and metadata.get("enabled") is True
        ]

    def test_current_state_catalog_and_script_counts_match_sources(self) -> None:
        standalone = [
            script
            for script in self.scripts
            if script.get("adapter_kind") != "existing_tool" and script.get("subsection") != "salary"
        ]
        self.assertEqual(_table_number(self.current_state, "正式网页工具"), len(TOOL_CATALOG))
        self.assertEqual(_table_number(self.current_state, "获批共享脚本"), len(self.scripts))
        self.assertEqual(_table_number(self.current_state, "独立脚本入口"), len(standalone))

    def test_current_state_route_and_template_counts_match_sources(self) -> None:
        route_snapshot = json.loads(ROUTE_SNAPSHOT.read_text(encoding="utf-8"))
        template_count = sum(1 for path in TEMPLATES.glob("*.html") if path.is_file())
        self.assertEqual(_table_number(self.current_state, "路由快照 endpoint"), len(route_snapshot))
        self.assertEqual(_table_number(self.current_state, "Jinja 模板"), template_count)
        for repeated in re.findall(r"(?:共|当前)\s*(\d+)\s*个 endpoint", self.current_state):
            self.assertEqual(int(repeated), len(route_snapshot), "正文重复 endpoint 数与路由快照矛盾")

    def test_current_runtime_docs_match_version_pins(self) -> None:
        python_version = (ROOT / ".python-version").read_text().strip()
        for document in (self.readme, self.current_state):
            pins = re.findall(r"精确锁定为 (\d+\.\d+\.\d+)", document)
            self.assertTrue(pins)
            self.assertTrue(all(value == python_version for value in pins))
            self.assertIn("requirements-hashed.txt", document)
        report = (ROOT / "docs/ai_question_answer_optimization_20260909.md").read_text()
        self.assertNotIn("尚未发布", report)
        self.assertIn("当时证据", report)

    def test_readme_summary_matches_current_state(self) -> None:
        expected = (
            _table_number(self.current_state, "正式网页工具"),
            _table_number(self.current_state, "获批共享脚本"),
            _table_number(self.current_state, "独立脚本入口"),
        )
        match = re.search(
            r"正式网页工具：(?P<tools>\d+) 个.*?共享脚本 Manifest：(?P<scripts>\d+) 个获批脚本，其中 (?P<standalone>\d+) 个作为独立脚本工具显示",
            self.readme,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "README 顶部缺少工具/脚本统一摘要")
        assert match is not None
        actual = tuple(int(match.group(name)) for name in ("tools", "scripts", "standalone"))
        self.assertEqual(actual, expected)




    def test_root_historical_docs_are_short_archive_pointers(self) -> None:
        for pointer_path, archive_path in HISTORICAL_POINTERS.items():
            with self.subTest(document=pointer_path.name):
                pointer = pointer_path.read_text(encoding="utf-8")
                archive = archive_path.read_text(encoding="utf-8")
                self.assertLessEqual(len(pointer.splitlines()), 12)
                self.assertIn("docs/archive/", pointer)
                self.assertIn(archive_path.name, pointer)
                self.assertIn("PROJECT_CONTEXT.md", pointer)
                self.assertIn("docs/CURRENT_STATE.md", pointer)
                self.assertGreater(len(archive.splitlines()), 100)
                self.assertIn("历史", "\n".join(archive.splitlines()[:5]))

    def test_current_markdown_never_requires_blanket_revise_first(self) -> None:
        for directory, subdirs, names in os.walk(ROOT, followlinks=False):
            parent = Path(directory)
            subdirs[:] = [name for name in subdirs
                          if name not in {".git", ".venv", ".runtime", "output", "outputs"}
                          and not (parent / name).is_symlink()
                          and (parent / name).relative_to(ROOT).parts[:2] != ("docs", "archive")]
            for name in names:
                if not name.endswith(".md"):
                    continue
                path = parent / name
                content = path.read_text(encoding="utf-8")
                with self.subTest(document=str(path.relative_to(ROOT))):
                    self.assertEqual(_blanket_revise_first_findings(content), [])

    def test_blanket_revise_first_is_rejected_in_current_prose(self) -> None:
        current_instruction = "所有修改必须先在 final_revise 完成，然后才能进入正式目录。"
        self.assertNotEqual(_blanket_revise_first_findings(current_instruction), [])

    def test_historical_blockquote_is_not_current_policy(self) -> None:
        historical_quote = """
> **历史原文**：所有修改必须先在 final_revise 完成。
> > 旧检查项：期望路径必须是 local-tools-portal_final_revise。
"""
        self.assertEqual(_blanket_revise_first_findings(historical_quote), [])

    def test_fenced_examples_are_not_current_policy(self) -> None:
        fenced_examples = """
```markdown
所有修改必须先在 final_revise 完成。
```

~~~~text
期望路径必须是 local-tools-portal_final_revise。
~~~~
"""
        self.assertEqual(_blanket_revise_first_findings(fenced_examples), [])

    def test_quote_like_fences_inside_original_fences_do_not_close_them(self) -> None:
        cases = {
            "backtick_outer": """
````markdown
> ```
> 所有修改必须先在 final_revise 完成。
> ~~~~
````
""",
            "tilde_outer": """
~~~~text
> ~~~
> 期望路径必须是 local-tools-portal_final_revise。
> ```
~~~~
""",
        }
        for label, fenced_example in cases.items():
            with self.subTest(label=label):
                self.assertEqual(_blanket_revise_first_findings(fenced_example), [])

    def test_active_single_and_nested_blockquote_admonitions_are_scanned(self) -> None:
        cases = {
            "single": "> 注意：所有修改必须先在 final_revise 完成。",
            "nested": "> > 强制要求：期望路径必须是 local-tools-portal_final_revise。",
            "current_comparison": "> 与历史记录相比，当前修改必须先在 final_revise 完成。",
        }
        for label, active_admonition in cases.items():
            with self.subTest(label=label):
                self.assertNotEqual(_blanket_revise_first_findings(active_admonition), [])

    def test_current_prose_after_historical_quote_is_scanned(self) -> None:
        historical_then_current = """
> 历史原文：所有修改必须先在 final_revise 完成。
> 该段仅供追溯。

当前要求：所有修改必须先在 final_revise 完成。
"""
        self.assertNotEqual(_blanket_revise_first_findings(historical_then_current), [])

    def test_historical_and_current_signals_in_same_quote_are_scanned(self) -> None:
        mixed_quote = """
> 历史原文：旧流程曾要求先进入 revise 副本。
> 当前强制要求：所有修改必须先在 final_revise 完成。
"""
        self.assertNotEqual(_blanket_revise_first_findings(mixed_quote), [])

    def test_ordered_quote_state_machine_redteam_cases(self) -> None:
        cases = {
            "historical_marker_owns_same_line_current": (
                "> \n> 历史原文：当前所有修改必须先在 final_revise 完成。",
                False,
            ),
            "historical_marker_owns_same_line_now": (
                "> 旧规则：现在所有修改必须先在 final_revise 完成。",
                False,
            ),
            "later_current_transition_resumes": (
                "> 历史原文：旧流程仅供追溯。\n> 当前所有修改必须先在 final_revise 完成。",
                True,
            ),
            "later_future_transition_resumes": (
                "> 已归档：旧流程仅供追溯。\n> 今后所有修改必须先在 final_revise 完成。",
                True,
            ),
            "late_history_cannot_hide_active_first_line": (
                "> 所有修改必须先在 final_revise 完成。\n> 历史原文：这段已经归档。",
                True,
            ),
        }
        for label, (quote, should_find) in cases.items():
            with self.subTest(label=label):
                findings = _blanket_revise_first_findings(quote)
                self.assertEqual(bool(findings), should_find)

    def test_public_agent_bootstrap_contract_enforces_safe_onboarding_order(self) -> None:
        bootstrap = json.loads(PUBLIC_AGENT_BOOTSTRAP.read_text(encoding="utf-8"))
        self.assertEqual(_bootstrap_contract_errors(bootstrap), [])
        self.assertEqual(set(bootstrap), {
            "project_root", "recommended_read_order", "release_governance", "sensitive_config_access",
        })
        context = (ROOT / "PROJECT_CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn("tracked `main/origin/main` 是发布事实源", context)
        self.assertIn("普通开发任务不要先读敏感配置", context)
        self.assertIn("只有云端任务才读取 `.runtime/agent_bootstrap.json`", context)

    def test_bootstrap_contract_rejects_unsafe_or_incomplete_configuration(self) -> None:
        example = json.loads(PUBLIC_AGENT_BOOTSTRAP.read_text(encoding="utf-8"))
        mutations = (
            (("recommended_read_order",), [], "recommended_read_order.structure"),
            (("recommended_read_order",), ["先读敏感配置", *example["recommended_read_order"][1:]],
             "recommended_read_order.no_early_sensitive_read"),
            (("project_root",), None, "release_governance.authority"),
            (("release_governance", "authority"), "/synthetic/stale-copy", "release_governance.authority"),
            (("release_governance", "final_revise", "mode"), "fail_open", "release_governance.final_revise.mode"),
            (("release_governance", "final_revise", "required"), ["HEAD"], "release_governance.final_revise.required"),
            (("sensitive_config_access", "mode"), "read_everything", "sensitive_config_access.mode"),
            (("sensitive_config_access", "never_first_read"), False, "sensitive_config_access.never_first_read"),
        )
        for keys, value, expected in mutations:
            with self.subTest(field=".".join(keys)):
                mutated = deepcopy(example)
                node = mutated
                for key in keys[:-1]:
                    node = node[key]
                node[keys[-1]] = value
                self.assertIn(expected, _bootstrap_contract_errors(mutated))

    def test_private_bootstrap_is_opt_in_and_missing_input_fails(self) -> None:
        loader = unittest.TestLoader()
        discovered = {test.id() for test in load_tests(loader, unittest.TestSuite(), None)}
        self.assertFalse(any("PrivateAgentBootstrapTests" in name for name in discovered))
        self.assertIn(f"{__name__}.{type(self).__name__}.test_public_agent_bootstrap_contract_enforces_safe_onboarding_order", discovered)
        private_suite = loader.loadTestsFromTestCase(PrivateAgentBootstrapTests)
        with tempfile.TemporaryDirectory(prefix="missing-private-bootstrap-") as temporary_dir:
            with patch(f"{__name__}.AGENT_BOOTSTRAP", Path(temporary_dir) / "not-provided.json"):
                result = unittest.TestResult()
                private_suite.run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.skipped, [])


class PrivateAgentBootstrapTests(unittest.TestCase):
    """Optional operator-local check, explicitly selected outside release discovery."""

    def test_local_agent_bootstrap_enforces_safe_onboarding_order(self) -> None:
        self.assertTrue(AGENT_BOOTSTRAP.is_file(), "本机私有 bootstrap 不存在；发布契约使用公开 example 验证")
        bootstrap = json.loads(AGENT_BOOTSTRAP.read_text(encoding="utf-8"))
        self.assertEqual(_bootstrap_contract_errors(bootstrap), [])


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    return loader.loadTestsFromTestCase(DocsConsistencyTests)


if __name__ == "__main__":
    unittest.main()
