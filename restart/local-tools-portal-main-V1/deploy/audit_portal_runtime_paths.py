#!/usr/bin/env python3
"""Verify that every application-owned persistent path stays under runtime.

The audit imports the Flask composition root only after setting
``PORTAL_RUNTIME_DIR``.  It does not initialize stores, start workers, or write
any files.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Mapping


MUTABLE_PATH_SUFFIXES = (
    "_ADDRESS_BOOK_PATH",
    "_ARCHIVE_DIR",
    "_ASSET_DIR",
    "_ATTACHMENT_DIR",
    "_CACHE_DIR",
    "_DB_PATH",
    "_FILE_DIR",
    "_INBOX_DIR",
    "_KNOWLEDGE_PATH",
    "_LATEST_PATH",
    "_LOCK_PATH",
    "_LOG_PATH",
    "_MAP_PATH",
    "_MARKINGS_PATH",
    "_PREVIEW_DIR",
    "_RESULT_DIR",
    "_STATE_DIR",
    "_STATUS_PATH",
    "_TEMPLATE_PATH",
    "_THUMB_DIR",
    "_UPLOAD_DIR",
)
EXACT_MUTABLE_PATH_NAMES = frozenset(
    {
        "AGENT_BOOTSTRAP_PATH",
        "PACKAGING_REFERENCE_DIR",
        "RUNTIME_DIR",
    }
)
READ_ONLY_PATH_MARKERS = ("_SEED_", "_SCRIPT_")
# These independent features use runtime/auth and runtime/changxiang_sales_import;
# their names do not make them part of the Q8 mirror's on-disk subtree.
SEPARATE_CHANGXIANG_FEATURE_PATHS = frozenset({
    "CHANGXIANG_AI_CONVERSATION_DB_PATH",
    "CHANGXIANG_SALES_IMPORT_STATE_DIR",
})


def _is_path_candidate(name: str, value: object) -> bool:
    if not isinstance(value, Path):
        return False
    if any(marker in name for marker in READ_ONLY_PATH_MARKERS):
        return False
    return name in EXACT_MUTABLE_PATH_NAMES or name.endswith(
        MUTABLE_PATH_SUFFIXES
    )


def mutable_path_constants(
    namespace: Mapping[str, object],
) -> dict[str, Path]:
    return {
        name: value
        for name, value in namespace.items()
        if _is_path_candidate(name, value)
    }


def _absolute_without_resolving(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def path_is_within(path: Path, root: Path) -> bool:
    absolute_path = _absolute_without_resolving(path)
    absolute_root = _absolute_without_resolving(root)
    try:
        absolute_path.relative_to(absolute_root)
        absolute_path.resolve().relative_to(absolute_root.resolve())
    except (ValueError, OSError, RuntimeError):
        return False
    return True


def audit_namespace(
    namespace: Mapping[str, object],
    *,
    expected_runtime_dir: Path,
) -> dict[str, object]:
    expected = _absolute_without_resolving(expected_runtime_dir)
    expected_changxiang_root = expected / "changxiang_mirror"
    candidates = mutable_path_constants(namespace)
    runtime_value = candidates.get("RUNTIME_DIR")
    failures: list[dict[str, str]] = []
    if runtime_value is None:
        failures.append(
            {"name": "RUNTIME_DIR", "reason": "composition root missing runtime"}
        )
    elif _absolute_without_resolving(runtime_value) != expected:
        failures.append(
            {
                "name": "RUNTIME_DIR",
                "reason": "does not match PORTAL_RUNTIME_DIR",
            }
        )
    for name, path in sorted(candidates.items()):
        if not path_is_within(path, expected):
            failures.append(
                {
                    "name": name,
                    "reason": "persistent path escapes PORTAL_RUNTIME_DIR",
                }
            )
    changxiang_paths = tuple(
        name for name in candidates if name.startswith("CHANGXIANG_")
        and name not in SEPARATE_CHANGXIANG_FEATURE_PATHS
    )
    if not changxiang_paths:
        failures.append(
            {
                "name": "CHANGXIANG_*",
                "reason": "no Changxiang persistent paths were discovered",
            }
        )
    for name in sorted(changxiang_paths):
        path = candidates[name]
        if not path_is_within(path, expected_changxiang_root):
            failures.append(
                {
                    "name": name,
                    "reason": (
                        "Changxiang persistent path escapes "
                        "PORTAL_RUNTIME_DIR/changxiang_mirror"
                    ),
                }
            )
    return {
        "ok": not failures,
        "runtime_dir": str(expected),
        "changxiang_root": str(expected_changxiang_root),
        "persistent_path_count": len(candidates),
        "changxiang_path_count": len(changxiang_paths),
        "failures": failures,
        "paths": {
            name: str(_absolute_without_resolving(path))
            for name, path in sorted(candidates.items())
        },
    }


def import_portal_app(
    *,
    project_root: Path,
    runtime_dir: Path,
) -> ModuleType:
    root = _absolute_without_resolving(project_root)
    if not (root / "app.py").is_file():
        raise RuntimeError(f"project root does not contain app.py: {root}")
    os.environ["PORTAL_RUNTIME_DIR"] = str(
        _absolute_without_resolving(runtime_dir)
    )
    os.environ.setdefault(
        "PORTAL_SECRET_KEY",
        "runtime-path-audit-only-not-for-production",
    )
    os.environ.setdefault("CHANGXIANG_AUTO_SYNC", "false")
    sys.path.insert(0, str(root))
    try:
        return importlib.import_module("app")
    finally:
        try:
            sys.path.remove(str(root))
        except ValueError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "只读验证 app.py 中所有持久路径均位于 PORTAL_RUNTIME_DIR。"
        )
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    parser.add_argument(
        "--runtime-dir",
        type=Path,
        default=Path(
            os.environ.get(
                "PORTAL_RUNTIME_DIR",
                "/var/lib/local-tools-portal",
            )
        ),
    )
    args = parser.parse_args(argv)
    try:
        portal_app = import_portal_app(
            project_root=args.project_root,
            runtime_dir=args.runtime_dir,
        )
        result = audit_namespace(
            vars(portal_app),
            expected_runtime_dir=args.runtime_dir,
        )
    except Exception as exc:
        result = {
            "ok": False,
            "runtime_dir": str(args.runtime_dir),
            "failures": [
                {
                    "name": exc.__class__.__name__,
                    "reason": str(exc),
                }
            ],
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
