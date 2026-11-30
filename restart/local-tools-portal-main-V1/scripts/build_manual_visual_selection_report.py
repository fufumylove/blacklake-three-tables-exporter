from __future__ import annotations

"""Build and verify schema-v4 Codex full-library visual-review reports.

This module never invokes Matcher, an embedding service, or an external AI API.
It snapshots the current eligible product library and the actual bytes of every
current image, then binds a complete Codex review ledger to an immutable report
evidence package.
"""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterator, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portal_tools.product_matcher.selection_report_store import (
    SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
    SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES,
    SelectionReportError,
    canonical_selection_report_bytes,
    normalize_selection_report,
)


MANUAL_EVIDENCE_SCHEMA_VERSION = 1
MANUAL_RECIPE_SCHEMA_VERSION = 1
MANUAL_SNAPSHOT_SCHEMA_VERSION = 1
MANUAL_SELECTION_METHOD = "codex_conversation_full_library_visual_review"
MANUAL_ANALYSIS_ENGINE = "codex_conversation"
MANUAL_LEGACY_CONTEXT_POLICY = "reference_only_not_used_for_conclusions"
MANUAL_ALL_IMAGE_POLICY = "every_current_image"
MAX_RECIPE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_REVIEWS_PER_ENTITY = 500
_SHA256_RE_LENGTH = 64
_ENTITY_KINDS = {"product", "candidate_item"}
_DECISIONS = {"selected", "rejected", "unreviewable"}
_IMAGE_REVIEW_STATUSES = {"reviewed", "unreadable", "missing"}
_EVIDENCE_KEYS = {
    "schema_version",
    "review_run_id",
    "source_document",
    "analysis_engine",
    "external_ai_used",
    "embedding_used",
    "legacy_context_policy",
    "analysis_rubric",
    "library_manifest",
    "image_manifest",
    "review_ledger",
}
_LIBRARY_ROW_KEYS = {
    "entity_kind",
    "entity_id",
    "lifecycle_status",
    "entity_snapshot",
    "entity_snapshot_sha256",
}
_IMAGE_ROW_KEYS = {
    "asset_key",
    "entity_kind",
    "entity_id",
    "asset_id",
    "asset_role",
    "original_name",
    "stored_relpath",
    "mimetype",
    "sort_order",
    "declared_size_bytes",
    "actual_size_bytes",
    "declared_sha256",
    "content_sha256",
    "file_status",
}
_LEDGER_ROW_KEYS = {
    "entity_kind",
    "entity_id",
    "decision",
    "conclusion",
    "trend_keys",
    "reasons",
    "differences",
    "image_reviews",
    "report_item",
    "record_sha256",
}
_RECIPE_LEDGER_ROW_KEYS = _LEDGER_ROW_KEYS - {"record_sha256"}
_IMAGE_REVIEW_KEYS = {"asset_key", "status"}
_REPORT_ITEM_KEYS = {
    "position",
    "priority",
    "display_label",
    "category_hint",
    "evidence_pages",
    "tags",
}
_RUBRIC_KEYS = {"version", "all_image_policy", "criteria"}
_RECIPE_KEYS = {
    "schema_version",
    "review_run_id",
    "thread_ref",
    "reviewer",
    "reviewed_at",
    "selection_policy",
    "source_document",
    "confirmed_signals",
    "trend_filters",
    "report_id",
    "title",
    "subtitle",
    "summary",
    "created_at",
    "comparison_groups",
    "analysis_engine",
    "external_ai_used",
    "embedding_used",
    "legacy_context_policy",
    "analysis_rubric",
    "expected_library_manifest_sha256",
    "expected_image_manifest_sha256",
    "reviews",
}


class ManualVisualReportBuildError(ValueError):
    pass


def _canonical_bytes(value: object) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ManualVisualReportBuildError("JSON 含不可规范化值。") from exc


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _is_sha256(value: object, *, allow_empty: bool = False) -> bool:
    text = str(value or "")
    if allow_empty and not text:
        return True
    return (
        len(text) == _SHA256_RE_LENGTH
        and text == text.lower()
        and all(character in "0123456789abcdef" for character in text)
    )


def _text(value: object, *, field: str, limit: int, required: bool = False) -> str:
    normalized = " ".join(str(value or "").strip().split())
    if required and not normalized:
        raise ManualVisualReportBuildError(f"{field} 不能为空。")
    if len(normalized) > limit:
        raise ManualVisualReportBuildError(f"{field} 超过 {limit} 个字符。")
    return normalized


def _strings(
    value: object,
    *,
    field: str,
    minimum: int = 0,
    maximum: int = 40,
    item_limit: int = 500,
) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ManualVisualReportBuildError(f"{field} 必须是数组。")
    if len(value) < minimum or len(value) > maximum:
        raise ManualVisualReportBuildError(
            f"{field} 必须包含 {minimum} 到 {maximum} 项。"
        )
    result: list[str] = []
    seen: set[str] = set()
    for raw in value:
        item = _text(raw, field=field, limit=item_limit, required=True)
        marker = item.casefold()
        if marker in seen:
            raise ManualVisualReportBuildError(f"{field} 不能重复。")
        seen.add(marker)
        result.append(item)
    return result


def _nonnegative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool):
        raise ManualVisualReportBuildError(f"{field} 无效。")
    try:
        normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ManualVisualReportBuildError(f"{field} 无效。") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ManualVisualReportBuildError(f"{field} 无效。")
    if normalized < 0 or normalized > 2_147_483_647:
        raise ManualVisualReportBuildError(f"{field} 无效。")
    return normalized


def _entity_id(value: object, *, entity_kind: str, field: str) -> str:
    if entity_kind == "candidate_item":
        try:
            return str(uuid.UUID(str(value or "")))
        except (ValueError, AttributeError) as exc:
            raise ManualVisualReportBuildError(f"{field} 必须是候选 UUID。") from exc
    if isinstance(value, bool):
        raise ManualVisualReportBuildError(f"{field} 必须是正式产品正整数 ID。")
    try:
        numeric = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ManualVisualReportBuildError(f"{field} 必须是正式产品正整数 ID。") from exc
    if numeric < 1:
        raise ManualVisualReportBuildError(f"{field} 必须是正式产品正整数 ID。")
    return str(numeric)


def _source_document(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != {"name", "sha256", "page_count"}:
        raise ManualVisualReportBuildError("source_document 字段无效。")
    name = Path(
        _text(value.get("name"), field="source_document.name", limit=240, required=True)
        .replace("\\", "/")
    ).name
    digest = str(value.get("sha256") or "")
    if not name or not _is_sha256(digest):
        raise ManualVisualReportBuildError("source_document 名称或 SHA-256 无效。")
    pages = _nonnegative_int(value.get("page_count"), field="source_document.page_count")
    if pages < 1 or pages > 80:
        raise ManualVisualReportBuildError("source_document.page_count 必须在 1 到 80 之间。")
    return {"name": name, "sha256": digest, "page_count": pages}


def _analysis_rubric(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _RUBRIC_KEYS:
        raise ManualVisualReportBuildError("analysis_rubric 字段无效。")
    policy = _text(
        value.get("all_image_policy"),
        field="analysis_rubric.all_image_policy",
        limit=80,
        required=True,
    )
    if policy != MANUAL_ALL_IMAGE_POLICY:
        raise ManualVisualReportBuildError("analysis_rubric 必须采用 every_current_image。")
    return {
        "version": _text(
            value.get("version"),
            field="analysis_rubric.version",
            limit=120,
            required=True,
        ),
        "all_image_policy": policy,
        "criteria": _strings(
            value.get("criteria"),
            field="analysis_rubric.criteria",
            minimum=1,
            maximum=40,
            item_limit=240,
        ),
    }


def _read_regular_bytes(path: Path, *, label: str, max_bytes: int) -> bytes:
    try:
        before = path.lstat()
    except FileNotFoundError as exc:
        raise ManualVisualReportBuildError(f"{label}不存在：{path}") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or int(before.st_nlink) != 1
        or int(before.st_size) > max_bytes
    ):
        raise ManualVisualReportBuildError(f"{label}必须是大小受限的单链接普通文件。")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened = os.fstat(descriptor)
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            or not stat.S_ISREG(opened.st_mode)
            or int(opened.st_nlink) != 1
        ):
            raise ManualVisualReportBuildError(f"{label}读取前发生变化。")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(descriptor)
        if (
            (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or not stat.S_ISREG(after.st_mode)
            or int(after.st_nlink) != 1
        ):
            raise ManualVisualReportBuildError(f"{label}读取时发生变化。")
    finally:
        os.close(descriptor)
    payload = b"".join(chunks)
    if len(payload) != int(before.st_size) or len(payload) > max_bytes:
        raise ManualVisualReportBuildError(f"{label}读取长度无效。")
    return payload


def _load_json(path: Path, *, label: str, max_bytes: int = MAX_RECIPE_BYTES) -> dict[str, object]:
    try:
        value = json.loads(_read_regular_bytes(path, label=label, max_bytes=max_bytes).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManualVisualReportBuildError(f"{label}不是有效 UTF-8 JSON。") from exc
    if not isinstance(value, dict):
        raise ManualVisualReportBuildError(f"{label}必须是 JSON 对象。")
    return value


@contextmanager
def _read_only_connection(path: Path) -> Iterator[sqlite3.Connection]:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise ManualVisualReportBuildError(f"产品资料库不存在：{path}") from exc
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise ManualVisualReportBuildError("产品资料库必须是普通 SQLite 文件。")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _asset_root(path: Path) -> Path:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise ManualVisualReportBuildError("产品图片根目录不存在。") from exc
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise ManualVisualReportBuildError("产品图片根目录必须是非符号链接目录。")
    return path.resolve(strict=True)


def _safe_asset_path(root: Path, stored_relpath: object) -> Path:
    raw = str(stored_relpath or "")
    pure = PurePosixPath(raw)
    if (
        not raw
        or pure.is_absolute()
        or "\\" in raw
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise ManualVisualReportBuildError(f"图片 stored_relpath 无效：{raw!r}。")
    current = root
    for part in pure.parts[:-1]:
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            return root.joinpath(*pure.parts)
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
            raise ManualVisualReportBuildError(f"图片路径包含不安全目录：{raw}。")
    return root.joinpath(*pure.parts)


def _hash_asset(root: Path, stored_relpath: object) -> tuple[str, int, str]:
    path = _safe_asset_path(root, stored_relpath)
    try:
        before = path.lstat()
    except FileNotFoundError:
        return "missing", 0, ""
    if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise ManualVisualReportBuildError(f"图片不是安全普通文件：{stored_relpath}。")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    digest = hashlib.sha256()
    total = 0
    try:
        opened = os.fstat(descriptor)
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            or not stat.S_ISREG(opened.st_mode)
        ):
            raise ManualVisualReportBuildError(f"图片读取前发生变化：{stored_relpath}。")
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
        after = os.fstat(descriptor)
        if (
            (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or total != int(opened.st_size)
        ):
            raise ManualVisualReportBuildError(f"图片读取时发生变化：{stored_relpath}。")
    finally:
        os.close(descriptor)
    return "available", total, digest.hexdigest()


def _snapshot_record(value: Mapping[str, object]) -> tuple[dict[str, object], str]:
    snapshot = dict(value)
    return snapshot, _digest(snapshot)


def build_library_image_manifests(
    *, product_db_path: Path, asset_root: Path
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    trusted_root = _asset_root(Path(asset_root))
    library: list[dict[str, object]] = []
    images: list[dict[str, object]] = []
    try:
        with _read_only_connection(Path(product_db_path)) as connection:
            product_rows = connection.execute(
                """
                SELECT id, keycode, barcode, name_zh, name_en, material, price,
                       lifecycle_status, category_id, category_source, is_active,
                       updated_at
                FROM products
                WHERE is_active = 1 AND lifecycle_status IN ('sampling', 'shipped')
                ORDER BY id
                """
            ).fetchall()
            candidate_rows = connection.execute(
                """
                SELECT id, content_hash, grouping_kind, category_id, category_source,
                       category_confidence, status, created_at, updated_at
                FROM candidate_items WHERE status = 'active' ORDER BY id
                """
            ).fetchall()
            for row in product_rows:
                snapshot, snapshot_digest = _snapshot_record(dict(row))
                entity_id = str(int(row["id"]))
                library.append(
                    {
                        "entity_kind": "product",
                        "entity_id": entity_id,
                        "lifecycle_status": str(row["lifecycle_status"]),
                        "entity_snapshot": snapshot,
                        "entity_snapshot_sha256": snapshot_digest,
                    }
                )
                asset_rows = connection.execute(
                    """
                    SELECT id, asset_type, original_name, stored_relpath, mimetype,
                           size_bytes, sha256, sort_order
                    FROM product_assets
                    WHERE product_id = ? AND asset_type = 'image'
                    ORDER BY sort_order, id
                    """,
                    (int(row["id"]),),
                ).fetchall()
                for asset in asset_rows:
                    images.append(
                        _image_manifest_row(
                            trusted_root,
                            entity_kind="product",
                            entity_id=entity_id,
                            asset_id=str(int(asset["id"])),
                            asset_role=str(asset["asset_type"] or "image"),
                            row=dict(asset),
                        )
                    )
            for row in candidate_rows:
                snapshot, snapshot_digest = _snapshot_record(dict(row))
                entity_id = str(uuid.UUID(str(row["id"])))
                library.append(
                    {
                        "entity_kind": "candidate_item",
                        "entity_id": entity_id,
                        "lifecycle_status": "candidate_item",
                        "entity_snapshot": snapshot,
                        "entity_snapshot_sha256": snapshot_digest,
                    }
                )
                asset_rows = connection.execute(
                    """
                    SELECT a.id, a.asset_role, a.original_name, a.sort_order,
                           b.stored_relpath, b.mimetype, b.size_bytes,
                           b.sha256 AS declared_sha256
                    FROM candidate_item_assets a
                    JOIN candidate_blobs b ON b.sha256 = a.blob_sha256
                    WHERE a.candidate_id = ?
                    ORDER BY a.sort_order, a.id
                    """,
                    (entity_id,),
                ).fetchall()
                for asset in asset_rows:
                    images.append(
                        _image_manifest_row(
                            trusted_root,
                            entity_kind="candidate_item",
                            entity_id=entity_id,
                            asset_id=str(int(asset["id"])),
                            asset_role=str(asset["asset_role"] or "image"),
                            row=dict(asset),
                        )
                    )
    except sqlite3.Error as exc:
        raise ManualVisualReportBuildError(f"产品资料库 schema 无法生成全库清单：{exc}。") from exc
    library.sort(key=lambda row: (str(row["entity_kind"]), str(row["entity_id"])))
    images.sort(
        key=lambda row: (
            str(row["entity_kind"]),
            str(row["entity_id"]),
            int(row["sort_order"]),
            str(row["asset_id"]),
        )
    )
    return library, images


def _image_manifest_row(
    root: Path,
    *,
    entity_kind: str,
    entity_id: str,
    asset_id: str,
    asset_role: str,
    row: Mapping[str, object],
) -> dict[str, object]:
    stored_relpath = str(row["stored_relpath"] or "")
    file_status, actual_size, content_sha256 = _hash_asset(root, stored_relpath)
    declared_size = _nonnegative_int(row["size_bytes"], field="asset.size_bytes")
    declared_sha256 = str(row.get("sha256") or row.get("declared_sha256") or "").lower()
    if not _is_sha256(declared_sha256, allow_empty=True):
        raise ManualVisualReportBuildError(f"图片声明 SHA-256 无效：{stored_relpath}。")
    if file_status == "available":
        if declared_size and declared_size != actual_size:
            raise ManualVisualReportBuildError(f"图片实际大小与资料库不一致：{stored_relpath}。")
        if declared_sha256 and declared_sha256 != content_sha256:
            raise ManualVisualReportBuildError(f"图片实际 SHA-256 与资料库不一致：{stored_relpath}。")
    return {
        "asset_key": f"{entity_kind}:{entity_id}:{asset_id}",
        "entity_kind": entity_kind,
        "entity_id": entity_id,
        "asset_id": asset_id,
        "asset_role": _text(asset_role, field="asset.asset_role", limit=40, required=True),
        "original_name": _text(row["original_name"], field="asset.original_name", limit=240),
        "stored_relpath": stored_relpath,
        "mimetype": _text(row["mimetype"], field="asset.mimetype", limit=120),
        "sort_order": _nonnegative_int(row["sort_order"], field="asset.sort_order"),
        "declared_size_bytes": declared_size,
        "actual_size_bytes": actual_size,
        "declared_sha256": declared_sha256,
        "content_sha256": content_sha256,
        "file_status": file_status,
    }


def _normalize_library_manifest(value: object) -> list[dict[str, object]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ManualVisualReportBuildError("library_manifest 必须是数组。")
    rows: list[dict[str, object]] = []
    identities: set[tuple[str, str]] = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, Mapping) or set(raw) != _LIBRARY_ROW_KEYS:
            raise ManualVisualReportBuildError(f"library_manifest[{index}] 字段无效。")
        kind = str(raw.get("entity_kind") or "")
        if kind not in _ENTITY_KINDS:
            raise ManualVisualReportBuildError(f"library_manifest[{index}].entity_kind 无效。")
        entity_id = _entity_id(raw.get("entity_id"), entity_kind=kind, field="entity_id")
        identity = (kind, entity_id)
        if identity in identities:
            raise ManualVisualReportBuildError("library_manifest 实体重复。")
        identities.add(identity)
        snapshot = raw.get("entity_snapshot")
        if not isinstance(snapshot, Mapping):
            raise ManualVisualReportBuildError("library_manifest.entity_snapshot 必须是对象。")
        snapshot_value = dict(snapshot)
        snapshot_digest = str(raw.get("entity_snapshot_sha256") or "")
        if not _is_sha256(snapshot_digest) or snapshot_digest != _digest(snapshot_value):
            raise ManualVisualReportBuildError("library_manifest 实体快照摘要无效。")
        lifecycle = str(raw.get("lifecycle_status") or "")
        expected_lifecycles = (
            {"sampling", "shipped"} if kind == "product" else {"candidate_item"}
        )
        if lifecycle not in expected_lifecycles:
            raise ManualVisualReportBuildError("library_manifest 生命周期无效。")
        rows.append(
            {
                "entity_kind": kind,
                "entity_id": entity_id,
                "lifecycle_status": lifecycle,
                "entity_snapshot": snapshot_value,
                "entity_snapshot_sha256": snapshot_digest,
            }
        )
    expected = sorted(rows, key=lambda row: (str(row["entity_kind"]), str(row["entity_id"])))
    if rows != expected:
        raise ManualVisualReportBuildError("library_manifest 必须按实体稳定排序。")
    return rows


def _normalize_image_manifest(value: object) -> list[dict[str, object]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ManualVisualReportBuildError("image_manifest 必须是数组。")
    rows: list[dict[str, object]] = []
    asset_keys: set[str] = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, Mapping) or set(raw) != _IMAGE_ROW_KEYS:
            raise ManualVisualReportBuildError(f"image_manifest[{index}] 字段无效。")
        kind = str(raw.get("entity_kind") or "")
        if kind not in _ENTITY_KINDS:
            raise ManualVisualReportBuildError("image_manifest.entity_kind 无效。")
        entity_id = _entity_id(raw.get("entity_id"), entity_kind=kind, field="entity_id")
        asset_id = _text(raw.get("asset_id"), field="asset_id", limit=80, required=True)
        expected_key = f"{kind}:{entity_id}:{asset_id}"
        if str(raw.get("asset_key") or "") != expected_key or expected_key in asset_keys:
            raise ManualVisualReportBuildError("image_manifest.asset_key 无效或重复。")
        asset_keys.add(expected_key)
        status = str(raw.get("file_status") or "")
        if status not in {"available", "missing"}:
            raise ManualVisualReportBuildError("image_manifest.file_status 无效。")
        content_sha = str(raw.get("content_sha256") or "")
        if not _is_sha256(content_sha, allow_empty=status == "missing"):
            raise ManualVisualReportBuildError("image_manifest.content_sha256 无效。")
        if status == "available" and not content_sha:
            raise ManualVisualReportBuildError("available 图片必须有实际 SHA-256。")
        if status == "missing" and content_sha:
            raise ManualVisualReportBuildError("missing 图片不能声明实际 SHA-256。")
        declared_sha = str(raw.get("declared_sha256") or "")
        if not _is_sha256(declared_sha, allow_empty=True):
            raise ManualVisualReportBuildError("image_manifest.declared_sha256 无效。")
        rows.append(
            {
                "asset_key": expected_key,
                "entity_kind": kind,
                "entity_id": entity_id,
                "asset_id": asset_id,
                "asset_role": _text(raw.get("asset_role"), field="asset_role", limit=40, required=True),
                "original_name": _text(raw.get("original_name"), field="original_name", limit=240),
                "stored_relpath": str(raw.get("stored_relpath") or ""),
                "mimetype": _text(raw.get("mimetype"), field="mimetype", limit=120),
                "sort_order": _nonnegative_int(raw.get("sort_order"), field="sort_order"),
                "declared_size_bytes": _nonnegative_int(raw.get("declared_size_bytes"), field="declared_size_bytes"),
                "actual_size_bytes": _nonnegative_int(raw.get("actual_size_bytes"), field="actual_size_bytes"),
                "declared_sha256": declared_sha,
                "content_sha256": content_sha,
                "file_status": status,
            }
        )
    expected = sorted(
        rows,
        key=lambda row: (
            str(row["entity_kind"]),
            str(row["entity_id"]),
            int(row["sort_order"]),
            str(row["asset_id"]),
        ),
    )
    if rows != expected:
        raise ManualVisualReportBuildError("image_manifest 必须按实体和图片稳定排序。")
    return rows


def _normalize_report_item(value: object, *, selected: bool) -> dict[str, object] | None:
    if not selected:
        if value is not None:
            raise ManualVisualReportBuildError("非 selected 审阅不能包含 report_item。")
        return None
    if not isinstance(value, Mapping) or set(value) != _REPORT_ITEM_KEYS:
        raise ManualVisualReportBuildError("selected 审阅必须包含完整 report_item。")
    pages = value.get("evidence_pages")
    if not isinstance(pages, Sequence) or isinstance(pages, (str, bytes, bytearray)):
        raise ManualVisualReportBuildError("report_item.evidence_pages 必须是数组。")
    normalized_pages = [_nonnegative_int(page, field="evidence_pages") for page in pages]
    if not normalized_pages or len(normalized_pages) != len(set(normalized_pages)):
        raise ManualVisualReportBuildError("report_item.evidence_pages 不能为空或重复。")
    priority = _text(value.get("priority"), field="priority", limit=1, required=True).upper()
    if priority not in {"A", "B", "C"}:
        raise ManualVisualReportBuildError("report_item.priority 只允许 A、B 或 C。")
    return {
        "position": _text(value.get("position"), field="position", limit=12, required=True),
        "priority": priority,
        "display_label": _text(value.get("display_label"), field="display_label", limit=160, required=True),
        "category_hint": _text(value.get("category_hint"), field="category_hint", limit=80),
        "evidence_pages": normalized_pages,
        "tags": _strings(value.get("tags"), field="tags", maximum=20, item_limit=120),
    }


def _normalize_ledger_row(value: object, *, recipe: bool) -> dict[str, object]:
    expected_keys = _RECIPE_LEDGER_ROW_KEYS if recipe else _LEDGER_ROW_KEYS
    if not isinstance(value, Mapping) or set(value) != expected_keys:
        raise ManualVisualReportBuildError("review_ledger 行字段无效。")
    kind = str(value.get("entity_kind") or "")
    if kind not in _ENTITY_KINDS:
        raise ManualVisualReportBuildError("review_ledger.entity_kind 无效。")
    entity_id = _entity_id(value.get("entity_id"), entity_kind=kind, field="entity_id")
    decision = str(value.get("decision") or "")
    if decision not in _DECISIONS:
        raise ManualVisualReportBuildError("review_ledger.decision 无效。")
    image_reviews_raw = value.get("image_reviews")
    if not isinstance(image_reviews_raw, Sequence) or isinstance(
        image_reviews_raw, (str, bytes, bytearray)
    ) or len(image_reviews_raw) > MAX_IMAGE_REVIEWS_PER_ENTITY:
        raise ManualVisualReportBuildError("review_ledger.image_reviews 无效。")
    image_reviews: list[dict[str, str]] = []
    seen_assets: set[str] = set()
    for raw in image_reviews_raw:
        if not isinstance(raw, Mapping) or set(raw) != _IMAGE_REVIEW_KEYS:
            raise ManualVisualReportBuildError("image_reviews 行字段无效。")
        asset_key = _text(raw.get("asset_key"), field="asset_key", limit=260, required=True)
        status = str(raw.get("status") or "")
        if status not in _IMAGE_REVIEW_STATUSES or asset_key in seen_assets:
            raise ManualVisualReportBuildError("image_reviews 状态无效或图片重复。")
        seen_assets.add(asset_key)
        image_reviews.append({"asset_key": asset_key, "status": status})
    image_reviews.sort(key=lambda row: row["asset_key"])
    minimum_reasons = 2 if decision == "selected" else 1
    normalized: dict[str, object] = {
        "entity_kind": kind,
        "entity_id": entity_id,
        "decision": decision,
        "conclusion": _text(value.get("conclusion"), field="conclusion", limit=1000, required=True),
        "trend_keys": _strings(
            value.get("trend_keys"),
            field="trend_keys",
            minimum=1 if decision == "selected" else 0,
            maximum=20,
            item_limit=120,
        ),
        "reasons": _strings(
            value.get("reasons"),
            field="reasons",
            minimum=minimum_reasons,
            maximum=4,
        ),
        "differences": _strings(value.get("differences"), field="differences", maximum=5),
        "image_reviews": image_reviews,
        "report_item": _normalize_report_item(
            value.get("report_item"), selected=decision == "selected"
        ),
    }
    record_digest = _digest(normalized)
    if not recipe:
        claimed = str(value.get("record_sha256") or "")
        if claimed != record_digest:
            raise ManualVisualReportBuildError("review_ledger.record_sha256 无效。")
    normalized["record_sha256"] = record_digest
    return normalized


def normalize_manual_review_evidence(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _EVIDENCE_KEYS:
        raise ManualVisualReportBuildError("手工审阅证据包字段无效。")
    if int(value.get("schema_version") or 0) != MANUAL_EVIDENCE_SCHEMA_VERSION:
        raise ManualVisualReportBuildError("手工审阅证据包 schema_version 不受支持。")
    try:
        review_run_id = str(uuid.UUID(str(value.get("review_run_id") or "")))
    except (ValueError, AttributeError) as exc:
        raise ManualVisualReportBuildError("review_run_id 必须是 UUID。") from exc
    if value.get("analysis_engine") != MANUAL_ANALYSIS_ENGINE:
        raise ManualVisualReportBuildError("证据包 analysis_engine 无效。")
    if value.get("external_ai_used") is not False or value.get("embedding_used") is not False:
        raise ManualVisualReportBuildError("证据包必须明确未使用外部 AI 与 embedding。")
    if value.get("legacy_context_policy") != MANUAL_LEGACY_CONTEXT_POLICY:
        raise ManualVisualReportBuildError("证据包必须声明旧分析仅作参考。")
    library = _normalize_library_manifest(value.get("library_manifest"))
    images = _normalize_image_manifest(value.get("image_manifest"))
    library_keys = {(str(row["entity_kind"]), str(row["entity_id"])) for row in library}
    if any((str(row["entity_kind"]), str(row["entity_id"])) not in library_keys for row in images):
        raise ManualVisualReportBuildError("image_manifest 引用了非 eligible 实体。")
    ledger_raw = value.get("review_ledger")
    if not isinstance(ledger_raw, Sequence) or isinstance(ledger_raw, (str, bytes, bytearray)):
        raise ManualVisualReportBuildError("review_ledger 必须是数组。")
    ledger = [_normalize_ledger_row(row, recipe=False) for row in ledger_raw]
    ledger.sort(key=lambda row: (str(row["entity_kind"]), str(row["entity_id"])))
    ledger_keys = {(str(row["entity_kind"]), str(row["entity_id"])) for row in ledger}
    if len(ledger_keys) != len(ledger) or ledger_keys != library_keys:
        raise ManualVisualReportBuildError("review_ledger 必须逐实体精确覆盖 library_manifest。")
    return {
        "schema_version": MANUAL_EVIDENCE_SCHEMA_VERSION,
        "review_run_id": review_run_id,
        "source_document": _source_document(value.get("source_document")),
        "analysis_engine": MANUAL_ANALYSIS_ENGINE,
        "external_ai_used": False,
        "embedding_used": False,
        "legacy_context_policy": MANUAL_LEGACY_CONTEXT_POLICY,
        "analysis_rubric": _analysis_rubric(value.get("analysis_rubric")),
        "library_manifest": library,
        "image_manifest": images,
        "review_ledger": ledger,
    }


def canonical_manual_review_evidence_bytes(value: object) -> bytes:
    payload = _canonical_bytes(normalize_manual_review_evidence(value))
    if not payload or len(payload) > SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES:
        raise ManualVisualReportBuildError("手工审阅证据包超过大小限制。")
    return payload


def load_manual_review_evidence_document(path: Path) -> tuple[dict[str, object], bytes]:
    raw = _load_json(
        Path(path),
        label="手工审阅证据包",
        max_bytes=SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES,
    )
    normalized = normalize_manual_review_evidence(raw)
    payload = _canonical_bytes(normalized)
    source_payload = _read_regular_bytes(
        Path(path),
        label="手工审阅证据包",
        max_bytes=SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES,
    )
    if payload != source_payload:
        raise ManualVisualReportBuildError("手工审阅证据包必须是 canonical JSON。")
    return normalized, payload


def _entity_totals(library: Sequence[Mapping[str, object]]) -> dict[str, int]:
    candidate = sum(1 for row in library if row["entity_kind"] == "candidate_item")
    sampling = sum(1 for row in library if row["lifecycle_status"] == "sampling")
    shipped = sum(1 for row in library if row["lifecycle_status"] == "shipped")
    return {
        "candidate_item": candidate,
        "sampling": sampling,
        "shipped": shipped,
        "total": candidate + sampling + shipped,
    }


def _coverage(
    evidence: Mapping[str, object]
) -> tuple[dict[str, int], dict[tuple[str, str], dict[str, int]]]:
    library = list(evidence["library_manifest"])
    images = list(evidence["image_manifest"])
    ledger = list(evidence["review_ledger"])
    image_by_key = {str(row["asset_key"]): dict(row) for row in images}
    image_keys_by_entity: dict[tuple[str, str], set[str]] = {
        (str(row["entity_kind"]), str(row["entity_id"])): set() for row in library
    }
    for row in images:
        image_keys_by_entity[(str(row["entity_kind"]), str(row["entity_id"]))].add(
            str(row["asset_key"])
        )
    totals = {"eligible": len(images), "reviewed": 0, "unreadable": 0, "missing": 0, "entities_without_images": 0}
    per_entity: dict[tuple[str, str], dict[str, int]] = {}
    for record in ledger:
        identity = (str(record["entity_kind"]), str(record["entity_id"]))
        expected_keys = image_keys_by_entity[identity]
        actual_keys = {str(row["asset_key"]) for row in record["image_reviews"]}
        if actual_keys != expected_keys:
            raise ManualVisualReportBuildError(
                f"review_ledger {identity[0]}:{identity[1]} 未逐图片精确覆盖 image_manifest。"
            )
        counts = {"eligible": len(expected_keys), "reviewed": 0, "unreadable": 0, "missing": 0}
        if not expected_keys:
            totals["entities_without_images"] += 1
        for review in record["image_reviews"]:
            asset = image_by_key[str(review["asset_key"])]
            status = str(review["status"])
            if asset["file_status"] == "missing" and status != "missing":
                raise ManualVisualReportBuildError("missing 图片必须在账本中标记 missing。")
            if asset["file_status"] == "available" and status == "missing":
                raise ManualVisualReportBuildError("available 图片不能在账本中标记 missing。")
            counts[status] += 1
            totals[status] += 1
        per_entity[identity] = counts
    return totals, per_entity


def _selected_item_from_record(
    record: Mapping[str, object], counts: Mapping[str, int]
) -> dict[str, object]:
    report_item = dict(record["report_item"])
    return {
        "entity_kind": record["entity_kind"],
        "entity_id": record["entity_id"],
        **report_item,
        "trend_keys": list(record["trend_keys"]),
        "reasons": list(record["reasons"]),
        "differences": list(record["differences"]),
        "review_ref": {
            "ledger_record_sha256": record["record_sha256"],
            "eligible_image_total": counts["eligible"],
            "reviewed_image_total": counts["reviewed"],
            "unreadable_image_total": counts["unreadable"],
            "missing_image_total": counts["missing"],
            "coverage_status": (
                "complete"
                if counts["eligible"] > 0
                and counts["reviewed"] == counts["eligible"]
                and counts["unreadable"] == 0
                and counts["missing"] == 0
                else "no_images"
                if counts["eligible"] == 0
                else "incomplete"
            ),
        },
    }


def manual_evidence_digests(evidence: Mapping[str, object]) -> dict[str, str]:
    normalized = normalize_manual_review_evidence(evidence)
    return {
        "rubric_sha256": _digest(normalized["analysis_rubric"]),
        "library_manifest_sha256": _digest(normalized["library_manifest"]),
        "image_manifest_sha256": _digest(normalized["image_manifest"]),
        "review_ledger_sha256": _digest(normalized["review_ledger"]),
        "evidence_package_sha256": hashlib.sha256(
            _canonical_bytes(normalized)
        ).hexdigest(),
    }


def validate_report_against_evidence(
    report: Mapping[str, object], evidence: Mapping[str, object]
) -> dict[str, object]:
    try:
        normalized_report = normalize_selection_report(report)
    except SelectionReportError as exc:
        raise ManualVisualReportBuildError(f"schema v4 报告校验失败：{exc}") from exc
    if int(normalized_report["schema_version"]) != SELECTION_REPORT_MANUAL_SCHEMA_VERSION:
        raise ManualVisualReportBuildError("只能校验 schema v4 手工审阅报告。")
    normalized_evidence = normalize_manual_review_evidence(evidence)
    provenance = dict(normalized_report["manual_review_provenance"])
    digests = manual_evidence_digests(normalized_evidence)
    for field, digest in digests.items():
        if str(provenance[field]) != digest:
            raise ManualVisualReportBuildError(f"manual_review_provenance.{field} 与证据包不一致。")
    if dict(normalized_report["source_document"]) != dict(normalized_evidence["source_document"]):
        raise ManualVisualReportBuildError("报告 source_document 与证据包不一致。")
    if str(provenance["review_run_id"]) != str(normalized_evidence["review_run_id"]):
        raise ManualVisualReportBuildError("报告 review_run_id 与证据包不一致。")
    rubric = dict(normalized_evidence["analysis_rubric"])
    if str(provenance["rubric_version"]) != str(rubric["version"]):
        raise ManualVisualReportBuildError("报告 rubric_version 与证据包不一致。")
    if provenance["analysis_engine"] != MANUAL_ANALYSIS_ENGINE or normalized_evidence["analysis_engine"] != MANUAL_ANALYSIS_ENGINE:
        raise ManualVisualReportBuildError("报告或证据包 analysis_engine 无效。")
    if provenance["external_ai_used"] is not False or provenance["embedding_used"] is not False:
        raise ManualVisualReportBuildError("报告不得声明外部 AI 或 embedding。")
    library = list(normalized_evidence["library_manifest"])
    ledger = list(normalized_evidence["review_ledger"])
    totals = _entity_totals(library)
    if dict(provenance["eligible_totals"]) != totals or dict(provenance["reviewed_totals"]) != totals:
        raise ManualVisualReportBuildError("报告实体分母或已审计数与证据包不一致。")
    image_totals, per_entity = _coverage(normalized_evidence)
    if dict(provenance["image_totals"]) != image_totals:
        raise ManualVisualReportBuildError("报告图片覆盖计数与证据包不一致。")
    expected_coverage = (
        "complete"
        if image_totals["eligible"] == image_totals["reviewed"]
        and image_totals["unreadable"] == 0
        and image_totals["missing"] == 0
        and image_totals["entities_without_images"] == 0
        else "incomplete"
    )
    if provenance["coverage_status"] != expected_coverage:
        raise ManualVisualReportBuildError("报告全库视觉覆盖状态与证据包不一致。")
    selected_records = {
        (str(row["entity_kind"]), str(row["entity_id"])): dict(row)
        for row in ledger
        if row["decision"] == "selected"
    }
    report_items = {
        (str(row["entity_kind"]), str(row["entity_id"])): dict(row)
        for row in normalized_report["items"]
    }
    if set(selected_records) != set(report_items):
        raise ManualVisualReportBuildError("报告 items 必须精确等于账本 selected 实体。")
    if int(provenance["selected_total"]) != len(selected_records):
        raise ManualVisualReportBuildError("报告 selected_total 与证据包不一致。")
    for identity, record in selected_records.items():
        expected = _selected_item_from_record(record, per_entity[identity])
        if report_items[identity] != expected:
            raise ManualVisualReportBuildError(
                f"报告 item {identity[0]}:{identity[1]} 与审阅账本不一致。"
            )
    return {
        "status": "verified",
        "review_run_id": provenance["review_run_id"],
        "eligible_totals": totals,
        "image_totals": image_totals,
        "selected_total": len(selected_records),
        "coverage_status": expected_coverage,
        **digests,
    }


def _normalize_recipe(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _RECIPE_KEYS:
        raise ManualVisualReportBuildError("review recipe 字段无效。")
    if int(value.get("schema_version") or 0) != MANUAL_RECIPE_SCHEMA_VERSION:
        raise ManualVisualReportBuildError("review recipe schema_version 不受支持。")
    try:
        review_run_id = str(uuid.UUID(str(value.get("review_run_id") or "")))
    except (ValueError, AttributeError) as exc:
        raise ManualVisualReportBuildError("review recipe review_run_id 必须是 UUID。") from exc
    if value.get("analysis_engine") != MANUAL_ANALYSIS_ENGINE:
        raise ManualVisualReportBuildError("review recipe analysis_engine 无效。")
    if value.get("external_ai_used") is not False or value.get("embedding_used") is not False:
        raise ManualVisualReportBuildError("review recipe 必须明确未使用外部 AI 与 embedding。")
    if value.get("legacy_context_policy") != MANUAL_LEGACY_CONTEXT_POLICY:
        raise ManualVisualReportBuildError("review recipe 必须声明旧分析仅作参考。")
    for field in ("expected_library_manifest_sha256", "expected_image_manifest_sha256"):
        if not _is_sha256(value.get(field)):
            raise ManualVisualReportBuildError(f"review recipe {field} 无效。")
    reviews_raw = value.get("reviews")
    if not isinstance(reviews_raw, Sequence) or isinstance(reviews_raw, (str, bytes, bytearray)):
        raise ManualVisualReportBuildError("review recipe reviews 必须是数组。")
    reviews = [_normalize_ledger_row(row, recipe=True) for row in reviews_raw]
    identities = [(str(row["entity_kind"]), str(row["entity_id"])) for row in reviews]
    if len(identities) != len(set(identities)):
        raise ManualVisualReportBuildError("review recipe reviews 实体重复。")
    return {
        **dict(value),
        "schema_version": MANUAL_RECIPE_SCHEMA_VERSION,
        "review_run_id": review_run_id,
        "thread_ref": _text(value.get("thread_ref"), field="thread_ref", limit=128, required=True),
        "reviewer": _text(value.get("reviewer"), field="reviewer", limit=160, required=True),
        "selection_policy": _text(value.get("selection_policy"), field="selection_policy", limit=500, required=True),
        "source_document": _source_document(value.get("source_document")),
        "analysis_rubric": _analysis_rubric(value.get("analysis_rubric")),
        "reviews": reviews,
    }


def build_report(
    *, review_path: Path, product_db_path: Path, asset_root: Path
) -> tuple[dict[str, object], dict[str, object]]:
    recipe = _normalize_recipe(_load_json(Path(review_path), label="review recipe"))
    library, images = build_library_image_manifests(
        product_db_path=Path(product_db_path), asset_root=Path(asset_root)
    )
    library_digest = _digest(library)
    image_digest = _digest(images)
    if recipe["expected_library_manifest_sha256"] != library_digest:
        raise ManualVisualReportBuildError("全库实体清单已变化；拒绝混用旧审阅结论。")
    if recipe["expected_image_manifest_sha256"] != image_digest:
        raise ManualVisualReportBuildError("全库图片清单已变化；拒绝混用旧审阅结论。")
    evidence = normalize_manual_review_evidence(
        {
            "schema_version": MANUAL_EVIDENCE_SCHEMA_VERSION,
            "review_run_id": recipe["review_run_id"],
            "source_document": recipe["source_document"],
            "analysis_engine": MANUAL_ANALYSIS_ENGINE,
            "external_ai_used": False,
            "embedding_used": False,
            "legacy_context_policy": MANUAL_LEGACY_CONTEXT_POLICY,
            "analysis_rubric": recipe["analysis_rubric"],
            "library_manifest": library,
            "image_manifest": images,
            "review_ledger": recipe["reviews"],
        }
    )
    image_totals, per_entity = _coverage(evidence)
    selected_records = [row for row in evidence["review_ledger"] if row["decision"] == "selected"]
    if not selected_records:
        raise ManualVisualReportBuildError("review recipe 至少需要一个 selected 实体。")
    items = [
        _selected_item_from_record(
            record,
            per_entity[(str(record["entity_kind"]), str(record["entity_id"]))],
        )
        for record in selected_records
    ]
    totals = _entity_totals(evidence["library_manifest"])
    digests = manual_evidence_digests(evidence)
    coverage_status = (
        "complete"
        if image_totals["eligible"] == image_totals["reviewed"]
        and image_totals["unreadable"] == 0
        and image_totals["missing"] == 0
        and image_totals["entities_without_images"] == 0
        else "incomplete"
    )
    report = {
        "schema_version": SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
        "report_id": recipe["report_id"],
        "title": recipe["title"],
        "subtitle": recipe["subtitle"],
        "summary": recipe["summary"],
        "created_at": recipe["created_at"],
        "selection_method": MANUAL_SELECTION_METHOD,
        "source_document": recipe["source_document"],
        "confirmed_signals": recipe["confirmed_signals"],
        "trend_filters": recipe["trend_filters"],
        "items": items,
        "comparison_groups": recipe["comparison_groups"],
        "manual_review_provenance": {
            "review_run_id": recipe["review_run_id"],
            "thread_ref": recipe["thread_ref"],
            "source_sha256": recipe["source_document"]["sha256"],
            "reviewer": recipe["reviewer"],
            "reviewed_at": recipe["reviewed_at"],
            "selection_policy": recipe["selection_policy"],
            "analysis_engine": MANUAL_ANALYSIS_ENGINE,
            "external_ai_used": False,
            "embedding_used": False,
            "rubric_version": recipe["analysis_rubric"]["version"],
            **digests,
            "eligible_totals": totals,
            "reviewed_totals": totals,
            "image_totals": image_totals,
            "selected_total": len(items),
            "coverage_status": coverage_status,
            "legacy_context_policy": MANUAL_LEGACY_CONTEXT_POLICY,
        },
    }
    try:
        normalized_report = normalize_selection_report(report)
    except SelectionReportError as exc:
        raise ManualVisualReportBuildError(f"schema v4 报告校验失败：{exc}") from exc
    validate_report_against_evidence(normalized_report, evidence)
    return normalized_report, evidence


def verify_manual_report_provenance(
    report: Mapping[str, object],
    evidence: Mapping[str, object],
    *,
    product_db_path: Path,
    asset_root: Path,
) -> dict[str, object]:
    normalized_evidence = normalize_manual_review_evidence(evidence)
    current_library, current_images = build_library_image_manifests(
        product_db_path=Path(product_db_path), asset_root=Path(asset_root)
    )
    if current_library != normalized_evidence["library_manifest"]:
        raise ManualVisualReportBuildError("当前全库实体清单与审阅证据包不一致。")
    if current_images != normalized_evidence["image_manifest"]:
        raise ManualVisualReportBuildError("当前全库图片字节清单与审阅证据包不一致。")
    return validate_report_against_evidence(report, normalized_evidence)


@contextmanager
def hold_verified_manual_report_provenance(
    report: Mapping[str, object],
    evidence: Mapping[str, object],
    *,
    product_db_path: Path,
    asset_root: Path,
) -> Iterator[dict[str, object]]:
    initial = verify_manual_report_provenance(
        report,
        evidence,
        product_db_path=product_db_path,
        asset_root=asset_root,
    )
    yield initial
    current = verify_manual_report_provenance(
        report,
        evidence,
        product_db_path=product_db_path,
        asset_root=asset_root,
    )
    if current != initial:
        raise ManualVisualReportBuildError("schema v4 guard 前后全库证据发生变化。")


def snapshot_document(*, product_db_path: Path, asset_root: Path) -> dict[str, object]:
    library, images = build_library_image_manifests(
        product_db_path=Path(product_db_path), asset_root=Path(asset_root)
    )
    return {
        "schema_version": MANUAL_SNAPSHOT_SCHEMA_VERSION,
        "library_manifest_sha256": _digest(library),
        "image_manifest_sha256": _digest(images),
        "eligible_totals": _entity_totals(library),
        "image_total": len(images),
        "library_manifest": library,
        "image_manifest": images,
    }


def _atomic_write(path: Path, payload: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = -1
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def write_package(
    *, report: Mapping[str, object], evidence: Mapping[str, object], output_dir: Path
) -> dict[str, object]:
    target = Path(output_dir)
    if target.exists():
        raise ManualVisualReportBuildError(f"输出目录已存在：{target}")
    target.mkdir(parents=True, mode=0o700)
    os.chmod(target, 0o700)
    try:
        report_payload = canonical_selection_report_bytes(report)
        evidence_payload = canonical_manual_review_evidence_bytes(evidence)
        _atomic_write(target / f"{report['report_id']}.json", report_payload)
        _atomic_write(target / "manual-review-evidence.json", evidence_payload)
    except Exception:
        shutil.rmtree(target)
        raise
    return {
        "report_id": report["report_id"],
        "report_sha256": hashlib.sha256(report_payload).hexdigest(),
        "evidence_package_sha256": hashlib.sha256(evidence_payload).hexdigest(),
        "selected_total": len(report["items"]),
        "coverage_status": dict(report["manual_review_provenance"])["coverage_status"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="构建或冻结 schema-v4 Codex 全库视觉审阅报告。")
    subparsers = parser.add_subparsers(dest="command", required=True)
    snapshot_parser = subparsers.add_parser("snapshot", help="生成审阅前全库实体/图片清单。")
    snapshot_parser.add_argument("--product-db", required=True, type=Path)
    snapshot_parser.add_argument("--asset-root", required=True, type=Path)
    snapshot_parser.add_argument("--output", required=True, type=Path)
    build_parser = subparsers.add_parser("build", help="从完整审阅 recipe 构建 v4 私有导入包。")
    build_parser.add_argument("--product-db", required=True, type=Path)
    build_parser.add_argument("--asset-root", required=True, type=Path)
    build_parser.add_argument("--review", required=True, type=Path)
    build_parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "snapshot":
            if args.output.exists() or not args.output.parent.is_dir():
                raise ManualVisualReportBuildError("snapshot output 必须是不存在且父目录已存在的路径。")
            snapshot = snapshot_document(
                product_db_path=args.product_db, asset_root=args.asset_root
            )
            _atomic_write(args.output, _canonical_bytes(snapshot))
            result = {
                "library_manifest_sha256": snapshot["library_manifest_sha256"],
                "image_manifest_sha256": snapshot["image_manifest_sha256"],
                "eligible_totals": snapshot["eligible_totals"],
                "image_total": snapshot["image_total"],
            }
        else:
            report, evidence = build_report(
                review_path=args.review,
                product_db_path=args.product_db,
                asset_root=args.asset_root,
            )
            result = write_package(report=report, evidence=evidence, output_dir=args.output_dir)
    except (OSError, sqlite3.Error, ManualVisualReportBuildError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
