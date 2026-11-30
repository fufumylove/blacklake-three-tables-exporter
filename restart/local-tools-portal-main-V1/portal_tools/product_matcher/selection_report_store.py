from __future__ import annotations

"""Private runtime storage for human-reviewed trend selection reports."""

import fcntl
import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
import uuid
import warnings
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, ContextManager, Mapping, Sequence

from PIL import Image


SELECTION_REPORT_SCHEMA_VERSION = 1
SELECTION_REPORT_MIXED_SCHEMA_VERSION = 2
SELECTION_REPORT_MATCHER_SCHEMA_VERSION = 3
SELECTION_REPORT_MANUAL_SCHEMA_VERSION = 4
SELECTION_REPORT_SUPPORTED_SCHEMA_VERSIONS = {
    SELECTION_REPORT_SCHEMA_VERSION,
    SELECTION_REPORT_MIXED_SCHEMA_VERSION,
    SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
    SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
}
SELECTION_REPORT_MAX_BYTES = 2 * 1024 * 1024
SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES = 32 * 1024 * 1024
SELECTION_REPORT_MAX_ITEMS = 200
SELECTION_REPORT_MAX_COMPARISON_GROUPS = 12
SELECTION_REPORT_MAX_REFERENCE_BYTES = 8 * 1024 * 1024
SELECTION_REPORT_MAX_REFERENCE_PIXELS = 40_000_000
SELECTION_REPORT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MATCHER_CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PRIORITIES = {"A", "B"}
_MANUAL_PRIORITIES = {"A", "B", "C"}
_TOP_LEVEL_KEYS = {
    "schema_version",
    "report_id",
    "title",
    "subtitle",
    "summary",
    "created_at",
    "selection_method",
    "source_document",
    "confirmed_signals",
    "trend_filters",
    "items",
    "comparison_groups",
}
_ITEM_KEYS = {
    "candidate_id",
    "position",
    "priority",
    "display_label",
    "category_hint",
    "evidence_pages",
    "trend_keys",
    "tags",
    "reasons",
    "differences",
}
_MIXED_ITEM_KEYS = (_ITEM_KEYS - {"candidate_id"}) | {"entity_kind", "entity_id"}
_MATCHER_ITEM_KEYS = _MIXED_ITEM_KEYS | {"match_ref"}
_MANUAL_ITEM_KEYS = _MIXED_ITEM_KEYS | {"review_ref"}
_FORMAL_PRODUCT_KEYS = {
    "keycode",
    "name",
    "name_zh",
    "name_en",
    "price",
    "lifecycle_status",
    "similarity",
    "similarity_score",
}
_COMPARISON_GROUP_KEYS = {
    "comparison_id",
    "title",
    "summary",
    "pages",
    "trend_keys",
    "candidate_ids",
    "reference",
}
_MIXED_COMPARISON_GROUP_KEYS = (
    _COMPARISON_GROUP_KEYS - {"candidate_ids"}
) | {"item_positions"}
_REFERENCE_KEYS = {"filename", "sha256", "size_bytes", "width", "height"}
_ENTITY_KINDS = {"product", "candidate_item"}
_MATCH_REF_KEYS = {
    "rank",
    "score",
    "semantic_score",
    "attribute_score",
    "category_score",
    "lexical_score",
}
_MATCHER_PROVENANCE_KEYS = {
    "case_id",
    "case_source_sha256",
    "vision_model",
    "embedding_model",
    "index_version",
    "match_digest",
    "eligible_totals",
    "match_total",
    "selection_policy",
    "reviewer",
    "reviewed_at",
}
_ELIGIBLE_TOTAL_KEYS = {"candidate_item", "sampling", "shipped", "total"}
_MATCHER_TOP_LEVEL_KEYS = _TOP_LEVEL_KEYS | {"matcher_provenance"}
_REVIEW_REF_KEYS = {
    "ledger_record_sha256",
    "eligible_image_total",
    "reviewed_image_total",
    "unreadable_image_total",
    "missing_image_total",
    "coverage_status",
}
_MANUAL_PROVENANCE_KEYS = {
    "review_run_id",
    "thread_ref",
    "source_sha256",
    "reviewer",
    "reviewed_at",
    "selection_policy",
    "analysis_engine",
    "external_ai_used",
    "embedding_used",
    "rubric_version",
    "rubric_sha256",
    "library_manifest_sha256",
    "image_manifest_sha256",
    "review_ledger_sha256",
    "evidence_package_sha256",
    "eligible_totals",
    "reviewed_totals",
    "image_totals",
    "selected_total",
    "coverage_status",
    "legacy_context_policy",
}
_MANUAL_IMAGE_TOTAL_KEYS = {
    "eligible",
    "reviewed",
    "unreadable",
    "missing",
    "entities_without_images",
}
_MANUAL_TOP_LEVEL_KEYS = _TOP_LEVEL_KEYS | {"manual_review_provenance"}
_CURRENT_POINTER_KEYS = {
    "storage_schema_version",
    "report_id",
    "report_sha256",
    "revision",
}
_MATCHER_SELECTION_METHODS = {
    "manual_visual_review",
    "matcher_assisted_manual_review",
}
_MANUAL_SELECTION_METHOD = "codex_conversation_full_library_visual_review"
_MANUAL_ANALYSIS_ENGINE = "codex_conversation"
_MANUAL_LEGACY_CONTEXT_POLICY = "reference_only_not_used_for_conclusions"


class SelectionReportError(ValueError):
    pass


def _text(value: object, *, field: str, limit: int, required: bool = False) -> str:
    normalized = " ".join(str(value or "").strip().split())
    if required and not normalized:
        raise SelectionReportError(f"{field} 不能为空。")
    if len(normalized) > limit:
        raise SelectionReportError(f"{field} 超过 {limit} 个字符。")
    return normalized


def _string_list(
    value: object,
    *,
    field: str,
    item_limit: int = 120,
    max_items: int = 40,
    required: bool = False,
) -> list[str]:
    if value is None:
        rows: Sequence[object] = ()
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        rows = value
    else:
        raise SelectionReportError(f"{field} 必须是数组。")
    if len(rows) > max_items:
        raise SelectionReportError(f"{field} 最多 {max_items} 项。")
    result: list[str] = []
    seen: set[str] = set()
    for raw in rows:
        item = _text(raw, field=field, limit=item_limit, required=True)
        marker = item.casefold()
        if marker in seen:
            continue
        seen.add(marker)
        result.append(item)
    if required and not result:
        raise SelectionReportError(f"{field} 至少需要一项。")
    return result


def _bounded_int(
    value: object,
    *,
    field: str,
    minimum: int,
    maximum: int,
) -> int:
    if isinstance(value, bool):
        raise SelectionReportError(f"{field} 无效。")
    try:
        normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SelectionReportError(f"{field} 无效。") from exc
    if isinstance(value, float) and not value.is_integer():
        raise SelectionReportError(f"{field} 无效。")
    if normalized < minimum or normalized > maximum:
        raise SelectionReportError(f"{field} 必须在 {minimum} 到 {maximum} 之间。")
    return normalized


def _bounded_score(value: object, *, field: str) -> float:
    if isinstance(value, bool):
        raise SelectionReportError(f"{field} 无效。")
    try:
        normalized = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SelectionReportError(f"{field} 无效。") from exc
    if not math.isfinite(normalized) or normalized < 0 or normalized > 1:
        raise SelectionReportError(f"{field} 必须在 0 到 1 之间。")
    return normalized


def _timezone_timestamp(value: object, *, field: str) -> str:
    normalized = _text(value, field=field, limit=64, required=True)
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SelectionReportError(f"{field} 必须是 ISO 8601 时间。") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SelectionReportError(f"{field} 必须带时区。")
    return normalized


def _match_ref(value: object, *, index: int) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"items[{index}].match_ref 必须是对象。")
    unexpected = set(value) - _MATCH_REF_KEYS
    if unexpected:
        raise SelectionReportError(
            f"items[{index}].match_ref 包含未支持字段："
            f"{', '.join(sorted(unexpected))}。"
        )
    result: dict[str, object] = {
        "rank": _bounded_int(
            value.get("rank"),
            field=f"items[{index}].match_ref.rank",
            minimum=1,
            maximum=SELECTION_REPORT_MAX_ITEMS,
        )
    }
    for key in (
        "score",
        "semantic_score",
        "attribute_score",
        "category_score",
        "lexical_score",
    ):
        result[key] = _bounded_score(
            value.get(key), field=f"items[{index}].match_ref.{key}"
        )
    return result


def _matcher_provenance(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("matcher_provenance 必须是对象。")
    unexpected = set(value) - _MATCHER_PROVENANCE_KEYS
    if unexpected:
        raise SelectionReportError(
            "matcher_provenance 包含未支持字段："
            f"{', '.join(sorted(unexpected))}。"
        )
    case_source_sha256 = _text(
        value.get("case_source_sha256"),
        field="matcher_provenance.case_source_sha256",
        limit=64,
        required=True,
    )
    if not _SHA256_RE.fullmatch(case_source_sha256):
        raise SelectionReportError(
            "matcher_provenance.case_source_sha256 必须是小写 SHA-256。"
        )
    match_digest = _text(
        value.get("match_digest"),
        field="matcher_provenance.match_digest",
        limit=64,
        required=True,
    )
    if not _SHA256_RE.fullmatch(match_digest):
        raise SelectionReportError(
            "matcher_provenance.match_digest 必须是小写 SHA-256。"
        )
    eligible_raw = value.get("eligible_totals")
    if not isinstance(eligible_raw, Mapping):
        raise SelectionReportError("matcher_provenance.eligible_totals 必须是对象。")
    unexpected_totals = set(eligible_raw) - _ELIGIBLE_TOTAL_KEYS
    missing_totals = _ELIGIBLE_TOTAL_KEYS - set(eligible_raw)
    if unexpected_totals or missing_totals:
        raise SelectionReportError(
            "matcher_provenance.eligible_totals 必须且只能包含 "
            "candidate_item、sampling、shipped、total。"
        )
    eligible_totals = {
        key: _bounded_int(
            eligible_raw.get(key),
            field=f"matcher_provenance.eligible_totals.{key}",
            minimum=0,
            maximum=2_147_483_647,
        )
        for key in ("candidate_item", "sampling", "shipped", "total")
    }
    calculated_total = (
        eligible_totals["candidate_item"]
        + eligible_totals["sampling"]
        + eligible_totals["shipped"]
    )
    if eligible_totals["total"] != calculated_total:
        raise SelectionReportError(
            "matcher_provenance.eligible_totals.total 与分项合计不一致。"
        )
    match_total = _bounded_int(
        value.get("match_total"),
        field="matcher_provenance.match_total",
        minimum=1,
        maximum=SELECTION_REPORT_MAX_ITEMS,
    )
    if match_total > eligible_totals["total"]:
        raise SelectionReportError(
            "matcher_provenance.match_total 不能超过 eligible_totals.total。"
        )
    case_id = _text(
        value.get("case_id"),
        field="matcher_provenance.case_id",
        limit=128,
        required=True,
    )
    if not _MATCHER_CASE_ID_RE.fullmatch(case_id):
        raise SelectionReportError("matcher_provenance.case_id 无效。")
    return {
        "case_id": case_id,
        "case_source_sha256": case_source_sha256,
        "vision_model": _text(
            value.get("vision_model"),
            field="matcher_provenance.vision_model",
            limit=160,
            required=True,
        ),
        "embedding_model": _text(
            value.get("embedding_model"),
            field="matcher_provenance.embedding_model",
            limit=160,
            required=True,
        ),
        "index_version": _text(
            value.get("index_version"),
            field="matcher_provenance.index_version",
            limit=160,
            required=True,
        ),
        "match_digest": match_digest,
        "eligible_totals": eligible_totals,
        "match_total": match_total,
        "selection_policy": _text(
            value.get("selection_policy"),
            field="matcher_provenance.selection_policy",
            limit=240,
            required=True,
        ),
        "reviewer": _text(
            value.get("reviewer"),
            field="matcher_provenance.reviewer",
            limit=160,
            required=True,
        ),
        "reviewed_at": _timezone_timestamp(
            value.get("reviewed_at"), field="matcher_provenance.reviewed_at"
        ),
    }


def _required_sha256(value: object, *, field: str) -> str:
    digest = _text(value, field=field, limit=64, required=True)
    if not _SHA256_RE.fullmatch(digest):
        raise SelectionReportError(f"{field} 必须是小写 SHA-256。")
    return digest


def _manual_entity_totals(value: object, *, field: str) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"{field} 必须是对象。")
    unexpected = set(value) - _ELIGIBLE_TOTAL_KEYS
    missing = _ELIGIBLE_TOTAL_KEYS - set(value)
    if unexpected or missing:
        raise SelectionReportError(
            f"{field} 必须且只能包含 candidate_item、sampling、shipped、total。"
        )
    result = {
        key: _bounded_int(
            value.get(key),
            field=f"{field}.{key}",
            minimum=0,
            maximum=2_147_483_647,
        )
        for key in ("candidate_item", "sampling", "shipped", "total")
    }
    if result["total"] != (
        result["candidate_item"] + result["sampling"] + result["shipped"]
    ):
        raise SelectionReportError(f"{field}.total 与分项合计不一致。")
    return result


def _manual_image_totals(value: object) -> dict[str, int]:
    field = "manual_review_provenance.image_totals"
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"{field} 必须是对象。")
    unexpected = set(value) - _MANUAL_IMAGE_TOTAL_KEYS
    missing = _MANUAL_IMAGE_TOTAL_KEYS - set(value)
    if unexpected or missing:
        raise SelectionReportError(
            f"{field} 必须且只能包含 eligible、reviewed、unreadable、missing、"
            "entities_without_images。"
        )
    result = {
        key: _bounded_int(
            value.get(key),
            field=f"{field}.{key}",
            minimum=0,
            maximum=2_147_483_647,
        )
        for key in (
            "eligible",
            "reviewed",
            "unreadable",
            "missing",
            "entities_without_images",
        )
    }
    if result["eligible"] != (
        result["reviewed"] + result["unreadable"] + result["missing"]
    ):
        raise SelectionReportError(
            "manual_review_provenance.image_totals.eligible 与图片状态合计不一致。"
        )
    return result


def _manual_review_ref(value: object, *, index: int) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"items[{index}].review_ref 必须是对象。")
    unexpected = set(value) - _REVIEW_REF_KEYS
    missing = _REVIEW_REF_KEYS - set(value)
    if unexpected or missing:
        raise SelectionReportError(
            f"items[{index}].review_ref 字段不完整或包含未支持字段。"
        )
    counts = {
        key: _bounded_int(
            value.get(key),
            field=f"items[{index}].review_ref.{key}",
            minimum=0,
            maximum=2_147_483_647,
        )
        for key in (
            "eligible_image_total",
            "reviewed_image_total",
            "unreadable_image_total",
            "missing_image_total",
        )
    }
    if counts["eligible_image_total"] != (
        counts["reviewed_image_total"]
        + counts["unreadable_image_total"]
        + counts["missing_image_total"]
    ):
        raise SelectionReportError(
            f"items[{index}].review_ref 图片状态合计不一致。"
        )
    coverage_status = _text(
        value.get("coverage_status"),
        field=f"items[{index}].review_ref.coverage_status",
        limit=32,
        required=True,
    )
    expected_status = (
        "complete"
        if counts["eligible_image_total"] > 0
        and counts["reviewed_image_total"] == counts["eligible_image_total"]
        and counts["unreadable_image_total"] == 0
        and counts["missing_image_total"] == 0
        else "no_images"
        if counts["eligible_image_total"] == 0
        else "incomplete"
    )
    if coverage_status != expected_status:
        raise SelectionReportError(
            f"items[{index}].review_ref.coverage_status 与图片计数不一致。"
        )
    if coverage_status != "complete":
        raise SelectionReportError(
            f"items[{index}] 作为视觉选品必须完成该实体全部图片审阅。"
        )
    return {
        "ledger_record_sha256": _required_sha256(
            value.get("ledger_record_sha256"),
            field=f"items[{index}].review_ref.ledger_record_sha256",
        ),
        **counts,
        "coverage_status": coverage_status,
    }


def _manual_review_provenance(value: object) -> dict[str, object]:
    field = "manual_review_provenance"
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"{field} 必须是对象。")
    unexpected = set(value) - _MANUAL_PROVENANCE_KEYS
    missing = _MANUAL_PROVENANCE_KEYS - set(value)
    if unexpected or missing:
        raise SelectionReportError(
            f"{field} 字段不完整或包含未支持字段："
            f"{', '.join(sorted(unexpected | missing))}。"
        )
    try:
        review_run_id = str(uuid.UUID(str(value.get("review_run_id") or "")))
    except (ValueError, AttributeError) as exc:
        raise SelectionReportError(f"{field}.review_run_id 必须是 UUID。") from exc
    thread_ref = _text(
        value.get("thread_ref"), field=f"{field}.thread_ref", limit=128, required=True
    )
    if not _MATCHER_CASE_ID_RE.fullmatch(thread_ref):
        raise SelectionReportError(f"{field}.thread_ref 无效。")
    analysis_engine = _text(
        value.get("analysis_engine"),
        field=f"{field}.analysis_engine",
        limit=80,
        required=True,
    )
    if analysis_engine != _MANUAL_ANALYSIS_ENGINE:
        raise SelectionReportError(
            f"{field}.analysis_engine 只允许 {_MANUAL_ANALYSIS_ENGINE}。"
        )
    if value.get("external_ai_used") is not False:
        raise SelectionReportError(f"{field}.external_ai_used 必须为 false。")
    if value.get("embedding_used") is not False:
        raise SelectionReportError(f"{field}.embedding_used 必须为 false。")
    legacy_policy = _text(
        value.get("legacy_context_policy"),
        field=f"{field}.legacy_context_policy",
        limit=80,
        required=True,
    )
    if legacy_policy != _MANUAL_LEGACY_CONTEXT_POLICY:
        raise SelectionReportError(
            f"{field}.legacy_context_policy 必须明确旧分析仅作参考。"
        )
    eligible_totals = _manual_entity_totals(
        value.get("eligible_totals"), field=f"{field}.eligible_totals"
    )
    reviewed_totals = _manual_entity_totals(
        value.get("reviewed_totals"), field=f"{field}.reviewed_totals"
    )
    if reviewed_totals != eligible_totals:
        raise SelectionReportError(
            f"{field}.reviewed_totals 必须精确覆盖 eligible_totals。"
        )
    image_totals = _manual_image_totals(value.get("image_totals"))
    expected_coverage = (
        "complete"
        if image_totals["eligible"] == image_totals["reviewed"]
        and image_totals["unreadable"] == 0
        and image_totals["missing"] == 0
        and image_totals["entities_without_images"] == 0
        else "incomplete"
    )
    coverage_status = _text(
        value.get("coverage_status"),
        field=f"{field}.coverage_status",
        limit=32,
        required=True,
    )
    if coverage_status != expected_coverage:
        raise SelectionReportError(f"{field}.coverage_status 与全库图片覆盖不一致。")
    return {
        "review_run_id": review_run_id,
        "thread_ref": thread_ref,
        "source_sha256": _required_sha256(
            value.get("source_sha256"), field=f"{field}.source_sha256"
        ),
        "reviewer": _text(
            value.get("reviewer"), field=f"{field}.reviewer", limit=160, required=True
        ),
        "reviewed_at": _timezone_timestamp(
            value.get("reviewed_at"), field=f"{field}.reviewed_at"
        ),
        "selection_policy": _text(
            value.get("selection_policy"),
            field=f"{field}.selection_policy",
            limit=500,
            required=True,
        ),
        "analysis_engine": analysis_engine,
        "external_ai_used": False,
        "embedding_used": False,
        "rubric_version": _text(
            value.get("rubric_version"),
            field=f"{field}.rubric_version",
            limit=120,
            required=True,
        ),
        "rubric_sha256": _required_sha256(
            value.get("rubric_sha256"), field=f"{field}.rubric_sha256"
        ),
        "library_manifest_sha256": _required_sha256(
            value.get("library_manifest_sha256"),
            field=f"{field}.library_manifest_sha256",
        ),
        "image_manifest_sha256": _required_sha256(
            value.get("image_manifest_sha256"),
            field=f"{field}.image_manifest_sha256",
        ),
        "review_ledger_sha256": _required_sha256(
            value.get("review_ledger_sha256"),
            field=f"{field}.review_ledger_sha256",
        ),
        "evidence_package_sha256": _required_sha256(
            value.get("evidence_package_sha256"),
            field=f"{field}.evidence_package_sha256",
        ),
        "eligible_totals": eligible_totals,
        "reviewed_totals": reviewed_totals,
        "image_totals": image_totals,
        "selected_total": _bounded_int(
            value.get("selected_total"),
            field=f"{field}.selected_total",
            minimum=1,
            maximum=SELECTION_REPORT_MAX_ITEMS,
        ),
        "coverage_status": coverage_status,
        "legacy_context_policy": legacy_policy,
    }


def _reference_filename(value: object) -> str:
    if not isinstance(value, str):
        raise SelectionReportError("comparison_groups.reference.filename 不能为空。")
    filename = value.strip()
    if not filename or len(filename) > 240:
        raise SelectionReportError("comparison_groups.reference.filename 无效。")
    if (
        filename in {".", ".."}
        or filename.startswith(".")
        or "/" in filename
        or "\\" in filename
        or Path(filename).name != filename
        or any(ord(character) < 32 or ord(character) == 127 for character in filename)
    ):
        raise SelectionReportError("comparison_groups.reference.filename 无效。")
    if Path(filename).suffix.lower() != ".png":
        raise SelectionReportError("comparison_groups.reference 首版只支持 PNG。")
    return filename


def _comparison_reference(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("comparison_groups.reference 必须是对象。")
    unexpected = set(value) - _REFERENCE_KEYS
    if unexpected:
        raise SelectionReportError(
            "comparison_groups.reference 包含未支持字段："
            f"{', '.join(sorted(unexpected))}。"
        )
    digest = _text(
        value.get("sha256"),
        field="comparison_groups.reference.sha256",
        limit=64,
        required=True,
    )
    if not _SHA256_RE.fullmatch(digest):
        raise SelectionReportError(
            "comparison_groups.reference.sha256 必须是小写 SHA-256。"
        )
    size_bytes = _bounded_int(
        value.get("size_bytes"),
        field="comparison_groups.reference.size_bytes",
        minimum=1,
        maximum=SELECTION_REPORT_MAX_REFERENCE_BYTES,
    )
    width = _bounded_int(
        value.get("width"),
        field="comparison_groups.reference.width",
        minimum=1,
        maximum=SELECTION_REPORT_MAX_REFERENCE_PIXELS,
    )
    height = _bounded_int(
        value.get("height"),
        field="comparison_groups.reference.height",
        minimum=1,
        maximum=SELECTION_REPORT_MAX_REFERENCE_PIXELS,
    )
    if width * height > SELECTION_REPORT_MAX_REFERENCE_PIXELS:
        raise SelectionReportError("comparison_groups.reference 图片不能超过 4000 万像素。")
    return {
        "filename": _reference_filename(value.get("filename")),
        "sha256": digest,
        "size_bytes": size_bytes,
        "width": width,
        "height": height,
    }


def _source_document(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("source_document 必须是对象。")
    raw_name = _text(
        value.get("name"), field="source_document.name", limit=240, required=True
    ).replace("\\", "/")
    name = Path(raw_name).name
    if not name:
        raise SelectionReportError("source_document.name 无效。")
    digest = _text(
        value.get("sha256"), field="source_document.sha256", limit=64, required=True
    )
    if not _SHA256_RE.fullmatch(digest):
        raise SelectionReportError("source_document.sha256 必须是小写 SHA-256。")
    page_count = value.get("page_count")
    try:
        normalized_pages = int(page_count)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SelectionReportError("source_document.page_count 无效。") from exc
    if normalized_pages < 1 or normalized_pages > 80:
        raise SelectionReportError("source_document.page_count 必须在 1 到 80 之间。")
    return {"name": name, "sha256": digest, "page_count": normalized_pages}


def _confirmed_signals(value: object, *, page_count: int) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("confirmed_signals 必须是对象。")
    array_fields = (
        "target_categories",
        "colors",
        "materials",
        "forms",
        "patterns",
        "style_moods",
        "functional_features",
        "use_scenarios",
        "target_audiences",
        "negative_constraints",
        "uncertainties",
    )
    normalized: dict[str, object] = {
        key: _string_list(value.get(key), field=f"confirmed_signals.{key}")
        for key in array_fields
    }
    normalized["summary"] = _text(
        value.get("summary"), field="confirmed_signals.summary", limit=2000, required=True
    )
    confidence = value.get("confidence")
    if confidence is None:
        normalized["confidence"] = None
    else:
        try:
            numeric = float(confidence)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SelectionReportError("confirmed_signals.confidence 无效。") from exc
        if not math.isfinite(numeric) or numeric < 0 or numeric > 1:
            raise SelectionReportError("confirmed_signals.confidence 必须在 0 到 1 之间。")
        normalized["confidence"] = numeric
    evidence = value.get("evidence") or []
    if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes, bytearray)):
        raise SelectionReportError("confirmed_signals.evidence 必须是数组。")
    if len(evidence) > 120:
        raise SelectionReportError("confirmed_signals.evidence 最多 120 项。")
    normalized_evidence: list[dict[str, object]] = []
    for row in evidence:
        if not isinstance(row, Mapping):
            raise SelectionReportError("confirmed_signals.evidence 项必须是对象。")
        try:
            page = int(row.get("page"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise SelectionReportError("confirmed_signals.evidence.page 无效。") from exc
        if page < 1 or page > page_count:
            raise SelectionReportError("confirmed_signals.evidence.page 超出趋势文件页数。")
        normalized_evidence.append(
            {
                "page": page,
                "region": _text(row.get("region"), field="evidence.region", limit=160),
                "signal": _text(
                    row.get("signal"), field="evidence.signal", limit=500, required=True
                ),
            }
        )
    normalized["evidence"] = normalized_evidence
    return normalized


def _report_item(value: object, *, index: int, page_count: int) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"items[{index}] 必须是对象。")
    unexpected = set(value) - _ITEM_KEYS
    forbidden = unexpected & _FORMAL_PRODUCT_KEYS
    if forbidden:
        raise SelectionReportError(
            f"候选素材不能包含正式产品字段：{', '.join(sorted(forbidden))}。"
        )
    if unexpected:
        raise SelectionReportError(
            f"items[{index}] 包含未支持字段：{', '.join(sorted(unexpected))}。"
        )
    try:
        candidate_id = str(uuid.UUID(str(value.get("candidate_id") or "")))
    except (ValueError, AttributeError) as exc:
        raise SelectionReportError(f"items[{index}].candidate_id 无效。") from exc
    priority = _text(value.get("priority"), field="priority", limit=1, required=True).upper()
    if priority not in _PRIORITIES:
        raise SelectionReportError("priority 只允许 A 或 B。")
    pages = value.get("evidence_pages") or []
    if not isinstance(pages, Sequence) or isinstance(pages, (str, bytes, bytearray)):
        raise SelectionReportError("evidence_pages 必须是数组。")
    normalized_pages: list[int] = []
    for raw in pages:
        try:
            page = int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SelectionReportError("evidence_pages 含无效页码。") from exc
        if page < 1 or page > page_count:
            raise SelectionReportError("evidence_pages 超出趋势文件页数。")
        if page not in normalized_pages:
            normalized_pages.append(page)
    if not normalized_pages:
        raise SelectionReportError("evidence_pages 至少需要一页。")
    reasons = _string_list(
        value.get("reasons"), field="reasons", item_limit=500, max_items=4, required=True
    )
    if len(reasons) < 2:
        raise SelectionReportError("reasons 必须包含 2 到 4 条具体理由。")
    return {
        "candidate_id": candidate_id,
        "position": _text(value.get("position"), field="position", limit=12, required=True),
        "priority": priority,
        "display_label": _text(
            value.get("display_label"), field="display_label", limit=160, required=True
        ),
        "category_hint": _text(value.get("category_hint"), field="category_hint", limit=80),
        "evidence_pages": normalized_pages,
        "trend_keys": _string_list(
            value.get("trend_keys"), field="trend_keys", max_items=20, required=True
        ),
        "tags": _string_list(value.get("tags"), field="tags", max_items=20),
        "reasons": reasons,
        "differences": _string_list(
            value.get("differences"), field="differences", item_limit=500, max_items=4
        ),
    }


def _mixed_entity_id(value: object, *, index: int, entity_kind: str) -> str:
    if entity_kind == "candidate_item":
        try:
            return str(uuid.UUID(str(value or "")))
        except (ValueError, AttributeError) as exc:
            raise SelectionReportError(
                f"items[{index}].entity_id 必须是候选素材 UUID。"
            ) from exc
    product_id = _bounded_int(
        value,
        field=f"items[{index}].entity_id",
        minimum=1,
        maximum=2_147_483_647,
    )
    return str(product_id)


def _mixed_report_item(
    value: object,
    *,
    index: int,
    page_count: int,
    matcher_assisted: bool = False,
    manual_reviewed: bool = False,
) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"items[{index}] 必须是对象。")
    if matcher_assisted and manual_reviewed:
        raise SelectionReportError("报告条目不能同时声明 Matcher 与 Codex 直接审阅。")
    supported_keys = (
        _MATCHER_ITEM_KEYS
        if matcher_assisted
        else _MANUAL_ITEM_KEYS
        if manual_reviewed
        else _MIXED_ITEM_KEYS
    )
    unexpected = set(value) - supported_keys
    forbidden = unexpected & (_FORMAL_PRODUCT_KEYS | {"candidate_id"})
    if forbidden:
        raise SelectionReportError(
            "混排报告条目不能保存资料库实体字段："
            f"{', '.join(sorted(forbidden))}。"
        )
    if unexpected:
        raise SelectionReportError(
            f"items[{index}] 包含未支持字段：{', '.join(sorted(unexpected))}。"
        )
    entity_kind = _text(
        value.get("entity_kind"),
        field=f"items[{index}].entity_kind",
        limit=32,
        required=True,
    )
    if entity_kind not in _ENTITY_KINDS:
        raise SelectionReportError(
            f"items[{index}].entity_kind 只允许 product 或 candidate_item。"
        )
    entity_id = _mixed_entity_id(
        value.get("entity_id"),
        index=index,
        entity_kind=entity_kind,
    )
    priority = _text(
        value.get("priority"), field="priority", limit=1, required=True
    ).upper()
    allowed_priorities = _MANUAL_PRIORITIES if manual_reviewed else _PRIORITIES
    if priority not in allowed_priorities:
        if manual_reviewed:
            raise SelectionReportError("schema v4 priority 只允许 A、B 或 C。")
        raise SelectionReportError("priority 只允许 A 或 B。")
    pages = value.get("evidence_pages") or []
    if not isinstance(pages, Sequence) or isinstance(
        pages, (str, bytes, bytearray)
    ):
        raise SelectionReportError("evidence_pages 必须是数组。")
    normalized_pages: list[int] = []
    for raw in pages:
        page = _bounded_int(
            raw,
            field="evidence_pages",
            minimum=1,
            maximum=page_count,
        )
        if page not in normalized_pages:
            normalized_pages.append(page)
    if not normalized_pages:
        raise SelectionReportError("evidence_pages 至少需要一页。")
    reasons = _string_list(
        value.get("reasons"),
        field="reasons",
        item_limit=500,
        max_items=4,
        required=True,
    )
    if len(reasons) < 2:
        raise SelectionReportError("reasons 必须包含 2 到 4 条具体理由。")
    result = {
        "entity_kind": entity_kind,
        "entity_id": entity_id,
        "position": _text(
            value.get("position"), field="position", limit=12, required=True
        ),
        "priority": priority,
        "display_label": _text(
            value.get("display_label"),
            field="display_label",
            limit=160,
            required=True,
        ),
        "category_hint": _text(
            value.get("category_hint"), field="category_hint", limit=80
        ),
        "evidence_pages": normalized_pages,
        "trend_keys": _string_list(
            value.get("trend_keys"),
            field="trend_keys",
            max_items=20,
            required=True,
        ),
        "tags": _string_list(value.get("tags"), field="tags", max_items=20),
        "reasons": reasons,
        "differences": _string_list(
            value.get("differences"),
            field="differences",
            item_limit=500,
            max_items=5 if matcher_assisted or manual_reviewed else 4,
        ),
    }
    if matcher_assisted:
        result["match_ref"] = _match_ref(value.get("match_ref"), index=index)
    if manual_reviewed:
        result["review_ref"] = _manual_review_ref(value.get("review_ref"), index=index)
    return result


def _comparison_group(
    value: object,
    *,
    index: int,
    page_count: int,
    supported_trends: set[str],
    supported_candidate_ids: set[str],
) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"comparison_groups[{index}] 必须是对象。")
    unexpected = set(value) - _COMPARISON_GROUP_KEYS
    if unexpected:
        raise SelectionReportError(
            f"comparison_groups[{index}] 包含未支持字段："
            f"{', '.join(sorted(unexpected))}。"
        )
    comparison_id = _text(
        value.get("comparison_id"),
        field=f"comparison_groups[{index}].comparison_id",
        limit=80,
        required=True,
    )
    if not SELECTION_REPORT_ID_RE.fullmatch(comparison_id):
        raise SelectionReportError("comparison_id 只允许小写字母、数字和连字符。")

    pages_raw = value.get("pages")
    if not isinstance(pages_raw, Sequence) or isinstance(
        pages_raw, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups.pages 必须是数组。")
    if len(pages_raw) > page_count:
        raise SelectionReportError(
            f"comparison_groups.pages 最多 {page_count} 项。"
        )
    pages: list[int] = []
    for raw_page in pages_raw:
        page = _bounded_int(
            raw_page,
            field="comparison_groups.pages",
            minimum=1,
            maximum=page_count,
        )
        if page not in pages:
            pages.append(page)
    if not pages:
        raise SelectionReportError("comparison_groups.pages 至少需要一页。")

    trend_keys = _string_list(
        value.get("trend_keys"),
        field="comparison_groups.trend_keys",
        max_items=20,
        required=True,
    )
    unsupported_trends = sorted(set(trend_keys) - supported_trends)
    if unsupported_trends:
        raise SelectionReportError(
            "comparison_groups.trend_keys 未包含在 trend_filters："
            f"{', '.join(unsupported_trends)}。"
        )

    candidate_values = value.get("candidate_ids")
    if not isinstance(candidate_values, Sequence) or isinstance(
        candidate_values, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups.candidate_ids 必须是数组。")
    if len(candidate_values) < 1 or len(candidate_values) > 8:
        raise SelectionReportError("comparison_groups.candidate_ids 必须包含 1 到 8 项。")
    candidate_ids: list[str] = []
    for raw_candidate_id in candidate_values:
        try:
            candidate_id = str(uuid.UUID(str(raw_candidate_id or "")))
        except (ValueError, AttributeError) as exc:
            raise SelectionReportError(
                "comparison_groups.candidate_ids 含无效 UUID。"
            ) from exc
        if candidate_id not in supported_candidate_ids:
            raise SelectionReportError(
                "comparison_groups.candidate_ids 必须引用本报告 items。"
            )
        if candidate_id in candidate_ids:
            raise SelectionReportError("comparison_groups.candidate_ids 不能重复。")
        candidate_ids.append(candidate_id)

    return {
        "comparison_id": comparison_id,
        "title": _text(
            value.get("title"),
            field=f"comparison_groups[{index}].title",
            limit=200,
            required=True,
        ),
        "summary": _text(
            value.get("summary"),
            field=f"comparison_groups[{index}].summary",
            limit=1000,
            required=True,
        ),
        "pages": pages,
        "trend_keys": trend_keys,
        "candidate_ids": candidate_ids,
        "reference": _comparison_reference(value.get("reference")),
    }


def _mixed_comparison_group(
    value: object,
    *,
    index: int,
    page_count: int,
    supported_trends: set[str],
    supported_positions: set[str],
    maximum_items: int = 8,
) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError(f"comparison_groups[{index}] 必须是对象。")
    unexpected = set(value) - _MIXED_COMPARISON_GROUP_KEYS
    if unexpected:
        raise SelectionReportError(
            f"comparison_groups[{index}] 包含未支持字段："
            f"{', '.join(sorted(unexpected))}。"
        )
    comparison_id = _text(
        value.get("comparison_id"),
        field=f"comparison_groups[{index}].comparison_id",
        limit=80,
        required=True,
    )
    if not SELECTION_REPORT_ID_RE.fullmatch(comparison_id):
        raise SelectionReportError("comparison_id 只允许小写字母、数字和连字符。")
    pages_raw = value.get("pages")
    if not isinstance(pages_raw, Sequence) or isinstance(
        pages_raw, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups.pages 必须是数组。")
    if len(pages_raw) > page_count:
        raise SelectionReportError(f"comparison_groups.pages 最多 {page_count} 项。")
    pages: list[int] = []
    for raw_page in pages_raw:
        page = _bounded_int(
            raw_page,
            field="comparison_groups.pages",
            minimum=1,
            maximum=page_count,
        )
        if page not in pages:
            pages.append(page)
    if not pages:
        raise SelectionReportError("comparison_groups.pages 至少需要一页。")
    trend_keys = _string_list(
        value.get("trend_keys"),
        field="comparison_groups.trend_keys",
        max_items=20,
        required=True,
    )
    unsupported_trends = sorted(set(trend_keys) - supported_trends)
    if unsupported_trends:
        raise SelectionReportError(
            "comparison_groups.trend_keys 未包含在 trend_filters："
            f"{', '.join(unsupported_trends)}。"
        )
    position_values = value.get("item_positions")
    if not isinstance(position_values, Sequence) or isinstance(
        position_values, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups.item_positions 必须是数组。")
    if len(position_values) < 1 or len(position_values) > maximum_items:
        raise SelectionReportError(
            f"comparison_groups.item_positions 必须包含 1 到 {maximum_items} 项。"
        )
    item_positions: list[str] = []
    for raw_position in position_values:
        position = _text(
            raw_position,
            field="comparison_groups.item_positions",
            limit=12,
            required=True,
        )
        if position.casefold() not in supported_positions:
            raise SelectionReportError(
                "comparison_groups.item_positions 必须引用本报告 items.position。"
            )
        if position.casefold() in {item.casefold() for item in item_positions}:
            raise SelectionReportError(
                "comparison_groups.item_positions 不能重复。"
            )
        item_positions.append(position)
    return {
        "comparison_id": comparison_id,
        "title": _text(
            value.get("title"),
            field=f"comparison_groups[{index}].title",
            limit=200,
            required=True,
        ),
        "summary": _text(
            value.get("summary"),
            field=f"comparison_groups[{index}].summary",
            limit=1000,
            required=True,
        ),
        "pages": pages,
        "trend_keys": trend_keys,
        "item_positions": item_positions,
        "reference": _comparison_reference(value.get("reference")),
    }


def _normalize_selection_report_v1(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("选品报告必须是 JSON 对象。")
    unexpected = set(value) - _TOP_LEVEL_KEYS
    if unexpected:
        raise SelectionReportError(f"报告包含未支持字段：{', '.join(sorted(unexpected))}。")
    try:
        schema_version = int(value.get("schema_version") or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SelectionReportError("选品报告 schema_version 不受支持。") from exc
    if schema_version != SELECTION_REPORT_SCHEMA_VERSION:
        raise SelectionReportError("选品报告 schema_version 不受支持。")
    report_id = _text(value.get("report_id"), field="report_id", limit=80, required=True)
    if not SELECTION_REPORT_ID_RE.fullmatch(report_id):
        raise SelectionReportError("report_id 只允许小写字母、数字和连字符。")
    source_document = _source_document(value.get("source_document"))
    items_raw = value.get("items")
    if not isinstance(items_raw, Sequence) or isinstance(items_raw, (str, bytes, bytearray)):
        raise SelectionReportError("items 必须是数组。")
    if not items_raw or len(items_raw) > SELECTION_REPORT_MAX_ITEMS:
        raise SelectionReportError(
            f"items 必须包含 1 到 {SELECTION_REPORT_MAX_ITEMS} 项。"
        )
    trend_filters = _string_list(
        value.get("trend_filters"), field="trend_filters", max_items=40, required=True
    )
    items = [
        _report_item(item, index=index, page_count=int(source_document["page_count"]))
        for index, item in enumerate(items_raw)
    ]
    candidate_ids = [str(item["candidate_id"]) for item in items]
    positions = [str(item["position"]).casefold() for item in items]
    if len(candidate_ids) != len(set(candidate_ids)):
        raise SelectionReportError("同一候选素材不能在一份报告中重复。")
    if len(positions) != len(set(positions)):
        raise SelectionReportError("报告 position 不能重复。")
    supported_trends = set(trend_filters)
    unsupported_trends = sorted(
        {
            str(trend)
            for item in items
            for trend in item.get("trend_keys") or []
            if str(trend) not in supported_trends
        }
    )
    if unsupported_trends:
        raise SelectionReportError(
            f"items.trend_keys 未包含在 trend_filters：{', '.join(unsupported_trends)}。"
        )
    comparison_values = value.get("comparison_groups")
    if comparison_values is None:
        comparison_values = []
    if not isinstance(comparison_values, Sequence) or isinstance(
        comparison_values, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups 必须是数组。")
    if len(comparison_values) > SELECTION_REPORT_MAX_COMPARISON_GROUPS:
        raise SelectionReportError(
            f"comparison_groups 最多 {SELECTION_REPORT_MAX_COMPARISON_GROUPS} 项。"
        )
    comparison_groups = [
        _comparison_group(
            group,
            index=index,
            page_count=int(source_document["page_count"]),
            supported_trends=supported_trends,
            supported_candidate_ids=set(candidate_ids),
        )
        for index, group in enumerate(comparison_values)
    ]
    comparison_ids = [str(group["comparison_id"]) for group in comparison_groups]
    if len(comparison_ids) != len(set(comparison_ids)):
        raise SelectionReportError("comparison_id 不能重复。")
    selection_method = _text(
        value.get("selection_method"), field="selection_method", limit=80, required=True
    )
    if selection_method != "manual_visual_review":
        raise SelectionReportError("selection_method 只允许 manual_visual_review。")
    return {
        "schema_version": SELECTION_REPORT_SCHEMA_VERSION,
        "report_id": report_id,
        "title": _text(value.get("title"), field="title", limit=200, required=True),
        "subtitle": _text(value.get("subtitle"), field="subtitle", limit=500),
        "summary": _text(value.get("summary"), field="summary", limit=2000, required=True),
        "created_at": _text(value.get("created_at"), field="created_at", limit=64, required=True),
        "selection_method": selection_method,
        "source_document": source_document,
        "confirmed_signals": _confirmed_signals(
            value.get("confirmed_signals"), page_count=int(source_document["page_count"])
        ),
        "trend_filters": trend_filters,
        "items": items,
        "comparison_groups": comparison_groups,
    }


def _normalize_selection_report_v2(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("选品报告必须是 JSON 对象。")
    unexpected = set(value) - _TOP_LEVEL_KEYS
    if unexpected:
        raise SelectionReportError(
            f"报告包含未支持字段：{', '.join(sorted(unexpected))}。"
        )
    report_id = _text(value.get("report_id"), field="report_id", limit=80, required=True)
    if not SELECTION_REPORT_ID_RE.fullmatch(report_id):
        raise SelectionReportError("report_id 只允许小写字母、数字和连字符。")
    source_document = _source_document(value.get("source_document"))
    page_count = int(source_document["page_count"])
    items_raw = value.get("items")
    if not isinstance(items_raw, Sequence) or isinstance(
        items_raw, (str, bytes, bytearray)
    ):
        raise SelectionReportError("items 必须是数组。")
    if not items_raw or len(items_raw) > SELECTION_REPORT_MAX_ITEMS:
        raise SelectionReportError(
            f"items 必须包含 1 到 {SELECTION_REPORT_MAX_ITEMS} 项。"
        )
    trend_filters = _string_list(
        value.get("trend_filters"),
        field="trend_filters",
        max_items=40,
        required=True,
    )
    items = [
        _mixed_report_item(item, index=index, page_count=page_count)
        for index, item in enumerate(items_raw)
    ]
    entity_keys = [
        (str(item["entity_kind"]), str(item["entity_id"])) for item in items
    ]
    positions = [str(item["position"]).casefold() for item in items]
    if len(entity_keys) != len(set(entity_keys)):
        raise SelectionReportError("同一资料库实体不能在一份报告中重复。")
    if len(positions) != len(set(positions)):
        raise SelectionReportError("报告 position 不能重复。")
    supported_trends = set(trend_filters)
    unsupported_trends = sorted(
        {
            str(trend)
            for item in items
            for trend in item.get("trend_keys") or []
            if str(trend) not in supported_trends
        }
    )
    if unsupported_trends:
        raise SelectionReportError(
            f"items.trend_keys 未包含在 trend_filters：{', '.join(unsupported_trends)}。"
        )
    comparison_values = value.get("comparison_groups")
    if comparison_values is None:
        comparison_values = []
    if not isinstance(comparison_values, Sequence) or isinstance(
        comparison_values, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups 必须是数组。")
    if len(comparison_values) > SELECTION_REPORT_MAX_COMPARISON_GROUPS:
        raise SelectionReportError(
            f"comparison_groups 最多 {SELECTION_REPORT_MAX_COMPARISON_GROUPS} 项。"
        )
    comparison_groups = [
        _mixed_comparison_group(
            group,
            index=index,
            page_count=page_count,
            supported_trends=supported_trends,
            supported_positions=set(positions),
        )
        for index, group in enumerate(comparison_values)
    ]
    comparison_ids = [str(group["comparison_id"]) for group in comparison_groups]
    if len(comparison_ids) != len(set(comparison_ids)):
        raise SelectionReportError("comparison_id 不能重复。")
    selection_method = _text(
        value.get("selection_method"),
        field="selection_method",
        limit=80,
        required=True,
    )
    if selection_method != "manual_visual_review":
        raise SelectionReportError(
            "selection_method 只允许 manual_visual_review。"
        )
    return {
        "schema_version": SELECTION_REPORT_MIXED_SCHEMA_VERSION,
        "report_id": report_id,
        "title": _text(value.get("title"), field="title", limit=200, required=True),
        "subtitle": _text(value.get("subtitle"), field="subtitle", limit=500),
        "summary": _text(
            value.get("summary"), field="summary", limit=2000, required=True
        ),
        "created_at": _text(
            value.get("created_at"), field="created_at", limit=64, required=True
        ),
        "selection_method": selection_method,
        "source_document": source_document,
        "confirmed_signals": _confirmed_signals(
            value.get("confirmed_signals"), page_count=page_count
        ),
        "trend_filters": trend_filters,
        "items": items,
        "comparison_groups": comparison_groups,
    }


def _normalize_selection_report_v3(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("选品报告必须是 JSON 对象。")
    unexpected = set(value) - _MATCHER_TOP_LEVEL_KEYS
    if unexpected:
        raise SelectionReportError(
            f"报告包含未支持字段：{', '.join(sorted(unexpected))}。"
        )
    report_id = _text(value.get("report_id"), field="report_id", limit=80, required=True)
    if not SELECTION_REPORT_ID_RE.fullmatch(report_id):
        raise SelectionReportError("report_id 只允许小写字母、数字和连字符。")
    source_document = _source_document(value.get("source_document"))
    page_count = int(source_document["page_count"])
    provenance = _matcher_provenance(value.get("matcher_provenance"))
    if provenance["case_source_sha256"] != source_document["sha256"]:
        raise SelectionReportError(
            "matcher_provenance.case_source_sha256 与 source_document.sha256 不一致。"
        )
    items_raw = value.get("items")
    if not isinstance(items_raw, Sequence) or isinstance(
        items_raw, (str, bytes, bytearray)
    ):
        raise SelectionReportError("items 必须是数组。")
    if not items_raw or len(items_raw) > SELECTION_REPORT_MAX_ITEMS:
        raise SelectionReportError(
            f"items 必须包含 1 到 {SELECTION_REPORT_MAX_ITEMS} 项。"
        )
    if len(items_raw) > int(provenance["match_total"]):
        raise SelectionReportError("items 数量不能超过 matcher_provenance.match_total。")
    trend_filters = _string_list(
        value.get("trend_filters"),
        field="trend_filters",
        max_items=40,
        required=True,
    )
    items = [
        _mixed_report_item(
            item,
            index=index,
            page_count=page_count,
            matcher_assisted=True,
        )
        for index, item in enumerate(items_raw)
    ]
    entity_keys = [
        (str(item["entity_kind"]), str(item["entity_id"])) for item in items
    ]
    positions = [str(item["position"]).casefold() for item in items]
    ranks = [int(dict(item["match_ref"])["rank"]) for item in items]
    if len(entity_keys) != len(set(entity_keys)):
        raise SelectionReportError("同一资料库实体不能在一份报告中重复。")
    if len(positions) != len(set(positions)):
        raise SelectionReportError("报告 position 不能重复。")
    if len(ranks) != len(set(ranks)):
        raise SelectionReportError("items.match_ref.rank 不能重复。")
    if any(rank > int(provenance["match_total"]) for rank in ranks):
        raise SelectionReportError(
            "items.match_ref.rank 不能超过 matcher_provenance.match_total。"
        )
    supported_trends = set(trend_filters)
    unsupported_trends = sorted(
        {
            str(trend)
            for item in items
            for trend in item.get("trend_keys") or []
            if str(trend) not in supported_trends
        }
    )
    if unsupported_trends:
        raise SelectionReportError(
            f"items.trend_keys 未包含在 trend_filters：{', '.join(unsupported_trends)}。"
        )
    comparison_values = value.get("comparison_groups")
    if comparison_values is None:
        comparison_values = []
    if not isinstance(comparison_values, Sequence) or isinstance(
        comparison_values, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups 必须是数组。")
    if len(comparison_values) > SELECTION_REPORT_MAX_COMPARISON_GROUPS:
        raise SelectionReportError(
            f"comparison_groups 最多 {SELECTION_REPORT_MAX_COMPARISON_GROUPS} 项。"
        )
    comparison_groups = [
        _mixed_comparison_group(
            group,
            index=index,
            page_count=page_count,
            supported_trends=supported_trends,
            supported_positions=set(positions),
        )
        for index, group in enumerate(comparison_values)
    ]
    comparison_ids = [str(group["comparison_id"]) for group in comparison_groups]
    if len(comparison_ids) != len(set(comparison_ids)):
        raise SelectionReportError("comparison_id 不能重复。")
    selection_method = _text(
        value.get("selection_method"),
        field="selection_method",
        limit=80,
        required=True,
    )
    if selection_method not in _MATCHER_SELECTION_METHODS:
        raise SelectionReportError(
            "schema v3 selection_method 只允许 manual_visual_review 或 "
            "matcher_assisted_manual_review。"
        )
    return {
        "schema_version": SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
        "report_id": report_id,
        "title": _text(value.get("title"), field="title", limit=200, required=True),
        "subtitle": _text(value.get("subtitle"), field="subtitle", limit=500),
        "summary": _text(
            value.get("summary"), field="summary", limit=2000, required=True
        ),
        "created_at": _text(
            value.get("created_at"), field="created_at", limit=64, required=True
        ),
        "selection_method": selection_method,
        "source_document": source_document,
        "confirmed_signals": _confirmed_signals(
            value.get("confirmed_signals"), page_count=page_count
        ),
        "trend_filters": trend_filters,
        "items": items,
        "comparison_groups": comparison_groups,
        "matcher_provenance": provenance,
    }


def _normalize_selection_report_v4(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("选品报告必须是 JSON 对象。")
    unexpected = set(value) - _MANUAL_TOP_LEVEL_KEYS
    if unexpected:
        raise SelectionReportError(
            f"报告包含未支持字段：{', '.join(sorted(unexpected))}。"
        )
    report_id = _text(value.get("report_id"), field="report_id", limit=80, required=True)
    if not SELECTION_REPORT_ID_RE.fullmatch(report_id):
        raise SelectionReportError("report_id 只允许小写字母、数字和连字符。")
    source_document = _source_document(value.get("source_document"))
    page_count = int(source_document["page_count"])
    provenance = _manual_review_provenance(value.get("manual_review_provenance"))
    if provenance["source_sha256"] != source_document["sha256"]:
        raise SelectionReportError(
            "manual_review_provenance.source_sha256 与 source_document.sha256 不一致。"
        )
    items_raw = value.get("items")
    if not isinstance(items_raw, Sequence) or isinstance(
        items_raw, (str, bytes, bytearray)
    ):
        raise SelectionReportError("items 必须是数组。")
    if not items_raw or len(items_raw) > SELECTION_REPORT_MAX_ITEMS:
        raise SelectionReportError(
            f"items 必须包含 1 到 {SELECTION_REPORT_MAX_ITEMS} 项。"
        )
    if len(items_raw) != int(provenance["selected_total"]):
        raise SelectionReportError(
            "items 数量必须等于 manual_review_provenance.selected_total。"
        )
    trend_filters = _string_list(
        value.get("trend_filters"),
        field="trend_filters",
        max_items=40,
        required=True,
    )
    items = [
        _mixed_report_item(
            item,
            index=index,
            page_count=page_count,
            manual_reviewed=True,
        )
        for index, item in enumerate(items_raw)
    ]
    entity_keys = [
        (str(item["entity_kind"]), str(item["entity_id"])) for item in items
    ]
    positions = [str(item["position"]).casefold() for item in items]
    ledger_digests = [str(dict(item["review_ref"])["ledger_record_sha256"]) for item in items]
    if len(entity_keys) != len(set(entity_keys)):
        raise SelectionReportError("同一资料库实体不能在一份报告中重复。")
    if len(positions) != len(set(positions)):
        raise SelectionReportError("报告 position 不能重复。")
    if len(ledger_digests) != len(set(ledger_digests)):
        raise SelectionReportError("items.review_ref.ledger_record_sha256 不能重复。")
    supported_trends = set(trend_filters)
    unsupported_trends = sorted(
        {
            str(trend)
            for item in items
            for trend in item.get("trend_keys") or []
            if str(trend) not in supported_trends
        }
    )
    if unsupported_trends:
        raise SelectionReportError(
            f"items.trend_keys 未包含在 trend_filters：{', '.join(unsupported_trends)}。"
        )
    comparison_values = value.get("comparison_groups")
    if comparison_values is None:
        comparison_values = []
    if not isinstance(comparison_values, Sequence) or isinstance(
        comparison_values, (str, bytes, bytearray)
    ):
        raise SelectionReportError("comparison_groups 必须是数组。")
    if len(comparison_values) > SELECTION_REPORT_MAX_COMPARISON_GROUPS:
        raise SelectionReportError(
            f"comparison_groups 最多 {SELECTION_REPORT_MAX_COMPARISON_GROUPS} 项。"
        )
    comparison_groups = [
        _mixed_comparison_group(
            group,
            index=index,
            page_count=page_count,
            supported_trends=supported_trends,
            supported_positions=set(positions),
            maximum_items=10,
        )
        for index, group in enumerate(comparison_values)
    ]
    comparison_ids = [str(group["comparison_id"]) for group in comparison_groups]
    if len(comparison_ids) != len(set(comparison_ids)):
        raise SelectionReportError("comparison_id 不能重复。")
    selection_method = _text(
        value.get("selection_method"),
        field="selection_method",
        limit=80,
        required=True,
    )
    if selection_method != _MANUAL_SELECTION_METHOD:
        raise SelectionReportError(
            f"schema v4 selection_method 只允许 {_MANUAL_SELECTION_METHOD}。"
        )
    return {
        "schema_version": SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
        "report_id": report_id,
        "title": _text(value.get("title"), field="title", limit=200, required=True),
        "subtitle": _text(value.get("subtitle"), field="subtitle", limit=500),
        "summary": _text(
            value.get("summary"), field="summary", limit=2000, required=True
        ),
        "created_at": _timezone_timestamp(value.get("created_at"), field="created_at"),
        "selection_method": selection_method,
        "source_document": source_document,
        "confirmed_signals": _confirmed_signals(
            value.get("confirmed_signals"), page_count=page_count
        ),
        "trend_filters": trend_filters,
        "items": items,
        "comparison_groups": comparison_groups,
        "manual_review_provenance": provenance,
    }


def normalize_selection_report(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SelectionReportError("选品报告必须是 JSON 对象。")
    try:
        schema_version = int(value.get("schema_version") or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SelectionReportError("选品报告 schema_version 不受支持。") from exc
    if schema_version not in SELECTION_REPORT_SUPPORTED_SCHEMA_VERSIONS:
        raise SelectionReportError("选品报告 schema_version 不受支持。")
    if schema_version == SELECTION_REPORT_SCHEMA_VERSION:
        return _normalize_selection_report_v1(value)
    if schema_version == SELECTION_REPORT_MIXED_SCHEMA_VERSION:
        return _normalize_selection_report_v2(value)
    if schema_version == SELECTION_REPORT_MATCHER_SCHEMA_VERSION:
        return _normalize_selection_report_v3(value)
    return _normalize_selection_report_v4(value)


def canonical_selection_report_bytes(report: Mapping[str, object]) -> bytes:
    source = dict(report)
    source.pop("sha256", None)
    normalized = normalize_selection_report(source)
    payload = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(payload) > SELECTION_REPORT_MAX_BYTES:
        raise SelectionReportError("选品报告超过 2MB。")
    return payload


def selection_report_digest(report: Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_selection_report_bytes(report)).hexdigest()


def _safe_report_path(report_root: Path, report_id: object) -> Path:
    normalized = _text(report_id, field="report_id", limit=80, required=True)
    if not SELECTION_REPORT_ID_RE.fullmatch(normalized):
        raise SelectionReportError("report_id 无效。")
    return Path(report_root) / f"{normalized}.json"


def _revision_directory(
    report_root: Path,
    *,
    report_id: str,
    report_sha256: str,
    create: bool,
) -> Path:
    if not SELECTION_REPORT_ID_RE.fullmatch(report_id):
        raise SelectionReportError("report_id 无效。")
    if not _SHA256_RE.fullmatch(report_sha256):
        raise SelectionReportError("选品报告 SHA-256 无效。")
    current = Path(report_root)
    _validated_directory(current, label="报告目录", private=True)
    for name, label in (
        ("_revisions", "选品报告修订目录"),
        (report_id, "选品报告 ID 修订目录"),
        (report_sha256, "选品报告版本目录"),
    ):
        current = current / name
        if create:
            _ensure_private_directory(current, label=label)
        else:
            _validated_directory(current, label=label, private=True)
    return current


def _current_pointer_bytes(*, report_id: str, report_sha256: str) -> bytes:
    revision = f"_revisions/{report_id}/{report_sha256}/report.json"
    return _metadata_payload(
        {
            "storage_schema_version": 1,
            "report_id": report_id,
            "report_sha256": report_sha256,
            "revision": revision,
        }
    )


def _read_report_file(path: Path) -> bytes:
    try:
        before = path.lstat()
    except FileNotFoundError:
        raise
    if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise SelectionReportError("选品报告不是普通文件。")
    if int(before.st_nlink) != 1 or int(before.st_size) > SELECTION_REPORT_MAX_BYTES:
        raise SelectionReportError("选品报告文件状态无效。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            or not stat.S_ISREG(opened.st_mode)
            or int(opened.st_nlink) != 1
        ):
            raise SelectionReportError("选品报告在读取时发生变化。")
        chunks: list[bytes] = []
        remaining = SELECTION_REPORT_MAX_BYTES + 1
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
            or stat.S_IMODE(after.st_mode) != stat.S_IMODE(opened.st_mode)
        ):
            raise SelectionReportError("选品报告在读取时发生变化。")
    finally:
        os.close(descriptor)
    payload = b"".join(chunks)
    if len(payload) != int(opened.st_size):
        raise SelectionReportError("选品报告读取长度发生变化。")
    if len(payload) > SELECTION_REPORT_MAX_BYTES:
        raise SelectionReportError("选品报告超过 2MB。")
    return payload


def _decode_report_payload(
    payload: bytes, *, expected_report_id: object | None = None
) -> dict[str, object]:
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SelectionReportError("选品报告 JSON 无效。") from exc
    normalized = normalize_selection_report(decoded)
    if expected_report_id is not None and normalized["report_id"] != str(
        expected_report_id
    ):
        raise SelectionReportError("选品报告文件名与 report_id 不一致。")
    normalized["sha256"] = hashlib.sha256(payload).hexdigest()
    return normalized


def _resolve_current_report_payload(
    report_root: Path,
    payload: bytes,
    *,
    expected_report_id: object,
) -> tuple[dict[str, object], bytes]:
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SelectionReportError("选品报告 JSON 无效。") from exc
    if (
        isinstance(decoded, Mapping)
        and decoded.get("storage_schema_version") == 1
    ):
        if set(decoded) != _CURRENT_POINTER_KEYS:
            raise SelectionReportError("选品报告 current pointer 字段无效。")
        report_id = _text(
            decoded.get("report_id"), field="report_id", limit=80, required=True
        )
        if report_id != str(expected_report_id) or not SELECTION_REPORT_ID_RE.fullmatch(
            report_id
        ):
            raise SelectionReportError("选品报告 current pointer report_id 无效。")
        report_sha256 = str(decoded.get("report_sha256") or "")
        if not _SHA256_RE.fullmatch(report_sha256):
            raise SelectionReportError("选品报告 current pointer SHA-256 无效。")
        expected_revision = f"_revisions/{report_id}/{report_sha256}/report.json"
        if str(decoded.get("revision") or "") != expected_revision:
            raise SelectionReportError("选品报告 current pointer revision 无效。")
        revision_directory = _revision_directory(
            report_root,
            report_id=report_id,
            report_sha256=report_sha256,
            create=False,
        )
        revision_path = revision_directory / "report.json"
        revision_payload = _read_report_file(revision_path)
        if hashlib.sha256(revision_payload).hexdigest() != report_sha256:
            raise SelectionReportError("选品报告修订内容 SHA-256 与 pointer 不一致。")
        revision = _decode_report_payload(
            revision_payload, expected_report_id=expected_report_id
        )
        if str(revision["sha256"]) != report_sha256:
            raise SelectionReportError("选品报告修订内容 SHA-256 无效。")
        return revision, revision_payload
    return (
        _decode_report_payload(payload, expected_report_id=expected_report_id),
        payload,
    )


def load_selection_report_document(path: Path) -> dict[str, object]:
    """Safely load and normalize an import source without mutating runtime state."""

    try:
        payload = _read_report_file(Path(path))
    except FileNotFoundError as exc:
        raise SelectionReportError("选品报告源文件不存在。") from exc
    normalized = _decode_report_payload(payload)
    normalized.pop("sha256", None)
    return normalized


def _validated_directory(path: Path, *, label: str, private: bool = False) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise SelectionReportError(f"{label}不存在。") from exc
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise SelectionReportError(f"{label}无效。")
    if private and stat.S_IMODE(metadata.st_mode) != 0o700:
        raise SelectionReportError(f"{label}权限无效。")


def _ensure_private_directory(path: Path, *, label: str) -> None:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _validated_directory(path, label=label)
    os.chmod(path, 0o700)
    _validated_directory(path, label=label, private=True)


def _read_regular_file(
    path: Path,
    *,
    max_bytes: int,
    expected_size: int,
    label: str,
    require_private: bool = False,
) -> bytes:
    try:
        before = path.lstat()
    except FileNotFoundError as exc:
        raise SelectionReportError(f"{label}不存在。") from exc
    if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise SelectionReportError(f"{label}不是普通文件。")
    if int(before.st_nlink) != 1:
        raise SelectionReportError(f"{label}链接状态无效。")
    if int(before.st_size) != expected_size or int(before.st_size) > max_bytes:
        raise SelectionReportError(f"{label}大小与报告声明不一致。")
    if require_private and stat.S_IMODE(before.st_mode) != 0o600:
        raise SelectionReportError(f"{label}权限无效。")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise SelectionReportError(f"{label}无法安全读取。") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
            or not stat.S_ISREG(opened.st_mode)
            or int(opened.st_nlink) != 1
            or int(opened.st_size) != expected_size
        ):
            raise SelectionReportError(f"{label}在读取时发生变化。")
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
            or int(after.st_nlink) != 1
            or (
                require_private
                and stat.S_IMODE(after.st_mode) != 0o600
            )
        ):
            raise SelectionReportError(f"{label}在读取时发生变化。")
    finally:
        os.close(descriptor)
    payload = b"".join(chunks)
    if len(payload) != expected_size or len(payload) > max_bytes:
        raise SelectionReportError(f"{label}大小与报告声明不一致。")
    return payload


def _validate_png_payload(
    payload: bytes,
    reference: Mapping[str, object],
    *,
    label: str,
) -> None:
    digest = hashlib.sha256(payload).hexdigest()
    if digest != str(reference["sha256"]):
        raise SelectionReportError(f"{label} SHA-256 与报告声明不一致。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(payload)) as image:
                if image.format != "PNG":
                    raise SelectionReportError(f"{label}不是有效 PNG。")
                width, height = image.size
                if width * height > SELECTION_REPORT_MAX_REFERENCE_PIXELS:
                    raise SelectionReportError(f"{label}不能超过 4000 万像素。")
                if (width, height) != (
                    int(reference["width"]),
                    int(reference["height"]),
                ):
                    raise SelectionReportError(f"{label}尺寸与报告声明不一致。")
                image.verify()
    except SelectionReportError:
        raise
    except Exception as exc:
        raise SelectionReportError(f"{label}不是有效 PNG。") from exc


def _reference_directory(
    report_root: Path,
    *,
    report_id: str,
    report_sha256: str,
    create: bool,
) -> Path:
    if not SELECTION_REPORT_ID_RE.fullmatch(report_id):
        raise SelectionReportError("report_id 无效。")
    if not _SHA256_RE.fullmatch(report_sha256):
        raise SelectionReportError("选品报告 SHA-256 无效。")
    current = Path(report_root)
    _validated_directory(current, label="报告目录", private=True)
    for name, label in (
        ("_references", "对照素材目录"),
        (report_id, "报告对照素材目录"),
        (report_sha256, "版本对照素材目录"),
    ):
        current = current / name
        if create:
            _ensure_private_directory(current, label=label)
        else:
            _validated_directory(current, label=label, private=True)
    return current


def _reference_target(reference_directory: Path, comparison_id: object) -> Path:
    normalized = _text(
        comparison_id,
        field="comparison_id",
        limit=80,
        required=True,
    )
    if not SELECTION_REPORT_ID_RE.fullmatch(normalized):
        raise SelectionReportError("comparison_id 无效。")
    return reference_directory / f"{normalized}.png"


def _read_and_validate_reference(
    path: Path,
    reference: Mapping[str, object],
    *,
    label: str,
    require_private: bool,
) -> bytes:
    payload = _read_regular_file(
        path,
        max_bytes=SELECTION_REPORT_MAX_REFERENCE_BYTES,
        expected_size=int(reference["size_bytes"]),
        label=label,
        require_private=require_private,
    )
    _validate_png_payload(payload, reference, label=label)
    return payload


def _install_reference_assets(
    report_root: Path,
    normalized: Mapping[str, object],
    *,
    report_sha256: str,
    reference_source_root: Path,
) -> None:
    source_root = Path(reference_source_root)
    _validated_directory(source_root, label="对照素材源目录")

    prepared: list[tuple[Mapping[str, object], Mapping[str, object], bytes]] = []
    for raw_group in normalized.get("comparison_groups") or []:
        group = dict(raw_group)
        reference = dict(group["reference"])
        source_path = source_root / str(reference["filename"])
        payload = _read_and_validate_reference(
            source_path,
            reference,
            label=f"对照素材 {reference['filename']}",
            require_private=False,
        )
        prepared.append((group, reference, payload))

    destination_directory = _reference_directory(
        report_root,
        report_id=str(normalized["report_id"]),
        report_sha256=report_sha256,
        create=True,
    )
    for group, reference, payload in prepared:
        target = _reference_target(destination_directory, group["comparison_id"])
        if os.path.lexists(target):
            _read_and_validate_reference(
                target,
                reference,
                label=f"已安装对照素材 {group['comparison_id']}",
                require_private=True,
            )
            continue
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".selection-reference-",
            suffix=".tmp",
            dir=destination_directory,
        )
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb", closefd=True) as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            descriptor = -1
            try:
                os.link(temporary, target, follow_symlinks=False)
            except FileExistsError:
                _read_and_validate_reference(
                    target,
                    reference,
                    label=f"已安装对照素材 {group['comparison_id']}",
                    require_private=True,
                )
            finally:
                temporary.unlink(missing_ok=True)
            directory_fd = os.open(
                destination_directory,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)


def _verify_installed_references(
    report_root: Path,
    report: Mapping[str, object],
) -> None:
    groups = report.get("comparison_groups") or []
    if not groups:
        return
    report_sha256 = str(report.get("sha256") or selection_report_digest(report))
    reference_directory = _reference_directory(
        report_root,
        report_id=str(report["report_id"]),
        report_sha256=report_sha256,
        create=False,
    )
    for raw_group in groups:
        group = dict(raw_group)
        reference = dict(group["reference"])
        _read_and_validate_reference(
            _reference_target(reference_directory, group["comparison_id"]),
            reference,
            label=f"已安装对照素材 {group['comparison_id']}",
            require_private=True,
        )


def load_selection_report(report_root: Path, report_id: object) -> dict[str, object] | None:
    root = Path(report_root)
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(root_stat.st_mode) or stat.S_ISLNK(root_stat.st_mode):
        raise SelectionReportError("报告目录无效。")
    path = _safe_report_path(root, report_id)
    try:
        payload = _read_report_file(path)
    except FileNotFoundError:
        return None
    report, _report_payload = _resolve_current_report_payload(
        root,
        payload,
        expected_report_id=report_id,
    )
    return report


def load_selection_report_reference(
    report_root: Path,
    report_id: object,
    reference_id: object,
) -> dict[str, object] | None:
    report = load_selection_report(report_root, report_id)
    if report is None:
        return None
    normalized_reference_id = _text(
        reference_id,
        field="reference_id",
        limit=80,
        required=True,
    )
    if not SELECTION_REPORT_ID_RE.fullmatch(normalized_reference_id):
        raise SelectionReportError("reference_id 无效。")
    group = next(
        (
            dict(raw_group)
            for raw_group in report.get("comparison_groups") or []
            if str(raw_group.get("comparison_id") or "") == normalized_reference_id
        ),
        None,
    )
    if group is None:
        return None
    reference = dict(group["reference"])
    reference_directory = _reference_directory(
        Path(report_root),
        report_id=str(report["report_id"]),
        report_sha256=str(report["sha256"]),
        create=False,
    )
    payload = _read_and_validate_reference(
        _reference_target(reference_directory, normalized_reference_id),
        reference,
        label=f"已安装对照素材 {normalized_reference_id}",
        require_private=True,
    )
    return {
        "payload": payload,
        "reference": reference,
        "comparison_id": normalized_reference_id,
        "report_sha256": report["sha256"],
    }


def scan_selection_reports(report_root: Path) -> dict[str, object]:
    root = Path(report_root)
    if not root.exists():
        return {"reports": [], "errors": []}
    try:
        root_stat = root.lstat()
    except OSError as exc:
        return {"reports": [], "errors": [{"filename": "", "error": str(exc)}]}
    if not stat.S_ISDIR(root_stat.st_mode) or stat.S_ISLNK(root_stat.st_mode):
        return {"reports": [], "errors": [{"filename": "", "error": "报告目录无效。"}]}
    reports: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    for path in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
        if path.suffix.lower() != ".json":
            continue
        try:
            report = load_selection_report(root, path.stem)
            if report is not None:
                reports.append(report)
        except (OSError, SelectionReportError) as exc:
            errors.append({"filename": path.name, "error": str(exc)})
    reports.sort(key=lambda item: (str(item.get("created_at") or ""), str(item["report_id"])), reverse=True)
    return {"reports": reports, "errors": errors}


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def _selection_report_write_lock(report_root: Path):
    """Serialize report checks and replacements with a private, non-symlink lock."""

    lock_path = Path(report_root) / ".selection-report.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise SelectionReportError("无法安全打开选品报告写锁。") from exc
    try:
        opened = os.fstat(descriptor)
        try:
            path_metadata = lock_path.lstat()
        except FileNotFoundError as exc:
            raise SelectionReportError("选品报告写锁在打开时发生变化。") from exc
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(path_metadata.st_mode)
            or stat.S_ISLNK(path_metadata.st_mode)
            or int(opened.st_nlink) != 1
            or (opened.st_dev, opened.st_ino)
            != (path_metadata.st_dev, path_metadata.st_ino)
        ):
            raise SelectionReportError("选品报告写锁状态无效。")
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        locked = os.fstat(descriptor)
        path_metadata = lock_path.lstat()
        if (
            not stat.S_ISREG(locked.st_mode)
            or int(locked.st_nlink) != 1
            or stat.S_IMODE(locked.st_mode) != 0o600
            or (locked.st_dev, locked.st_ino)
            != (path_metadata.st_dev, path_metadata.st_ino)
        ):
            raise SelectionReportError("选品报告写锁在加锁时发生变化。")
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(descriptor)
        except OSError:
            pass


def _private_report_directory(
    report_root: Path, *, collection: str, report_id: str
) -> Path:
    if collection not in {"_history", "_audit"}:
        raise SelectionReportError("选品报告元数据目录无效。")
    if not SELECTION_REPORT_ID_RE.fullmatch(report_id):
        raise SelectionReportError("report_id 无效。")
    collection_root = Path(report_root) / collection
    _ensure_private_directory(collection_root, label="选品报告元数据目录")
    report_directory = collection_root / report_id
    _ensure_private_directory(report_directory, label="选品报告版本元数据目录")
    return report_directory


def _atomic_private_replace(
    path: Path,
    payload: bytes,
    *,
    allow_durability_warning: bool = False,
) -> str | None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    cleanup_temporary = True
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = -1
        os.replace(temporary, path)
        cleanup_temporary = False
        try:
            _fsync_directory(path.parent)
        except OSError as exc:
            if allow_durability_warning:
                return f"目录 fsync 失败：{exc}"
            raise SelectionReportError(f"{path.name} 已替换但目录 fsync 失败。") from exc
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if cleanup_temporary:
            temporary.unlink(missing_ok=True)


def _install_private_once(
    path: Path,
    payload: bytes,
    *,
    label: str,
    max_bytes: int | None = None,
) -> bool:
    byte_limit = max_bytes or max(SELECTION_REPORT_MAX_BYTES, 64 * 1024)
    if os.path.lexists(path):
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise SelectionReportError(f"{label}无法读取。") from exc
        existing = _read_regular_file(
            path,
            max_bytes=byte_limit,
            expected_size=int(metadata.st_size),
            label=label,
            require_private=True,
        )
        if existing != payload:
            raise SelectionReportError(f"{label}内容冲突。")
        return False
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    installed = False
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = -1
        try:
            os.link(temporary, path, follow_symlinks=False)
            installed = True
        except FileExistsError:
            metadata = path.lstat()
            existing = _read_regular_file(
                path,
                max_bytes=byte_limit,
                expected_size=int(metadata.st_size),
                label=label,
                require_private=True,
            )
            if existing != payload:
                raise SelectionReportError(f"{label}内容冲突。")
        finally:
            temporary.unlink(missing_ok=True)
        _fsync_directory(path.parent)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
    return installed


def _metadata_payload(value: Mapping[str, object]) -> bytes:
    return json.dumps(
        dict(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _preserve_previous_report(
    report_root: Path,
    *,
    report_id: str,
    previous_sha256: str,
    previous_payload: bytes,
) -> Path:
    if hashlib.sha256(previous_payload).hexdigest() != previous_sha256:
        raise SelectionReportError("待保留的上一版本 SHA-256 不一致。")
    history_directory = _private_report_directory(
        report_root, collection="_history", report_id=report_id
    )
    history_path = history_directory / f"{previous_sha256}.json"
    _install_private_once(history_path, previous_payload, label="选品报告历史版本")
    return history_path


def _write_rollback_pointer(
    revision_directory: Path,
    *,
    report_id: str,
    previous_sha256: str,
    replacement_sha256: str,
    replaced_at: str,
) -> tuple[Path, bool]:
    pointer = revision_directory / "rollback.json"
    installed = _install_private_once(
        pointer,
        _metadata_payload(
            {
                "schema_version": 1,
                "report_id": report_id,
                "previous_sha256": previous_sha256,
                "replacement_sha256": replacement_sha256,
                "previous_report": f"_history/{report_id}/{previous_sha256}.json",
                "replaced_at": replaced_at,
            }
        ),
        label="选品报告不可变回滚指针",
    )
    return pointer, installed


def _write_audit_event(
    report_root: Path,
    revision_directory: Path,
    *,
    report_id: str,
    action: str,
    report_sha256: str,
    previous_sha256: str | None,
    expected_current_sha256: str | None,
    occurred_at: str,
    rollback_pointer: Path | None,
    event_id: str,
) -> tuple[Path, bool]:
    event_path = revision_directory / "audit.json"
    relative_pointer = None
    if rollback_pointer is not None:
        relative_pointer = rollback_pointer.relative_to(report_root).as_posix()
    installed = _install_private_once(
        event_path,
        _metadata_payload(
            {
                "schema_version": 1,
                "event_id": event_id,
                "action": action,
                "report_id": report_id,
                "report_sha256": report_sha256,
                "previous_sha256": previous_sha256,
                "expected_current_sha256": expected_current_sha256,
                "occurred_at": occurred_at,
                "rollback_pointer": relative_pointer,
                "commit_condition": {
                    "current_pointer": f"{report_id}.json",
                    "report_sha256": report_sha256,
                },
            }
        ),
        label="选品报告审计事件",
    )
    return event_path, installed


def _cleanup_precommit_artifacts(paths: Sequence[Path]) -> None:
    failures: list[str] = []
    for path in reversed(list(paths)):
        try:
            path.unlink(missing_ok=True)
            _fsync_directory(path.parent)
        except OSError as exc:
            failures.append(f"{path.name}: {exc}")
    if failures:
        raise SelectionReportError(
            "当前报告未提交，但预提交元数据清理失败：" + "; ".join(failures)
        )


def _validated_manual_evidence_payload(
    report: Mapping[str, object], payload: object
) -> bytes:
    if not isinstance(payload, (bytes, bytearray)):
        raise SelectionReportError("schema v4 必须提供手工审阅证据包 bytes。")
    normalized_payload = bytes(payload)
    if not normalized_payload or len(normalized_payload) > SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES:
        raise SelectionReportError("手工审阅证据包大小无效。")
    provenance = dict(report.get("manual_review_provenance") or {})
    expected_digest = str(provenance.get("evidence_package_sha256") or "")
    if hashlib.sha256(normalized_payload).hexdigest() != expected_digest:
        raise SelectionReportError("手工审阅证据包 SHA-256 与报告声明不一致。")
    try:
        decoded = json.loads(normalized_payload.decode("utf-8"))
        canonical = json.dumps(
            decoded,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise SelectionReportError("手工审阅证据包不是有效 canonical JSON。") from exc
    if not isinstance(decoded, Mapping) or canonical != normalized_payload:
        raise SelectionReportError("手工审阅证据包必须是 canonical JSON 对象。")
    return normalized_payload


def _manual_evidence_path(
    report_root: Path,
    report: Mapping[str, object],
    *,
    create: bool,
) -> Path:
    report_sha256 = str(report.get("sha256") or selection_report_digest(report))
    return _revision_directory(
        report_root,
        report_id=str(report["report_id"]),
        report_sha256=report_sha256,
        create=create,
    ) / "manual-review-evidence.json"


def _verify_installed_manual_evidence(
    report_root: Path, report: Mapping[str, object]
) -> bytes:
    path = _manual_evidence_path(report_root, report, create=False)
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise SelectionReportError("schema v4 已安装证据包缺失。") from exc
    payload = _read_regular_file(
        path,
        max_bytes=SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES,
        expected_size=int(metadata.st_size),
        label="schema v4 已安装证据包",
        require_private=True,
    )
    return _validated_manual_evidence_payload(report, payload)


def load_selection_report_manual_evidence(
    report_root: Path, report_id: object
) -> bytes | None:
    report = load_selection_report(report_root, report_id)
    if report is None:
        return None
    if int(report["schema_version"]) != SELECTION_REPORT_MANUAL_SCHEMA_VERSION:
        return None
    return _verify_installed_manual_evidence(Path(report_root), report)


def write_selection_report(
    report_root: Path,
    report: Mapping[str, object],
    *,
    replace: bool = False,
    expected_current_sha256: str | None = None,
    reference_source_root: Path | None = None,
    manual_evidence_payload: bytes | None = None,
    pre_write_guard: (
        Callable[[Mapping[str, object]], ContextManager[object]] | None
    ) = None,
) -> dict[str, object]:
    payload = canonical_selection_report_bytes(report)
    normalized = normalize_selection_report(report)
    report_sha256 = hashlib.sha256(payload).hexdigest()
    schema_version = int(normalized["schema_version"])
    prepared_manual_evidence: bytes | None = None
    if schema_version == SELECTION_REPORT_MANUAL_SCHEMA_VERSION:
        prepared_manual_evidence = _validated_manual_evidence_payload(
            normalized, manual_evidence_payload
        )
    elif manual_evidence_payload is not None:
        raise SelectionReportError("仅 schema v4 可安装手工审阅证据包。")
    if (
        schema_version
        in {
            SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
            SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
        }
        and pre_write_guard is None
    ):
        raise SelectionReportError(
            f"schema v{schema_version} 报告必须通过受信 provenance pre_write_guard 导入。"
        )
    if replace:
        if not isinstance(expected_current_sha256, str) or not _SHA256_RE.fullmatch(
            expected_current_sha256
        ):
            raise SelectionReportError(
                "replace 必须提供有效的 expected_current_sha256 CAS。"
            )
    elif expected_current_sha256 is not None:
        raise SelectionReportError(
            "expected_current_sha256 只能与 replace 一起使用。"
        )
    root = Path(report_root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or not root.is_dir():
        raise SelectionReportError("选品报告目录无效。")
    os.chmod(root, 0o700)
    _validated_directory(root, label="报告目录", private=True)
    target = _safe_report_path(root, normalized["report_id"])
    with _selection_report_write_lock(root):
        target_exists = os.path.lexists(target)
        previous_payload: bytes | None = None
        previous: dict[str, object] | None = None
        previous_sha256: str | None = None
        if target_exists:
            current_payload = _read_report_file(target)
            previous, previous_payload = _resolve_current_report_payload(
                root,
                current_payload,
                expected_report_id=normalized["report_id"],
            )
            previous_sha256 = str(previous["sha256"])

        idempotent = False
        if not replace:
            if previous is not None:
                if selection_report_digest(previous) == report_sha256:
                    idempotent = True
                else:
                    raise SelectionReportError(
                        "同名选品报告已存在；如需替换必须显式指定 replace。"
                    )
        else:
            if previous is None:
                raise SelectionReportError("CAS 替换要求同名选品报告已存在。")
            if previous_sha256 != expected_current_sha256:
                raise SelectionReportError(
                    "CAS 校验失败：当前选品报告 SHA-256 与 expected_current_sha256 不一致。"
                )
            if previous_sha256 == report_sha256:
                idempotent = True

        guard_context = (
            pre_write_guard(normalized)
            if pre_write_guard is not None
            else nullcontext(None)
        )
        validation_result: object | None = None
        if idempotent:
            with guard_context as validation_result:
                assert previous is not None
                _verify_installed_references(root, previous)
                if int(previous["schema_version"]) == SELECTION_REPORT_MANUAL_SCHEMA_VERSION:
                    installed_evidence = _verify_installed_manual_evidence(root, previous)
                    if installed_evidence != prepared_manual_evidence:
                        raise SelectionReportError("schema v4 幂等重放证据包内容不一致。")
            result: dict[str, object] = {
                "status": "idempotent_replay",
                "report": previous,
            }
            if validation_result is not None:
                result["pre_write_validation"] = validation_result
            return result

        occurred_at = str(normalized["created_at"])
        rollback_pointer: Path | None = None
        audit_event: Path | None = None
        precommit_artifacts: list[Path] = []
        report_id = str(normalized["report_id"])
        event_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"selection-report:{report_id}:{report_sha256}",
            )
        )
        revision_candidate = (
            root / "_revisions" / report_id / report_sha256
        )
        rollback_candidate = revision_candidate / "rollback.json"
        rollback_preexisting = os.path.lexists(rollback_candidate)
        audit_candidate = revision_candidate / "audit.json"
        try:
            with guard_context as validation_result:
                revision_directory = _revision_directory(
                    root,
                    report_id=report_id,
                    report_sha256=report_sha256,
                    create=True,
                )
                _install_private_once(
                    revision_directory / "report.json",
                    payload,
                    label="选品报告不可变修订",
                )
                if schema_version == SELECTION_REPORT_MANUAL_SCHEMA_VERSION:
                    assert prepared_manual_evidence is not None
                    _install_private_once(
                        revision_directory / "manual-review-evidence.json",
                        prepared_manual_evidence,
                        label="schema v4 手工审阅不可变证据包",
                        max_bytes=SELECTION_REPORT_MAX_MANUAL_EVIDENCE_BYTES,
                    )
                if normalized.get("comparison_groups"):
                    if reference_source_root is None:
                        raise SelectionReportError(
                            "包含 comparison_groups 的新报告必须提供 reference_source_root。"
                        )
                    _install_reference_assets(
                        root,
                        normalized,
                        report_sha256=report_sha256,
                        reference_source_root=Path(reference_source_root),
                    )

                if replace:
                    assert previous_payload is not None
                    assert previous_sha256 is not None
                    _preserve_previous_report(
                        root,
                        report_id=str(normalized["report_id"]),
                        previous_sha256=previous_sha256,
                        previous_payload=previous_payload,
                    )
                    rollback_pointer, pointer_created = _write_rollback_pointer(
                        revision_directory,
                        report_id=str(normalized["report_id"]),
                        previous_sha256=previous_sha256,
                        replacement_sha256=report_sha256,
                        replaced_at=occurred_at,
                    )
                    if pointer_created:
                        precommit_artifacts.append(rollback_pointer)

                audit_event, audit_created = _write_audit_event(
                    root,
                    revision_directory,
                    report_id=str(normalized["report_id"]),
                    action="replace" if replace else "create",
                    report_sha256=report_sha256,
                    previous_sha256=previous_sha256,
                    expected_current_sha256=expected_current_sha256,
                    occurred_at=occurred_at,
                    rollback_pointer=rollback_pointer,
                    event_id=event_id,
                )
                if audit_created:
                    precommit_artifacts.append(audit_event)
            # The provenance guard and both SQLite read snapshots are fully closed
            # before the current report's single final commit point below.
        except Exception:
            if (
                not rollback_preexisting
                and os.path.lexists(rollback_candidate)
                and rollback_candidate not in precommit_artifacts
            ):
                precommit_artifacts.append(rollback_candidate)
            if (
                os.path.lexists(audit_candidate)
                and audit_candidate not in precommit_artifacts
            ):
                precommit_artifacts.append(audit_candidate)
            _cleanup_precommit_artifacts(precommit_artifacts)
            raise

        try:
            durability_warning = _atomic_private_replace(
                target,
                _current_pointer_bytes(
                    report_id=report_id,
                    report_sha256=report_sha256,
                ),
                allow_durability_warning=True,
            )
        except Exception:
            if (
                not rollback_preexisting
                and os.path.lexists(rollback_candidate)
                and rollback_candidate not in precommit_artifacts
            ):
                precommit_artifacts.append(rollback_candidate)
            if (
                os.path.lexists(audit_candidate)
                and audit_candidate not in precommit_artifacts
            ):
                precommit_artifacts.append(audit_candidate)
            _cleanup_precommit_artifacts(precommit_artifacts)
            raise

        saved = dict(normalized)
        saved["sha256"] = report_sha256
        assert audit_event is not None
        result = {
            "status": (
                "committed_with_durability_warning"
                if durability_warning
                else "written"
            ),
            "report": saved,
            "audit_event": audit_event.relative_to(root).as_posix(),
            "rollback_pointer": (
                rollback_pointer.relative_to(root).as_posix()
                if rollback_pointer is not None
                else None
            ),
            "durability_warning": durability_warning,
        }
        if validation_result is not None:
            result["pre_write_validation"] = validation_result
        return result
