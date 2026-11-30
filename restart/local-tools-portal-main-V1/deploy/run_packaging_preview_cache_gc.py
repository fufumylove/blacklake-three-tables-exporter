"""Run packaging-preview cache maintenance without importing the Flask app."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from portal_tools.packaging_approval.pdf_metadata import pdf_source_fingerprint
from portal_tools.packaging_approval.preview_cache import (
    PREVIEW_CACHE_SCHEMA,
    PreviewCacheKey,
    build_preview_cache_name,
    resolve_version_source_path,
)
from portal_tools.packaging_approval.preview_cache_gc import (
    PreviewCacheGcPolicy,
    cleanup_preview_cache,
)


def _runtime_root() -> Path:
    configured = os.getenv("PORTAL_RUNTIME_DIR", "").strip()
    return Path(configured).expanduser() if configured else PROJECT_ROOT / ".runtime"


def _read_version_catalog(db_path: Path) -> dict[int, dict[str, object]] | None:
    """Read only the fields needed for cache identity without migrating SQLite."""

    try:
        linked = db_path.lstat()
        if not stat.S_ISREG(linked.st_mode) or stat.S_ISLNK(linked.st_mode):
            return None
        connection = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=10,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            rows = connection.execute(
                "SELECT id, stored_relpath FROM packaging_versions"
            ).fetchall()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return None
    return {
        int(row["id"]): {
            "id": int(row["id"]),
            "stored_relpath": str(row["stored_relpath"] or ""),
        }
        for row in rows
    }


def _current_generation_resolver(
    *,
    versions: dict[int, dict[str, object]] | None,
    files_dir: Path,
):
    def resolve(cache_key: PreviewCacheKey) -> bool | None:
        if cache_key.schema != PREVIEW_CACHE_SCHEMA or versions is None:
            return None
        version = versions.get(cache_key.version_id)
        if version is None:
            return False
        source_path = resolve_version_source_path(
            files_dir,
            version.get("stored_relpath"),
        )
        if source_path is None or not source_path.is_file():
            return None
        source_fingerprint = pdf_source_fingerprint(source_path)
        if source_fingerprint is None:
            return None
        expected_name = build_preview_cache_name(
            version,
            page_number=cache_key.page_number,
            cache_kind=cache_key.cache_kind,
            cache_setting=cache_key.cache_setting,
            source_fingerprint=source_fingerprint,
        )
        return expected_name == cache_key.name if expected_name is not None else None

    return resolve


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely collect stale packaging-preview cache files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report eligible files without deleting them",
    )
    parser.add_argument("--stale-days", type=int, default=30)
    parser.add_argument("--soft-max-mb", type=int, default=2048)
    parser.add_argument("--capacity-min-age-hours", type=int, default=1)
    parser.add_argument("--transient-min-age-hours", type=int, default=1)
    parser.add_argument("--max-entries", type=int, default=100_000)
    parser.add_argument("--max-deletions", type=int, default=10_000)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        policy = PreviewCacheGcPolicy(
            stale_after_seconds=int(arguments.stale_days) * 24 * 60 * 60,
            soft_max_bytes=int(arguments.soft_max_mb) * 1024 * 1024,
            capacity_min_age_seconds=int(arguments.capacity_min_age_hours) * 60 * 60,
            transient_min_age_seconds=int(arguments.transient_min_age_hours) * 60 * 60,
            max_entries=int(arguments.max_entries),
            max_deletions=int(arguments.max_deletions),
        )
    except (TypeError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "cache_gc_configuration_valid": False,
                    "error": str(exc),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2

    runtime_root = _runtime_root()
    packaging_root = runtime_root / "packaging_approval"
    preview_dir = packaging_root / "previews"
    versions = _read_version_catalog(packaging_root / "packaging_approval.db")
    result = cleanup_preview_cache(
        preview_dir,
        current_generation_resolver=_current_generation_resolver(
            versions=versions,
            files_dir=packaging_root / "files",
        ),
        policy=policy,
        dry_run=bool(arguments.dry_run),
    )
    payload = result.as_payload()
    payload.update(
        {
            "cache_gc_configuration_valid": True,
            "cache_gc_version_catalog_ready": versions is not None,
            "cache_gc_busy": not result.lock_acquired,
        }
    )
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    if (
        versions is None
        or result.scan_truncated
        or result.filesystem_errors > 0
        or result.resolver_errors > 0
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
