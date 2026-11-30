"""Select release checks from actual source differences, never caller labels."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.verify_release_candidate import _scan_source_tree, _sha256_file

COMMON = ("tests.test_secret_hygiene", "tests.test_docs_consistency", "tests.test_baseline")
FAMILIES = {
    "changxiang": ("tests.test_changxiang_ai_query", "tests.test_changxiang_ai_context",
                   "tests.test_changxiang_ai_semantic_layer", "tests.test_changxiang_ai_general_agent",
                   "tests.test_changxiang_ai_natural_language_corpus"),
    "assistant": ("tests.test_assistant_chat",),
    "products": ("tests.test_product_library_lifecycle", "tests.test_product_library_write_security",
                 "tests.test_product_library_carousel"),
}
UI_FILES = {
    "templates/changxiang_ai_query.html": "changxiang",
    "templates/_changxiang_ai_landing.html": "changxiang",
    "static/changxiang_ai_query.css": "changxiang",
    "static/changxiang_ai_landing.css": "changxiang",
    "static/changxiang_ai_query.js": "changxiang",
    "templates/product_library.html": "products",
    "static/product_library.js": "products",
    "static/product_library.css": "products",
    "templates/index.html": "assistant",
    "static/assistant_chat.js": "assistant",
}
BUSINESS_PREFIXES = {
    "portal_tools/changxiang_ai_query/": "changxiang",
    "portal_tools/assistant_chat/": "assistant",
}


def changed_files(base: Path, candidate: Path) -> dict[str, str]:
    before = _scan_source_tree(base, allow_active_base_transients=True)
    after = _scan_source_tree(candidate, allow_active_base_transients=True)
    changes = {}
    for name in sorted(before.keys() | after.keys()):
        if name not in before:
            changes[name] = "added"
        elif name not in after:
            changes[name] = "removed"
        elif (before[name].st_mode != after[name].st_mode or
              before[name].st_size != after[name].st_size or
              _sha256_file(base / name) != _sha256_file(candidate / name)):
            changes[name] = "changed"
    return changes


def classify(changes: dict[str, str]) -> dict:
    selected = set(COMMON)
    selected.add("tests.test_standard_tool_template")
    scope = "ui"
    tests_changed = []
    for name, action in changes.items():
        if action == "removed" or name.endswith(("/routes.py", "/__init__.py")) or (action == "added" and name.startswith("portal_tools/")):
            return dict(scope="full", tests=[], reason="deleted file or routing/bootstrap change", changes=changes)
        if name.startswith("tests/test_") and name.endswith(".py"):
            tests_changed.append(name[:-3].replace("/", "."))
            continue
        family = UI_FILES.get(name)
        if not family:
            family = next((family for prefix, family in BUSINESS_PREFIXES.items()
                           if name.startswith(prefix) and name.endswith(".py")), None)
            if family:
                scope = "business"
        if family:
            selected.update(FAMILIES[family])
        elif name.startswith("docs/") and name.endswith(".md"):
            continue
        else:
            return dict(scope="full", tests=[], reason="shared or unmapped file", changes=changes)
    if any(name not in selected for name in tests_changed):
        return dict(scope="full", tests=[], reason="unmapped test change", changes=changes)
    return dict(scope=scope, tests=sorted(selected), reason="mapped source changes", changes=changes)


def reviewed_profile(base: Path, candidate: Path, changes: dict[str, str]) -> dict | None:
    """Accept only an exact reviewed delta; a stale plan cannot hide new changes."""
    profile_path = "deploy/reviewed_check_profile.json"
    path = candidate / profile_path
    if not path.is_file():
        return None
    profile = json.loads(path.read_text())
    expected = profile.get("changes", {})
    actual = {n: action for n, action in changes.items() if n != profile_path}
    if set(expected) != set(actual):
        return None
    for name, action in actual.items():
        entry = expected[name]
        if entry.get("action") != action:
            return None
        for root, key in ((base, "before"), (candidate, "after")):
            file = root / name
            digest = _sha256_file(file) if file.is_file() else None
            mode = (file.stat().st_mode & 0o777) if file.is_file() else None
            if entry.get(key) != digest or entry.get(key + "_mode") != mode:
                return None
    tests = profile.get("tests", [])
    if not tests or not set(COMMON).issubset(tests):
        return None
    if any(not isinstance(name, str) or not name.startswith("tests.test_")
           or not all(part.isidentifier() for part in name.split(".")) for name in tests):
        return None
    return dict(scope="scoped", tests=sorted(set(tests)), changes=changes,
                reason="exact reviewed source delta: " + str(profile.get("reason", "")))


def plan(base: Path, candidate: Path) -> dict:
    base = base.resolve(strict=True)
    candidate = candidate.resolve(strict=True)
    changes = changed_files(base, candidate)
    result = reviewed_profile(base, candidate, changes) or classify(changes)
    if any(not (candidate / (name.replace(".", "/") + ".py")).is_file()
           for name in result["tests"]):
        result.update(scope="full", tests=[], reason="required test missing")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "mode", "modules", "test"))
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, default=ROOT)
    args = parser.parse_args()
    result = plan(args.base, args.candidate)
    if args.action == "mode":
        print(result["scope"])
    elif args.action == "modules":
        print("\n".join(result["tests"]))
    elif args.action == "plan":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False), flush=True)
        test_args = result["tests"] + ["-q"] if result["scope"] != "full" else []
        return subprocess.run([sys.executable, str(args.candidate / "deploy/run_local_checks.py"),
                               *test_args], cwd=args.candidate, check=False).returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
