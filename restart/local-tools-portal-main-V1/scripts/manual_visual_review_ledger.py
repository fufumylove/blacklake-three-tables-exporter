#!/usr/bin/env python3
"""Local, non-semantic work ledger for schema-v4 visual review.

The tool binds a builder v4 snapshot to the independent Summer28 freeze JSONL
manifests. It never inspects images, calls a model, copies legacy descriptions,
or chooses products. Selection decisions and report copy remain separate inputs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Mapping, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_manual_visual_selection_report import (
    MANUAL_RECIPE_SCHEMA_VERSION,
    MANUAL_SNAPSHOT_SCHEMA_VERSION,
    _normalize_image_manifest,
    _normalize_library_manifest,
    _normalize_recipe,
)


LEDGER_SCHEMA_VERSION = "summer28-manual-review-ledger-v1"
ANNOTATION_SCHEMA_VERSION = "summer28-manual-annotation-v1"
DECISION_SCHEMA_VERSION = "summer28-selection-decision-v1"
TREND_KEY_CATALOG_SCHEMA_VERSION = "summer28-trend-key-catalog-v1"
RECIPE_ENVELOPE_SCHEMA_VERSION = "summer28-v4-recipe-envelope-v1"
FREEZE_LIBRARY_SCHEMA_VERSION = "summer28-library-freeze-v1"
FREEZE_IMAGE_SCHEMA_VERSION = "summer28-image-freeze-v1"

MAX_JSON_BYTES = 128 * 1024 * 1024
MAX_JSONL_ROWS = 100_000
MAX_ENTITIES = 100_000
MAX_ASSETS_PER_ENTITY = 500
MAX_LIST_ITEMS = 100
MAX_TEXT_LENGTH = 2_000

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ENTITY_KINDS = {"product", "candidate_item"}
_FREEZE_ENTITY_KINDS = {"product", "candidate"}
_REVIEW_STATES = {"reviewed", "unreviewable"}
_ASSET_REVIEW_STATUSES = {"reviewed", "unreadable", "missing"}
_DECISIONS = {"selected", "rejected", "unreviewable"}
_EVIDENCE_LEVELS = {"T", "V", "I"}
_MATERIAL_CLASSIFICATIONS = {"明确", "结构可见成分未知", "未知"}
_RELEVANCE_VALUES = {
    "unassessed", "direct", "supporting", "conflict", "none", "uncertain"
}
_FREEZE_HEADER_STATUSES = {"ok", "unreadable"}
_FREEZE_SAFETY_FLAGS = {
    "", "decompression_bomb_warning", "decompression_bomb_error"
}
_FREEZE_VISUAL_STATUSES = {
    "header_parse_ok", "no_image", "header_unreadable", "partial_header_parse"
}

_SNAPSHOT_KEYS = {
    "schema_version", "library_manifest_sha256", "image_manifest_sha256",
    "eligible_totals", "image_total", "library_manifest", "image_manifest",
}
_FREEZE_LIBRARY_KEYS = {
    "actual_image_bytes", "eligible_state", "entity_id", "entity_kind",
    "existing_category", "existing_description", "header_parse_ok_count",
    "identity", "image_asset_ids", "image_count", "import_lineage", "lifecycle",
    "ordinal", "primary_asset_id", "processing_batch_id", "schema_version",
    "visual_status",
}
_FREEZE_IMAGE_KEYS = {
    "actual", "asset_id", "asset_role", "asset_type", "database_metadata",
    "database_sha_matches_actual", "database_size_matches_actual", "entity_id",
    "entity_kind", "import_batch_ids", "is_primary", "lifecycle", "ordinal",
    "original_name", "processing_batch_id", "schema_version", "sort_order",
    "stored_relpath",
}
_FREEZE_ACTUAL_KEYS = {
    "error_type", "format", "frame_count", "header_parse_status", "height",
    "mode", "safety_flag", "sha256", "size_bytes", "width",
}
_ANNOTATION_KEYS = {
    "schema_version", "entity_kind", "entity_id", "review_state",
    "asset_reviews", "visual_observations", "trend_cues", "evidence",
    "uncertainties", "summer28_relevance", "legacy_context_used",
}
_VISUAL_OBSERVATION_KEYS = {
    "colors", "material_evidence", "forms", "surfaces", "patterns", "crafts",
    "scenes",
}
_MATERIAL_EVIDENCE_KEYS = {"classification", "observation"}
_ASSET_REVIEW_KEYS = {"asset_key", "status"}
_EVIDENCE_KEYS = {"level", "statement", "asset_keys", "pages"}
_DECISION_KEYS = {"schema_version", "entity_kind", "entity_id", "decision"}
_PRESENTATION_KEYS = {
    "entity_kind", "entity_id", "conclusion", "reasons", "differences",
    "report_item",
}
_REPORT_ITEM_KEYS = {
    "position", "priority", "display_label", "category_hint", "evidence_pages",
    "tags",
}
_ENVELOPE_KEYS = {
    "schema_version", "review_run_id", "thread_ref", "reviewer", "reviewed_at",
    "selection_policy", "source_document", "confirmed_signals", "trend_filters",
    "report_id", "title", "subtitle", "summary", "created_at",
    "comparison_groups", "analysis_engine", "external_ai_used", "embedding_used",
    "legacy_context_policy", "analysis_rubric",
    "expected_library_manifest_sha256", "expected_image_manifest_sha256",
    "review_presentations",
}
_LEDGER_KEYS = {
    "schema_version", "source_bindings", "allowed_trend_keys",
    "initialization_sha256", "entities", "imported_batches",
}
_SOURCE_BINDING_KEYS = {
    "v4_snapshot_file_sha256", "freeze_library_file_sha256",
    "freeze_image_file_sha256", "library_manifest_sha256",
    "image_manifest_sha256", "allowed_trend_keys_sha256", "eligible_total",
    "image_total",
}
_LEDGER_ENTITY_KEYS = {
    "entity_kind", "entity_id", "lifecycle_status", "entity_snapshot_sha256",
    "freeze_visual_status", "state", "annotation", "assets",
}
_LEDGER_ASSET_KEYS = {
    "asset_key", "asset_id", "content_sha256", "file_status",
    "freeze_header_parse_status", "freeze_safety_flag", "status",
}
_IMPORTED_BATCH_KEYS = {"input_sha256", "normalized_sha256", "entity_total"}


class ManualReviewLedgerError(ValueError):
    """Fail-closed input or state error for the local review ledger."""


def canonical_bytes(value: object) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ManualReviewLedgerError("数据包含不可规范化的 JSON 值。") from exc


def digest_value(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _file_identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        int(metadata.st_dev), int(metadata.st_ino), int(metadata.st_mode),
        int(metadata.st_nlink), int(metadata.st_size), int(metadata.st_mtime_ns),
        int(metadata.st_ctime_ns),
    )


def _read_regular_bytes(file_path: Path, *, label: str) -> bytes:
    target = Path(file_path)
    try:
        before = target.lstat()
    except FileNotFoundError as exc:
        raise ManualReviewLedgerError(f"{label}不存在：{target}") from exc
    if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise ManualReviewLedgerError(f"{label}必须是非符号链接普通文件。")
    if before.st_size < 1 or before.st_size > MAX_JSON_BYTES:
        raise ManualReviewLedgerError(f"{label}大小无效。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(target, flags)
    try:
        opened = os.fstat(descriptor)
        if _file_identity(opened) != _file_identity(before):
            raise ManualReviewLedgerError(f"{label}读取前发生变化。")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(1024 * 1024, MAX_JSON_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_JSON_BYTES:
                raise ManualReviewLedgerError(f"{label}超过大小限制。")
        if _file_identity(os.fstat(descriptor)) != _file_identity(opened):
            raise ManualReviewLedgerError(f"{label}读取期间发生变化。")
    finally:
        os.close(descriptor)
    return b"".join(chunks)


def _load_json_file(file_path: Path, *, label: str) -> tuple[object, bytes]:
    payload = _read_regular_bytes(file_path, label=label)
    try:
        return json.loads(payload.decode("utf-8")), payload
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManualReviewLedgerError(f"{label}不是有效 UTF-8 JSON。") from exc


def _load_jsonl_file(file_path: Path, *, label: str) -> tuple[list[object], bytes]:
    payload = _read_regular_bytes(file_path, label=label)
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManualReviewLedgerError(f"{label}不是 UTF-8。") from exc
    rows: list[object] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            raise ManualReviewLedgerError(f"{label}第 {line_number} 行为空。")
        if len(rows) >= MAX_JSONL_ROWS:
            raise ManualReviewLedgerError(f"{label}超过行数限制。")
        try:
            rows.append(json.loads(raw_line))
        except json.JSONDecodeError as exc:
            raise ManualReviewLedgerError(
                f"{label}第 {line_number} 行不是有效 JSON。"
            ) from exc
    if not rows:
        raise ManualReviewLedgerError(f"{label}不能为空。")
    return rows, payload


def _sha256(value: object, *, field: str) -> str:
    normalized = str(value or "")
    if not _SHA256_RE.fullmatch(normalized):
        raise ManualReviewLedgerError(f"{field} 必须是小写 SHA-256。")
    return normalized


def _nonnegative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool):
        raise ManualReviewLedgerError(f"{field} 必须是非负整数。")
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ManualReviewLedgerError(f"{field} 必须是非负整数。") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ManualReviewLedgerError(f"{field} 必须是非负整数。")
    if result < 0 or result > 2_147_483_647:
        raise ManualReviewLedgerError(f"{field} 必须是非负整数。")
    return result


def _positive_int(value: object, *, field: str) -> int:
    result = _nonnegative_int(value, field=field)
    if result < 1:
        raise ManualReviewLedgerError(f"{field} 必须是正整数。")
    return result


def _text(
    value: object, *, field: str, required: bool = False,
    limit: int = MAX_TEXT_LENGTH,
) -> str:
    normalized = " ".join(str(value or "").strip().split())
    if required and not normalized:
        raise ManualReviewLedgerError(f"{field} 不能为空。")
    if len(normalized) > limit:
        raise ManualReviewLedgerError(f"{field} 超过 {limit} 个字符。")
    return normalized


def _identifier(value: object, *, field: str) -> str:
    normalized = str(value or "").strip()
    if not _IDENTIFIER_RE.fullmatch(normalized):
        raise ManualReviewLedgerError(f"{field} 标识符无效。")
    return normalized


def _entity_id(value: object, *, entity_kind: str, field: str) -> str:
    if entity_kind == "candidate_item":
        try:
            return str(uuid.UUID(str(value or "")))
        except (ValueError, AttributeError) as exc:
            raise ManualReviewLedgerError(f"{field} 必须是候选 UUID。") from exc
    return str(_positive_int(value, field=field))


def _string_list(
    value: object, *, field: str, maximum: int = MAX_LIST_ITEMS,
    required: bool = False,
) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ManualReviewLedgerError(f"{field} 必须是数组。")
    if len(value) > maximum or (required and not value):
        raise ManualReviewLedgerError(f"{field} 数量无效。")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        normalized = _text(item, field=field, required=True)
        marker = normalized.casefold()
        if marker in seen:
            raise ManualReviewLedgerError(f"{field} 不能重复。")
        seen.add(marker)
        result.append(normalized)
    return result


def _canonical_entity_kind(value: object, *, freeze: bool = False) -> str:
    normalized = str(value or "")
    if normalized not in (_FREEZE_ENTITY_KINDS if freeze else _ENTITY_KINDS):
        raise ManualReviewLedgerError("entity_kind 无效。")
    return "candidate_item" if normalized == "candidate" else normalized


def _normalize_snapshot(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _SNAPSHOT_KEYS:
        raise ManualReviewLedgerError("v4 snapshot 顶层字段无效。")
    if int(value.get("schema_version") or 0) != MANUAL_SNAPSHOT_SCHEMA_VERSION:
        raise ManualReviewLedgerError("v4 snapshot schema_version 不受支持。")
    try:
        library = _normalize_library_manifest(value.get("library_manifest"))
        images = _normalize_image_manifest(value.get("image_manifest"))
    except Exception as exc:
        raise ManualReviewLedgerError(f"v4 snapshot manifest 无效：{exc}") from exc
    library_digest = digest_value(library)
    image_digest = digest_value(images)
    if value.get("library_manifest_sha256") != library_digest:
        raise ManualReviewLedgerError("v4 snapshot library_manifest_sha256 不一致。")
    if value.get("image_manifest_sha256") != image_digest:
        raise ManualReviewLedgerError("v4 snapshot image_manifest_sha256 不一致。")
    if _nonnegative_int(value.get("image_total"), field="image_total") != len(images):
        raise ManualReviewLedgerError("v4 snapshot image_total 不一致。")
    expected_totals = {
        "candidate_item": sum(row["entity_kind"] == "candidate_item" for row in library),
        "sampling": sum(row["lifecycle_status"] == "sampling" for row in library),
        "shipped": sum(row["lifecycle_status"] == "shipped" for row in library),
        "total": len(library),
    }
    if value.get("eligible_totals") != expected_totals:
        raise ManualReviewLedgerError("v4 snapshot eligible_totals 不一致。")
    if len(library) > MAX_ENTITIES:
        raise ManualReviewLedgerError("v4 snapshot 实体数量超过限制。")
    entity_keys = {(row["entity_kind"], row["entity_id"]) for row in library}
    if any((row["entity_kind"], row["entity_id"]) not in entity_keys for row in images):
        raise ManualReviewLedgerError("v4 snapshot 图片引用了非 eligible 实体。")
    return {
        **dict(value), "library_manifest": library, "image_manifest": images,
        "library_manifest_sha256": library_digest,
        "image_manifest_sha256": image_digest, "image_total": len(images),
        "eligible_totals": expected_totals,
    }


def _normalize_trend_key_catalog(value: object) -> list[str]:
    if not isinstance(value, Mapping) or set(value) != {"schema_version", "trend_keys"}:
        raise ManualReviewLedgerError("trend key catalog 字段无效。")
    if value.get("schema_version") != TREND_KEY_CATALOG_SCHEMA_VERSION:
        raise ManualReviewLedgerError("trend key catalog schema_version 不受支持。")
    return _string_list(
        value.get("trend_keys"), field="trend_keys", maximum=200, required=True
    )


def _normalize_freeze_library_rows(
    rows: Sequence[object],
) -> dict[tuple[str, str], dict[str, object]]:
    result: dict[tuple[str, str], dict[str, object]] = {}
    ordinals: set[int] = set()
    for index, raw in enumerate(rows):
        if not isinstance(raw, Mapping) or set(raw) != _FREEZE_LIBRARY_KEYS:
            raise ManualReviewLedgerError(f"freeze library 第 {index + 1} 行字段无效。")
        if raw.get("schema_version") != FREEZE_LIBRARY_SCHEMA_VERSION:
            raise ManualReviewLedgerError("freeze library schema_version 无效。")
        kind = _canonical_entity_kind(raw.get("entity_kind"), freeze=True)
        entity_id = _entity_id(raw.get("entity_id"), entity_kind=kind, field="entity_id")
        identity = (kind, entity_id)
        if identity in result:
            raise ManualReviewLedgerError(f"freeze library 实体重复：{kind}:{entity_id}")
        lifecycle = str(raw.get("lifecycle") or "")
        if kind == "candidate_item":
            if lifecycle != "candidate":
                raise ManualReviewLedgerError("候选 freeze lifecycle 必须是 candidate。")
            normalized_lifecycle = "candidate_item"
        else:
            if lifecycle not in {"sampling", "shipped"}:
                raise ManualReviewLedgerError("正式产品 freeze lifecycle 无效。")
            normalized_lifecycle = lifecycle
        if raw.get("eligible_state") != "active":
            raise ManualReviewLedgerError("freeze library 仅允许 active eligible 实体。")
        visual_status = str(raw.get("visual_status") or "")
        if visual_status not in _FREEZE_VISUAL_STATUSES:
            raise ManualReviewLedgerError("freeze library visual_status 无效。")
        existing_category = raw.get("existing_category")
        existing_description = raw.get("existing_description")
        if (
            not isinstance(existing_category, Mapping)
            or existing_category.get("reference_only") is not True
        ):
            raise ManualReviewLedgerError("freeze 旧分类必须明确 reference_only=true。")
        if (
            not isinstance(existing_description, Mapping)
            or existing_description.get("reference_only") is not True
        ):
            raise ManualReviewLedgerError("freeze 旧描述必须明确 reference_only=true。")
        image_asset_ids = _string_list(
            raw.get("image_asset_ids"), field="freeze.image_asset_ids",
            maximum=MAX_ASSETS_PER_ENTITY,
        )
        if _nonnegative_int(raw.get("image_count"), field="image_count") != len(image_asset_ids):
            raise ManualReviewLedgerError("freeze library image_count 不一致。")
        ordinal = _positive_int(raw.get("ordinal"), field="ordinal")
        if ordinal in ordinals:
            raise ManualReviewLedgerError("freeze library ordinal 重复。")
        ordinals.add(ordinal)
        result[identity] = {
            "lifecycle_status": normalized_lifecycle,
            "visual_status": visual_status,
            "image_asset_ids": image_asset_ids,
            "header_parse_ok_count": _nonnegative_int(
                raw.get("header_parse_ok_count"), field="header_parse_ok_count"
            ),
            "actual_image_bytes": _nonnegative_int(
                raw.get("actual_image_bytes"), field="actual_image_bytes"
            ),
        }
    if ordinals != set(range(1, len(rows) + 1)):
        raise ManualReviewLedgerError("freeze library ordinal 必须连续覆盖全部实体。")
    return result


def _normalize_freeze_image_rows(
    rows: Sequence[object],
) -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for index, raw in enumerate(rows):
        if not isinstance(raw, Mapping) or set(raw) != _FREEZE_IMAGE_KEYS:
            raise ManualReviewLedgerError(f"freeze image 第 {index + 1} 行字段无效。")
        if raw.get("schema_version") != FREEZE_IMAGE_SCHEMA_VERSION:
            raise ManualReviewLedgerError("freeze image schema_version 无效。")
        kind = _canonical_entity_kind(raw.get("entity_kind"), freeze=True)
        entity_id = _entity_id(raw.get("entity_id"), entity_kind=kind, field="entity_id")
        asset_id = _identifier(raw.get("asset_id"), field="asset_id")
        asset_key = f"{kind}:{entity_id}:{asset_id}"
        if asset_key in result:
            raise ManualReviewLedgerError(f"freeze image asset 重复：{asset_key}")
        if raw.get("asset_type") != "image":
            raise ManualReviewLedgerError("freeze image asset_type 必须是 image。")
        actual = raw.get("actual")
        if not isinstance(actual, Mapping) or set(actual) != _FREEZE_ACTUAL_KEYS:
            raise ManualReviewLedgerError("freeze image actual 字段无效。")
        header_status = str(actual.get("header_parse_status") or "")
        safety_flag = str(actual.get("safety_flag") or "")
        if header_status not in _FREEZE_HEADER_STATUSES:
            raise ManualReviewLedgerError("freeze image header_parse_status 无效。")
        if safety_flag not in _FREEZE_SAFETY_FLAGS:
            raise ManualReviewLedgerError("freeze image safety_flag 无效。")
        if header_status == "unreadable" and safety_flag:
            raise ManualReviewLedgerError("freeze unreadable 与 safety_flag 语义冲突。")
        database_metadata = raw.get("database_metadata")
        if (
            not isinstance(database_metadata, Mapping)
            or database_metadata.get("reference_only") is not True
        ):
            raise ManualReviewLedgerError(
                "freeze image database_metadata 必须 reference_only=true。"
            )
        lifecycle = str(raw.get("lifecycle") or "")
        if kind == "candidate_item":
            if lifecycle != "candidate":
                raise ManualReviewLedgerError("候选 freeze image lifecycle 无效。")
            normalized_lifecycle = "candidate_item"
        else:
            if lifecycle not in {"sampling", "shipped"}:
                raise ManualReviewLedgerError("正式产品 freeze image lifecycle 无效。")
            normalized_lifecycle = lifecycle
        result[asset_key] = {
            "asset_key": asset_key,
            "asset_id": asset_id,
            "entity_kind": kind,
            "entity_id": entity_id,
            "lifecycle_status": normalized_lifecycle,
            "asset_role": _text(raw.get("asset_role"), field="asset_role", limit=80),
            "original_name": _text(
                raw.get("original_name"), field="original_name", limit=240
            ),
            "sort_order": _nonnegative_int(raw.get("sort_order"), field="sort_order"),
            "stored_relpath": str(raw.get("stored_relpath") or ""),
            "content_sha256": _sha256(actual.get("sha256"), field="actual.sha256"),
            "actual_size_bytes": _nonnegative_int(
                actual.get("size_bytes"), field="actual.size_bytes"
            ),
            "header_parse_status": header_status,
            "safety_flag": safety_flag,
        }
    return result


def _bind_snapshot_and_freeze(
    snapshot: Mapping[str, object],
    freeze_library: Mapping[tuple[str, str], Mapping[str, object]],
    freeze_images: Mapping[str, Mapping[str, object]],
) -> list[dict[str, object]]:
    library_rows = list(snapshot["library_manifest"])
    image_rows = list(snapshot["image_manifest"])
    snapshot_entities = {
        (str(row["entity_kind"]), str(row["entity_id"])): row for row in library_rows
    }
    if set(snapshot_entities) != set(freeze_library):
        missing = sorted(set(snapshot_entities) - set(freeze_library))[:3]
        extra = sorted(set(freeze_library) - set(snapshot_entities))[:3]
        raise ManualReviewLedgerError(
            f"freeze library 与 v4 snapshot 实体不一致；missing={missing}, extra={extra}。"
        )
    snapshot_assets = {str(row["asset_key"]): row for row in image_rows}
    if set(snapshot_assets) != set(freeze_images):
        missing = sorted(set(snapshot_assets) - set(freeze_images))[:3]
        extra = sorted(set(freeze_images) - set(snapshot_assets))[:3]
        raise ManualReviewLedgerError(
            f"freeze image 与 v4 snapshot asset 不一致；missing={missing}, extra={extra}。"
        )
    assets_by_entity: dict[tuple[str, str], list[dict[str, object]]] = {
        identity: [] for identity in snapshot_entities
    }
    for asset_key, snapshot_row in snapshot_assets.items():
        freeze_row = freeze_images[asset_key]
        identity = (str(snapshot_row["entity_kind"]), str(snapshot_row["entity_id"]))
        comparisons = {
            "asset_id": str(snapshot_row["asset_id"]),
            "entity_kind": identity[0],
            "entity_id": identity[1],
            "lifecycle_status": str(snapshot_entities[identity]["lifecycle_status"]),
            "asset_role": str(snapshot_row["asset_role"]),
            "original_name": str(snapshot_row["original_name"]),
            "sort_order": int(snapshot_row["sort_order"]),
            "stored_relpath": str(snapshot_row["stored_relpath"]),
            "content_sha256": str(snapshot_row["content_sha256"]),
            "actual_size_bytes": int(snapshot_row["actual_size_bytes"]),
        }
        for field, expected in comparisons.items():
            if freeze_row[field] != expected:
                raise ManualReviewLedgerError(
                    f"freeze asset {asset_key} 的 {field} 与 v4 snapshot 不一致。"
                )
        if snapshot_row["file_status"] != "available":
            raise ManualReviewLedgerError(
                "当前 freeze 合同要求 v4 snapshot 中每个 asset 均为 available。"
            )
        assets_by_entity[identity].append(
            {
                "asset_key": asset_key,
                "asset_id": str(snapshot_row["asset_id"]),
                "content_sha256": str(snapshot_row["content_sha256"]),
                "file_status": str(snapshot_row["file_status"]),
                "freeze_header_parse_status": str(freeze_row["header_parse_status"]),
                "freeze_safety_flag": str(freeze_row["safety_flag"]),
                "status": "pending",
            }
        )
    entities: list[dict[str, object]] = []
    for identity in sorted(snapshot_entities):
        snapshot_row = snapshot_entities[identity]
        freeze_row = freeze_library[identity]
        assets = sorted(assets_by_entity[identity], key=lambda row: str(row["asset_key"]))
        if sorted(str(row["asset_id"]) for row in assets) != sorted(
            freeze_row["image_asset_ids"]
        ):
            raise ManualReviewLedgerError(
                f"freeze library {identity[0]}:{identity[1]} image_asset_ids 不一致。"
            )
        ok_count = sum(row["freeze_header_parse_status"] == "ok" for row in assets)
        actual_bytes = sum(
            int(snapshot_assets[str(row["asset_key"])]["actual_size_bytes"])
            for row in assets
        )
        expected_visual = (
            "no_image" if not assets else
            "header_parse_ok" if ok_count == len(assets) else
            "header_unreadable" if ok_count == 0 else "partial_header_parse"
        )
        if freeze_row["header_parse_ok_count"] != ok_count:
            raise ManualReviewLedgerError("freeze library header_parse_ok_count 不一致。")
        if freeze_row["actual_image_bytes"] != actual_bytes:
            raise ManualReviewLedgerError("freeze library actual_image_bytes 不一致。")
        if freeze_row["visual_status"] != expected_visual:
            raise ManualReviewLedgerError("freeze library visual_status 与逐asset状态不一致。")
        if freeze_row["lifecycle_status"] != snapshot_row["lifecycle_status"]:
            raise ManualReviewLedgerError("freeze lifecycle 与 v4 snapshot 不一致。")
        entities.append(
            {
                "entity_kind": identity[0],
                "entity_id": identity[1],
                "lifecycle_status": str(snapshot_row["lifecycle_status"]),
                "entity_snapshot_sha256": str(snapshot_row["entity_snapshot_sha256"]),
                "freeze_visual_status": expected_visual,
                "state": "pending",
                "annotation": None,
                "assets": assets,
            }
        )
    return entities


def _initialization_payload(ledger: Mapping[str, object]) -> dict[str, object]:
    roster = []
    for entity in ledger["entities"]:
        roster.append(
            {
                "entity_kind": entity["entity_kind"],
                "entity_id": entity["entity_id"],
                "lifecycle_status": entity["lifecycle_status"],
                "entity_snapshot_sha256": entity["entity_snapshot_sha256"],
                "freeze_visual_status": entity["freeze_visual_status"],
                "assets": [
                    {key: asset[key] for key in _LEDGER_ASSET_KEYS - {"status"}}
                    for asset in entity["assets"]
                ],
            }
        )
    return {
        "source_bindings": ledger["source_bindings"],
        "allowed_trend_keys": ledger["allowed_trend_keys"],
        "entity_roster": roster,
    }


def initialize_ledger(
    *, snapshot_value: object, snapshot_payload: bytes,
    freeze_library_rows: Sequence[object], freeze_library_payload: bytes,
    freeze_image_rows: Sequence[object], freeze_image_payload: bytes,
    trend_key_catalog: object,
) -> dict[str, object]:
    snapshot = _normalize_snapshot(snapshot_value)
    allowed_trend_keys = _normalize_trend_key_catalog(trend_key_catalog)
    entities = _bind_snapshot_and_freeze(
        snapshot,
        _normalize_freeze_library_rows(freeze_library_rows),
        _normalize_freeze_image_rows(freeze_image_rows),
    )
    ledger: dict[str, object] = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "source_bindings": {
            "v4_snapshot_file_sha256": hashlib.sha256(snapshot_payload).hexdigest(),
            "freeze_library_file_sha256": hashlib.sha256(freeze_library_payload).hexdigest(),
            "freeze_image_file_sha256": hashlib.sha256(freeze_image_payload).hexdigest(),
            "library_manifest_sha256": snapshot["library_manifest_sha256"],
            "image_manifest_sha256": snapshot["image_manifest_sha256"],
            "allowed_trend_keys_sha256": digest_value(allowed_trend_keys),
            "eligible_total": len(entities),
            "image_total": sum(len(entity["assets"]) for entity in entities),
        },
        "allowed_trend_keys": allowed_trend_keys,
        "initialization_sha256": "",
        "entities": entities,
        "imported_batches": [],
    }
    ledger["initialization_sha256"] = digest_value(_initialization_payload(ledger))
    return normalize_ledger(ledger)


def _normalize_material_evidence(value: object) -> list[dict[str, str]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ManualReviewLedgerError("material_evidence 必须是数组。")
    if len(value) > MAX_LIST_ITEMS:
        raise ManualReviewLedgerError("material_evidence 数量过多。")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw) != _MATERIAL_EVIDENCE_KEYS:
            raise ManualReviewLedgerError("material_evidence 行字段无效。")
        classification = str(raw.get("classification") or "")
        if classification not in _MATERIAL_CLASSIFICATIONS:
            raise ManualReviewLedgerError("material_evidence.classification 无效。")
        observation = _text(
            raw.get("observation"), field="material_evidence.observation", required=True
        )
        marker = (classification, observation.casefold())
        if marker in seen:
            raise ManualReviewLedgerError("material_evidence 不能重复。")
        seen.add(marker)
        result.append({"classification": classification, "observation": observation})
    return result


def _normalize_visual_observations(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _VISUAL_OBSERVATION_KEYS:
        raise ManualReviewLedgerError("visual_observations 字段无效。")
    return {
        "colors": _string_list(value.get("colors"), field="colors"),
        "material_evidence": _normalize_material_evidence(
            value.get("material_evidence")
        ),
        "forms": _string_list(value.get("forms"), field="forms"),
        "surfaces": _string_list(value.get("surfaces"), field="surfaces"),
        "patterns": _string_list(value.get("patterns"), field="patterns"),
        "crafts": _string_list(value.get("crafts"), field="crafts"),
        "scenes": _string_list(value.get("scenes"), field="scenes"),
    }


def _normalize_annotation(
    value: object, *, entity: Mapping[str, object],
    allowed_trend_keys: Sequence[str],
) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _ANNOTATION_KEYS:
        raise ManualReviewLedgerError("annotation 字段无效；旧字段或 decision 不允许混入。")
    if value.get("schema_version") != ANNOTATION_SCHEMA_VERSION:
        raise ManualReviewLedgerError("annotation schema_version 不受支持。")
    kind = _canonical_entity_kind(value.get("entity_kind"))
    entity_id = _entity_id(value.get("entity_id"), entity_kind=kind, field="entity_id")
    if (kind, entity_id) != (entity["entity_kind"], entity["entity_id"]):
        raise ManualReviewLedgerError("annotation 实体与账本目标不一致。")
    if value.get("legacy_context_used") is not False:
        raise ManualReviewLedgerError("annotation 必须明确 legacy_context_used=false。")
    review_state = str(value.get("review_state") or "")
    if review_state not in _REVIEW_STATES:
        raise ManualReviewLedgerError("annotation.review_state 无效。")
    relevance = str(value.get("summer28_relevance") or "")
    if relevance not in _RELEVANCE_VALUES:
        raise ManualReviewLedgerError("annotation.summer28_relevance 无效。")
    trend_cues = _string_list(
        value.get("trend_cues"), field="trend_cues", maximum=200
    )
    unsupported = sorted(set(trend_cues) - set(allowed_trend_keys))
    if unsupported:
        raise ManualReviewLedgerError(
            "annotation.trend_cues 越界：" + ", ".join(unsupported)
        )
    trend_order = {key: index for index, key in enumerate(allowed_trend_keys)}
    trend_cues.sort(key=lambda item: trend_order[item])

    assets = {str(row["asset_key"]): row for row in entity["assets"]}
    raw_asset_reviews = value.get("asset_reviews")
    if not isinstance(raw_asset_reviews, Sequence) or isinstance(
        raw_asset_reviews, (str, bytes, bytearray)
    ) or len(raw_asset_reviews) > MAX_ASSETS_PER_ENTITY:
        raise ManualReviewLedgerError("annotation.asset_reviews 无效。")
    asset_reviews: list[dict[str, str]] = []
    seen_assets: set[str] = set()
    for raw in raw_asset_reviews:
        if not isinstance(raw, Mapping) or set(raw) != _ASSET_REVIEW_KEYS:
            raise ManualReviewLedgerError("annotation.asset_reviews 行字段无效。")
        asset_key = _text(raw.get("asset_key"), field="asset_key", required=True, limit=260)
        status = str(raw.get("status") or "")
        if status not in _ASSET_REVIEW_STATUSES or asset_key in seen_assets:
            raise ManualReviewLedgerError("annotation asset 状态无效或重复。")
        if asset_key not in assets:
            raise ManualReviewLedgerError(f"annotation 引用了非本实体 asset：{asset_key}")
        source_asset = assets[asset_key]
        if (
            source_asset["freeze_header_parse_status"] == "unreadable"
            and status != "unreadable"
        ):
            raise ManualReviewLedgerError(
                f"freeze unreadable asset 不能标记为 {status}：{asset_key}"
            )
        if source_asset["file_status"] == "missing" and status != "missing":
            raise ManualReviewLedgerError(
                f"snapshot missing asset 不能标记为 {status}：{asset_key}"
            )
        if source_asset["file_status"] == "available" and status == "missing":
            raise ManualReviewLedgerError(
                f"available asset 不能标记 missing：{asset_key}"
            )
        seen_assets.add(asset_key)
        asset_reviews.append({"asset_key": asset_key, "status": status})
    if seen_assets != set(assets):
        missing = sorted(set(assets) - seen_assets)
        raise ManualReviewLedgerError(
            "annotation 漏图，必须逐asset精确覆盖：" + ", ".join(missing[:5])
        )
    asset_reviews.sort(key=lambda row: row["asset_key"])
    if review_state == "reviewed" and (
        not asset_reviews or any(row["status"] != "reviewed" for row in asset_reviews)
    ):
        raise ManualReviewLedgerError(
            "review_state=reviewed 要求实体有图且全部 asset 状态为 reviewed。"
        )

    raw_evidence = value.get("evidence")
    if not isinstance(raw_evidence, Sequence) or isinstance(
        raw_evidence, (str, bytes, bytearray)
    ) or len(raw_evidence) > MAX_LIST_ITEMS:
        raise ManualReviewLedgerError("annotation.evidence 必须是数组。")
    evidence: list[dict[str, object]] = []
    for raw in raw_evidence:
        if not isinstance(raw, Mapping) or set(raw) != _EVIDENCE_KEYS:
            raise ManualReviewLedgerError("annotation.evidence 行字段无效。")
        level = str(raw.get("level") or "")
        if level not in _EVIDENCE_LEVELS:
            raise ManualReviewLedgerError("annotation.evidence.level 只允许 T、V、I。")
        evidence_assets = _string_list(
            raw.get("asset_keys"), field="evidence.asset_keys",
            maximum=MAX_ASSETS_PER_ENTITY,
        )
        if set(evidence_assets) - set(assets):
            raise ManualReviewLedgerError("annotation.evidence 引用了非本实体 asset。")
        pages_value = raw.get("pages")
        if not isinstance(pages_value, Sequence) or isinstance(
            pages_value, (str, bytes, bytearray)
        ) or len(pages_value) > 80:
            raise ManualReviewLedgerError("annotation.evidence.pages 必须是数组。")
        pages = [_positive_int(page, field="evidence.pages") for page in pages_value]
        if len(pages) != len(set(pages)):
            raise ManualReviewLedgerError("annotation.evidence.pages 不能重复。")
        pages.sort()
        if level == "T" and not pages:
            raise ManualReviewLedgerError("T 级 evidence 必须提供趋势文件页码。")
        if level == "V" and not evidence_assets:
            raise ManualReviewLedgerError("V 级 evidence 必须引用至少一个 asset。")
        evidence.append(
            {
                "level": level,
                "statement": _text(
                    raw.get("statement"), field="evidence.statement", required=True
                ),
                "asset_keys": sorted(evidence_assets),
                "pages": pages,
            }
        )
    if review_state == "reviewed" and not evidence:
        raise ManualReviewLedgerError("reviewed annotation 必须包含至少一条 evidence。")
    return {
        "schema_version": ANNOTATION_SCHEMA_VERSION,
        "entity_kind": kind,
        "entity_id": entity_id,
        "review_state": review_state,
        "asset_reviews": asset_reviews,
        "visual_observations": _normalize_visual_observations(
            value.get("visual_observations")
        ),
        "trend_cues": trend_cues,
        "evidence": evidence,
        "uncertainties": _string_list(
            value.get("uncertainties"), field="uncertainties"
        ),
        "summer28_relevance": relevance,
        "legacy_context_used": False,
    }


def normalize_ledger(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _LEDGER_KEYS:
        raise ManualReviewLedgerError("ledger 顶层字段无效。")
    if value.get("schema_version") != LEDGER_SCHEMA_VERSION:
        raise ManualReviewLedgerError("ledger schema_version 不受支持。")
    source = value.get("source_bindings")
    if not isinstance(source, Mapping) or set(source) != _SOURCE_BINDING_KEYS:
        raise ManualReviewLedgerError("ledger source_bindings 字段无效。")
    normalized_source: dict[str, object] = {
        key: _sha256(source.get(key), field=key)
        for key in _SOURCE_BINDING_KEYS if key.endswith("sha256")
    }
    normalized_source.update(
        {
            "eligible_total": _nonnegative_int(
                source.get("eligible_total"), field="eligible_total"
            ),
            "image_total": _nonnegative_int(
                source.get("image_total"), field="image_total"
            ),
        }
    )
    allowed = _string_list(
        value.get("allowed_trend_keys"), field="allowed_trend_keys", maximum=200,
        required=True,
    )
    if normalized_source["allowed_trend_keys_sha256"] != digest_value(allowed):
        raise ManualReviewLedgerError("ledger allowed_trend_keys SHA-256 不一致。")
    raw_entities = value.get("entities")
    if not isinstance(raw_entities, Sequence) or isinstance(
        raw_entities, (str, bytes, bytearray)
    ) or len(raw_entities) > MAX_ENTITIES:
        raise ManualReviewLedgerError("ledger entities 无效。")
    entities: list[dict[str, object]] = []
    identities: set[tuple[str, str]] = set()
    asset_keys: set[str] = set()
    for raw in raw_entities:
        if not isinstance(raw, Mapping) or set(raw) != _LEDGER_ENTITY_KEYS:
            raise ManualReviewLedgerError("ledger entity 字段无效。")
        kind = _canonical_entity_kind(raw.get("entity_kind"))
        entity_id = _entity_id(raw.get("entity_id"), entity_kind=kind, field="entity_id")
        identity = (kind, entity_id)
        if identity in identities:
            raise ManualReviewLedgerError("ledger entity 重复。")
        identities.add(identity)
        lifecycle = str(raw.get("lifecycle_status") or "")
        if lifecycle not in {"candidate_item", "sampling", "shipped"}:
            raise ManualReviewLedgerError("ledger lifecycle_status 无效。")
        if (kind == "candidate_item") != (lifecycle == "candidate_item"):
            raise ManualReviewLedgerError("ledger entity_kind/lifecycle_status 冲突。")
        raw_assets = raw.get("assets")
        if not isinstance(raw_assets, Sequence) or isinstance(
            raw_assets, (str, bytes, bytearray)
        ) or len(raw_assets) > MAX_ASSETS_PER_ENTITY:
            raise ManualReviewLedgerError("ledger entity.assets 无效。")
        assets: list[dict[str, object]] = []
        for source_asset in raw_assets:
            if (
                not isinstance(source_asset, Mapping)
                or set(source_asset) != _LEDGER_ASSET_KEYS
            ):
                raise ManualReviewLedgerError("ledger asset 字段无效。")
            asset_id = _identifier(source_asset.get("asset_id"), field="asset_id")
            asset_key = f"{kind}:{entity_id}:{asset_id}"
            if source_asset.get("asset_key") != asset_key or asset_key in asset_keys:
                raise ManualReviewLedgerError("ledger asset_key 无效或重复。")
            asset_keys.add(asset_key)
            file_status = str(source_asset.get("file_status") or "")
            if file_status != "available":
                raise ManualReviewLedgerError("ledger 当前仅接受 available freeze asset。")
            freeze_header = str(source_asset.get("freeze_header_parse_status") or "")
            freeze_safety = str(source_asset.get("freeze_safety_flag") or "")
            status = str(source_asset.get("status") or "")
            if freeze_header not in _FREEZE_HEADER_STATUSES:
                raise ManualReviewLedgerError("ledger freeze_header_parse_status 无效。")
            if freeze_safety not in _FREEZE_SAFETY_FLAGS:
                raise ManualReviewLedgerError("ledger freeze_safety_flag 无效。")
            if status not in {"pending", "reviewed", "unreadable", "missing"}:
                raise ManualReviewLedgerError("ledger asset status 无效。")
            assets.append(
                {
                    "asset_key": asset_key,
                    "asset_id": asset_id,
                    "content_sha256": _sha256(
                        source_asset.get("content_sha256"), field="content_sha256"
                    ),
                    "file_status": file_status,
                    "freeze_header_parse_status": freeze_header,
                    "freeze_safety_flag": freeze_safety,
                    "status": status,
                }
            )
        assets.sort(key=lambda row: row["asset_key"])
        ok_count = sum(row["freeze_header_parse_status"] == "ok" for row in assets)
        expected_visual = (
            "no_image" if not assets else
            "header_parse_ok" if ok_count == len(assets) else
            "header_unreadable" if ok_count == 0 else "partial_header_parse"
        )
        if raw.get("freeze_visual_status") != expected_visual:
            raise ManualReviewLedgerError("ledger freeze_visual_status 不一致。")
        state = str(raw.get("state") or "")
        annotation_value = raw.get("annotation")
        entity_for_annotation = {
            "entity_kind": kind, "entity_id": entity_id, "assets": assets,
        }
        if state == "pending":
            if annotation_value is not None or any(
                asset["status"] != "pending" for asset in assets
            ):
                raise ManualReviewLedgerError("pending entity 不能带 annotation 或已完成 asset。")
            annotation = None
        elif state in _REVIEW_STATES:
            annotation = _normalize_annotation(
                annotation_value, entity=entity_for_annotation,
                allowed_trend_keys=allowed,
            )
            if annotation["review_state"] != state:
                raise ManualReviewLedgerError("ledger state 与 annotation.review_state 不一致。")
            statuses = {
                row["asset_key"]: row["status"] for row in annotation["asset_reviews"]
            }
            if any(asset["status"] != statuses[asset["asset_key"]] for asset in assets):
                raise ManualReviewLedgerError("ledger asset status 与 annotation 不一致。")
        else:
            raise ManualReviewLedgerError("ledger entity state 无效。")
        entities.append(
            {
                "entity_kind": kind,
                "entity_id": entity_id,
                "lifecycle_status": lifecycle,
                "entity_snapshot_sha256": _sha256(
                    raw.get("entity_snapshot_sha256"), field="entity_snapshot_sha256"
                ),
                "freeze_visual_status": expected_visual,
                "state": state,
                "annotation": annotation,
                "assets": assets,
            }
        )
    entities.sort(key=lambda row: (row["entity_kind"], row["entity_id"]))
    if normalized_source["eligible_total"] != len(entities):
        raise ManualReviewLedgerError("ledger eligible_total 不一致。")
    if normalized_source["image_total"] != sum(len(row["assets"]) for row in entities):
        raise ManualReviewLedgerError("ledger image_total 不一致。")
    raw_batches = value.get("imported_batches")
    if not isinstance(raw_batches, Sequence) or isinstance(
        raw_batches, (str, bytes, bytearray)
    ):
        raise ManualReviewLedgerError("ledger imported_batches 无效。")
    batches: list[dict[str, object]] = []
    seen_batches: set[str] = set()
    for raw in raw_batches:
        if not isinstance(raw, Mapping) or set(raw) != _IMPORTED_BATCH_KEYS:
            raise ManualReviewLedgerError("ledger imported_batch 字段无效。")
        input_digest = _sha256(raw.get("input_sha256"), field="input_sha256")
        if input_digest in seen_batches:
            raise ManualReviewLedgerError("ledger imported batch 重复。")
        seen_batches.add(input_digest)
        batches.append(
            {
                "input_sha256": input_digest,
                "normalized_sha256": _sha256(
                    raw.get("normalized_sha256"), field="normalized_sha256"
                ),
                "entity_total": _positive_int(
                    raw.get("entity_total"), field="entity_total"
                ),
            }
        )
    normalized: dict[str, object] = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "source_bindings": normalized_source,
        "allowed_trend_keys": allowed,
        "initialization_sha256": _sha256(
            value.get("initialization_sha256"), field="initialization_sha256"
        ),
        "entities": entities,
        "imported_batches": batches,
    }
    if normalized["initialization_sha256"] != digest_value(
        _initialization_payload(normalized)
    ):
        raise ManualReviewLedgerError("ledger initialization_sha256 不一致。")
    return normalized


def import_annotations(
    ledger_value: object, annotation_rows: Sequence[object], *,
    annotation_payload: bytes,
) -> dict[str, object]:
    ledger = normalize_ledger(ledger_value)
    input_digest = hashlib.sha256(annotation_payload).hexdigest()
    if any(row["input_sha256"] == input_digest for row in ledger["imported_batches"]):
        raise ManualReviewLedgerError("同一 annotation batch 已导入。")
    entities = {
        (row["entity_kind"], row["entity_id"]): row for row in ledger["entities"]
    }
    normalized_rows: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for raw in annotation_rows:
        if not isinstance(raw, Mapping):
            raise ManualReviewLedgerError("annotation JSONL 每行必须是对象。")
        raw_kind = _canonical_entity_kind(raw.get("entity_kind"))
        raw_id = _entity_id(raw.get("entity_id"), entity_kind=raw_kind, field="entity_id")
        identity = (raw_kind, raw_id)
        if identity in seen:
            raise ManualReviewLedgerError("annotation batch 实体重复。")
        seen.add(identity)
        entity = entities.get(identity)
        if entity is None:
            raise ManualReviewLedgerError(f"annotation 实体不在 eligible 清单：{identity}")
        if entity["state"] != "pending":
            raise ManualReviewLedgerError(f"annotation 实体已经完成，拒绝覆盖：{identity}")
        normalized_rows.append(
            _normalize_annotation(
                raw, entity=entity, allowed_trend_keys=ledger["allowed_trend_keys"]
            )
        )
    if not normalized_rows:
        raise ManualReviewLedgerError("annotation batch 不能为空。")
    for annotation in normalized_rows:
        identity = (annotation["entity_kind"], annotation["entity_id"])
        entity = entities[identity]
        statuses = {
            row["asset_key"]: row["status"] for row in annotation["asset_reviews"]
        }
        entity["state"] = annotation["review_state"]
        entity["annotation"] = annotation
        for asset in entity["assets"]:
            asset["status"] = statuses[asset["asset_key"]]
    ledger["imported_batches"].append(
        {
            "input_sha256": input_digest,
            "normalized_sha256": digest_value(
                sorted(
                    normalized_rows,
                    key=lambda row: (row["entity_kind"], row["entity_id"]),
                )
            ),
            "entity_total": len(normalized_rows),
        }
    )
    return normalize_ledger(ledger)


def ledger_progress(ledger_value: object) -> dict[str, object]:
    ledger = normalize_ledger(ledger_value)
    entity_counts = {"pending": 0, "reviewed": 0, "unreviewable": 0}
    asset_counts = {"pending": 0, "reviewed": 0, "unreadable": 0, "missing": 0}
    for entity in ledger["entities"]:
        entity_counts[entity["state"]] += 1
        for asset in entity["assets"]:
            asset_counts[asset["status"]] += 1
    return {
        "ledger_sha256": digest_value(ledger),
        "eligible_total": len(ledger["entities"]),
        "entity_states": entity_counts,
        "image_total": sum(asset_counts.values()),
        "asset_states": asset_counts,
        "imported_batch_total": len(ledger["imported_batches"]),
        "ready_for_finalize": entity_counts["pending"] == 0,
    }


def _normalize_decisions(
    values: Sequence[object], *, entities: Mapping[tuple[str, str], Mapping[str, object]],
) -> dict[tuple[str, str], str]:
    if not isinstance(values, Sequence) or isinstance(
        values, (str, bytes, bytearray)
    ) or len(values) > MAX_ENTITIES:
        raise ManualReviewLedgerError("selection decisions 必须是数组。")
    decisions: dict[tuple[str, str], str] = {}
    for raw in values:
        if not isinstance(raw, Mapping) or set(raw) != _DECISION_KEYS:
            raise ManualReviewLedgerError("selection decision 行字段无效。")
        if raw.get("schema_version") != DECISION_SCHEMA_VERSION:
            raise ManualReviewLedgerError("selection decision schema_version 不受支持。")
        kind = _canonical_entity_kind(raw.get("entity_kind"))
        entity_id = _entity_id(
            raw.get("entity_id"), entity_kind=kind, field="entity_id"
        )
        identity = (kind, entity_id)
        if identity not in entities:
            raise ManualReviewLedgerError(
                f"selection decision 实体不在 eligible 清单：{identity}"
            )
        if identity in decisions:
            raise ManualReviewLedgerError("selection decision 实体重复。")
        decision = str(raw.get("decision") or "")
        if decision not in _DECISIONS:
            raise ManualReviewLedgerError("selection decision.decision 无效。")
        decisions[identity] = decision
    if set(decisions) != set(entities):
        raise ManualReviewLedgerError(
            "selection decisions 必须逐实体精确覆盖全部 eligible 清单。"
        )
    return decisions


def _normalize_report_item(
    value: object, *, selected: bool,
) -> dict[str, object] | None:
    if not selected:
        if value is not None:
            raise ManualReviewLedgerError("非 selected presentation 不能包含 report_item。")
        return None
    if not isinstance(value, Mapping) or set(value) != _REPORT_ITEM_KEYS:
        raise ManualReviewLedgerError("selected presentation 必须包含完整 report_item。")
    priority = _text(
        value.get("priority"), field="report_item.priority", required=True, limit=1
    ).upper()
    if priority not in {"A", "B", "C"}:
        raise ManualReviewLedgerError("report_item.priority 只允许 A、B 或 C。")
    raw_pages = value.get("evidence_pages")
    if not isinstance(raw_pages, Sequence) or isinstance(
        raw_pages, (str, bytes, bytearray)
    ) or len(raw_pages) > 80:
        raise ManualReviewLedgerError("report_item.evidence_pages 必须是数组。")
    pages = [_positive_int(page, field="report_item.evidence_pages") for page in raw_pages]
    if not pages or len(pages) != len(set(pages)):
        raise ManualReviewLedgerError(
            "report_item.evidence_pages 不能为空或重复。"
        )
    return {
        "position": _text(
            value.get("position"), field="report_item.position", required=True,
            limit=12,
        ),
        "priority": priority,
        "display_label": _text(
            value.get("display_label"), field="report_item.display_label",
            required=True, limit=160,
        ),
        "category_hint": _text(
            value.get("category_hint"), field="report_item.category_hint", limit=80
        ),
        "evidence_pages": pages,
        "tags": _string_list(
            value.get("tags"), field="report_item.tags", maximum=20
        ),
    }


def _normalize_presentations(
    values: object, *, decisions: Mapping[tuple[str, str], str],
) -> dict[tuple[str, str], dict[str, object]]:
    if not isinstance(values, Sequence) or isinstance(
        values, (str, bytes, bytearray)
    ) or len(values) > MAX_ENTITIES:
        raise ManualReviewLedgerError("review_presentations 必须是数组。")
    presentations: dict[tuple[str, str], dict[str, object]] = {}
    for raw in values:
        if not isinstance(raw, Mapping) or set(raw) != _PRESENTATION_KEYS:
            raise ManualReviewLedgerError("review presentation 行字段无效。")
        kind = _canonical_entity_kind(raw.get("entity_kind"))
        entity_id = _entity_id(
            raw.get("entity_id"), entity_kind=kind, field="entity_id"
        )
        identity = (kind, entity_id)
        if identity not in decisions:
            raise ManualReviewLedgerError(
                f"review presentation 实体不在 decisions 清单：{identity}"
            )
        if identity in presentations:
            raise ManualReviewLedgerError("review presentation 实体重复。")
        selected = decisions[identity] == "selected"
        reasons = _string_list(
            raw.get("reasons"), field="presentation.reasons", maximum=4,
            required=True,
        )
        if selected and len(reasons) < 2:
            raise ManualReviewLedgerError("selected presentation 至少需要两条 reasons。")
        presentations[identity] = {
            "conclusion": _text(
                raw.get("conclusion"), field="presentation.conclusion",
                required=True, limit=1_000,
            ),
            "reasons": reasons,
            "differences": _string_list(
                raw.get("differences"), field="presentation.differences", maximum=5
            ),
            "report_item": _normalize_report_item(
                raw.get("report_item"), selected=selected
            ),
        }
    if set(presentations) != set(decisions):
        raise ManualReviewLedgerError(
            "review_presentations 必须逐实体精确覆盖全部 decisions。"
        )
    return presentations


def finalize_recipe(
    ledger_value: object, decision_rows: Sequence[object], recipe_envelope: object,
) -> dict[str, object]:
    ledger = normalize_ledger(ledger_value)
    if any(entity["state"] == "pending" for entity in ledger["entities"]):
        raise ManualReviewLedgerError("ledger 仍有 pending 实体，不能 finalize。")
    entities = {
        (str(row["entity_kind"]), str(row["entity_id"])): row
        for row in ledger["entities"]
    }
    decisions = _normalize_decisions(decision_rows, entities=entities)

    # Validate semantic layer boundaries before presentation copy. This keeps a
    # bad selection decision from being hidden by an unrelated copy error.
    for identity, decision in decisions.items():
        state = str(entities[identity]["state"])
        if decision == "unreviewable":
            if state != "unreviewable":
                raise ManualReviewLedgerError(
                    "decision=unreviewable 只能用于 review_state=unreviewable。"
                )
        elif state != "reviewed":
            raise ManualReviewLedgerError(
                f"decision={decision} 只能用于 review_state=reviewed。"
            )

    if not isinstance(recipe_envelope, Mapping) or set(recipe_envelope) != _ENVELOPE_KEYS:
        raise ManualReviewLedgerError("recipe envelope 顶层字段无效。")
    if recipe_envelope.get("schema_version") != RECIPE_ENVELOPE_SCHEMA_VERSION:
        raise ManualReviewLedgerError("recipe envelope schema_version 不受支持。")
    bindings = ledger["source_bindings"]
    if (
        recipe_envelope.get("expected_library_manifest_sha256")
        != bindings["library_manifest_sha256"]
    ):
        raise ManualReviewLedgerError(
            "recipe envelope library manifest SHA-256 与 ledger 不一致。"
        )
    if (
        recipe_envelope.get("expected_image_manifest_sha256")
        != bindings["image_manifest_sha256"]
    ):
        raise ManualReviewLedgerError(
            "recipe envelope image manifest SHA-256 与 ledger 不一致。"
        )
    trend_filters = _string_list(
        recipe_envelope.get("trend_filters"), field="trend_filters", maximum=200,
        required=True,
    )
    if trend_filters != ledger["allowed_trend_keys"]:
        raise ManualReviewLedgerError(
            "recipe envelope trend_filters 必须与 pinned trend key catalog 完全一致。"
        )
    presentations = _normalize_presentations(
        recipe_envelope.get("review_presentations"), decisions=decisions
    )

    reviews: list[dict[str, object]] = []
    for identity in sorted(entities):
        entity = entities[identity]
        annotation = entity["annotation"]
        if not isinstance(annotation, Mapping):
            raise ManualReviewLedgerError("已完成实体缺少 annotation。")
        decision = decisions[identity]
        if decision == "selected":
            if not annotation["trend_cues"]:
                raise ManualReviewLedgerError(
                    "selected 实体必须至少包含一个 trend_cue。"
                )
            if any(
                review["status"] != "reviewed"
                for review in annotation["asset_reviews"]
            ):
                raise ManualReviewLedgerError(
                    "selected 实体的全部 asset 必须为 reviewed。"
                )
        presentation = presentations[identity]
        reviews.append(
            {
                "entity_kind": identity[0],
                "entity_id": identity[1],
                "decision": decision,
                "conclusion": presentation["conclusion"],
                "trend_keys": list(annotation["trend_cues"]),
                "reasons": list(presentation["reasons"]),
                "differences": list(presentation["differences"]),
                "image_reviews": [
                    {
                        "asset_key": row["asset_key"],
                        "status": row["status"],
                    }
                    for row in annotation["asset_reviews"]
                ],
                "report_item": presentation["report_item"],
            }
        )
    if not any(row["decision"] == "selected" for row in reviews):
        raise ManualReviewLedgerError("final recipe 至少需要一个 selected 实体。")

    recipe = {
        key: recipe_envelope[key]
        for key in _ENVELOPE_KEYS - {"schema_version", "review_presentations"}
    }
    recipe.update(
        {
            "schema_version": MANUAL_RECIPE_SCHEMA_VERSION,
            "trend_filters": trend_filters,
            "reviews": reviews,
        }
    )
    try:
        normalized = _normalize_recipe(recipe)
    except Exception as exc:
        raise ManualReviewLedgerError(f"final recipe 不符合 v4 builder 合同：{exc}") from exc
    return {
        **normalized,
        "reviews": [
            {key: value for key, value in row.items() if key != "record_sha256"}
            for row in normalized["reviews"]
        ],
    }


def _write_new_canonical(file_path: Path, value: object) -> None:
    target = Path(file_path)
    parent = target.parent
    try:
        parent_metadata = parent.lstat()
    except FileNotFoundError as exc:
        raise ManualReviewLedgerError(f"输出目录不存在：{parent}") from exc
    if not stat.S_ISDIR(parent_metadata.st_mode) or stat.S_ISLNK(parent_metadata.st_mode):
        raise ManualReviewLedgerError("输出目录必须是非符号链接目录。")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=parent
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        payload = canonical_bytes(value) + b"\n"
        written = 0
        while written < len(payload):
            written += os.write(descriptor, payload[written:])
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError as exc:
            raise ManualReviewLedgerError(f"拒绝覆盖已有输出：{target}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Summer28 schema-v4 全库视觉审阅本地工作账本"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    initialize = commands.add_parser("init", help="从 snapshot/freeze 初始化账本")
    initialize.add_argument("--snapshot", type=Path, required=True)
    initialize.add_argument("--freeze-library", type=Path, required=True)
    initialize.add_argument("--freeze-images", type=Path, required=True)
    initialize.add_argument("--trend-key-catalog", type=Path, required=True)
    initialize.add_argument("--output", type=Path, required=True)

    import_command = commands.add_parser(
        "import-annotations", help="导入一批主对话 annotation JSONL"
    )
    import_command.add_argument("--ledger", type=Path, required=True)
    import_command.add_argument("--annotations", type=Path, required=True)
    import_command.add_argument("--output", type=Path, required=True)

    progress = commands.add_parser("progress", help="输出账本覆盖进度")
    progress.add_argument("--ledger", type=Path, required=True)

    finalize = commands.add_parser("finalize", help="合并 decisions/envelope 为 v4 recipe")
    finalize.add_argument("--ledger", type=Path, required=True)
    finalize.add_argument("--decisions", type=Path, required=True)
    finalize.add_argument("--recipe-envelope", type=Path, required=True)
    finalize.add_argument("--output", type=Path, required=True)
    return parser


def main() -> int:
    parser = _parser()
    arguments = parser.parse_args()
    try:
        if arguments.command == "init":
            snapshot, snapshot_payload = _load_json_file(
                arguments.snapshot, label="v4 snapshot"
            )
            freeze_library, freeze_library_payload = _load_jsonl_file(
                arguments.freeze_library, label="freeze library"
            )
            freeze_images, freeze_image_payload = _load_jsonl_file(
                arguments.freeze_images, label="freeze images"
            )
            trend_catalog, _trend_payload = _load_json_file(
                arguments.trend_key_catalog, label="trend key catalog"
            )
            result = initialize_ledger(
                snapshot_value=snapshot,
                snapshot_payload=snapshot_payload,
                freeze_library_rows=freeze_library,
                freeze_library_payload=freeze_library_payload,
                freeze_image_rows=freeze_images,
                freeze_image_payload=freeze_image_payload,
                trend_key_catalog=trend_catalog,
            )
            _write_new_canonical(arguments.output, result)
        elif arguments.command == "import-annotations":
            ledger, _ledger_payload = _load_json_file(
                arguments.ledger, label="ledger"
            )
            annotations, annotation_payload = _load_jsonl_file(
                arguments.annotations, label="annotations"
            )
            result = import_annotations(
                ledger, annotations, annotation_payload=annotation_payload
            )
            _write_new_canonical(arguments.output, result)
        elif arguments.command == "progress":
            ledger, _ledger_payload = _load_json_file(
                arguments.ledger, label="ledger"
            )
            print(
                json.dumps(
                    ledger_progress(ledger), ensure_ascii=False, sort_keys=True,
                    indent=2,
                )
            )
        else:
            ledger, _ledger_payload = _load_json_file(
                arguments.ledger, label="ledger"
            )
            decisions, _decision_payload = _load_jsonl_file(
                arguments.decisions, label="selection decisions"
            )
            envelope, _envelope_payload = _load_json_file(
                arguments.recipe_envelope, label="recipe envelope"
            )
            result = finalize_recipe(ledger, decisions, envelope)
            _write_new_canonical(arguments.output, result)
    except (ManualReviewLedgerError, OSError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
