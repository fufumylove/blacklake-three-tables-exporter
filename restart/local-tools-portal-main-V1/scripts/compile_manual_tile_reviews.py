#!/usr/bin/env python3
"""Compile explicit contact-sheet tile records into ledger annotations.

This command is deliberately non-semantic.  It never opens an image, chooses a
trend, copies legacy product fields, or creates a selection decision.  It only
binds reviewer-authored tile records to frozen contact-sheet coordinates and
mechanically merges those records into the strict annotation schema accepted by
``manual_visual_review_ledger.py import-annotations``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import secrets
import stat
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Mapping, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


from scripts.build_manual_review_batch_templates import (
    OUTPUT_SCHEMA as BATCH_TEMPLATE_SCHEMA,
    BatchTemplateBuildError,
    _normalize_contact,
    _normalize_images,
    _normalize_library,
    _sheet_manifest_id,
)
from scripts.manual_visual_review_ledger import (
    ANNOTATION_SCHEMA_VERSION,
    ManualReviewLedgerError,
    _normalize_freeze_image_rows,
    _normalize_freeze_library_rows,
    canonical_bytes,
    import_annotations,
    normalize_ledger,
)


COMPILER_SCHEMA_VERSION = "summer28-tile-review-compiler-v1"
JSONL_REVIEW_SCHEMA_VERSION = "summer28-codex-tile-review-v1"
REVIEW_BINDING_SCHEMA_VERSION = "summer28-tile-review-bindings-v1"

MAX_INPUT_BYTES = 128 * 1024 * 1024
MAX_ROWS = 100_000
MAX_REVIEW_FILE_ROWS = 30
MAX_TEXT_LENGTH = 2_000
MAX_LIST_ITEMS = 100
READ_CHUNK_BYTES = 1024 * 1024

TSV_COLUMNS = (
    "cell_index",
    "category_observation",
    "colors",
    "material_classification",
    "material_observation",
    "forms",
    "surfaces",
    "patterns",
    "crafts",
    "scenes",
    "trend_cues",
    "summer28_relevance",
    "uncertainties",
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SHEET_FILE_RE = re.compile(r"^sheet-([0-9]{4})\.png$")
_TSV_FILE_RE = re.compile(r"^(sheet-[0-9]{4})\.tsv$")
_JSONL_FILE_RE = re.compile(r"^(sheet-[0-9]{4})\.jsonl$")

_REVIEW_BINDING_KEYS = {
    "schema_version",
    "namespace",
    "sheet_manifest_id",
    "sheet_manifest_sha256",
    "reviews",
}
_REVIEW_FILE_BINDING_KEYS = {
    "review_file",
    "review_sha256",
    "sheet_file",
    "sheet_sha256",
}

_ENTITY_KINDS = {"product", "candidate_item"}
_RELEVANCE_VALUES = {
    "unassessed",
    "direct",
    "supporting",
    "conflict",
    "none",
    "uncertain",
}
_MATERIAL_CLASSIFICATION_MAP = {
    "明确": "明确",
    "结构可见成分未知": "结构可见成分未知",
    "未知": "未知",
    "visible_structure_composition_unknown": "结构可见成分未知",
    "unknown": "未知",
}
_VISUAL_KEYS = {
    "colors",
    "material_evidence",
    "forms",
    "surfaces",
    "patterns",
    "crafts",
    "scenes",
}

_JSONL_REVIEW_KEYS = {
    "schema_version",
    "sheet_file",
    "sheet_sha256",
    "cell_index",
    "category_observation",
    "colors",
    "material_evidence",
    "forms",
    "surfaces",
    "patterns",
    "crafts",
    "scenes",
    "trend_cues",
    "summer28_relevance",
    "uncertainties",
}
_MATERIAL_KEYS = {"classification", "observation"}
_CONTACT_KEYS = {
    "actual_sha256",
    "asset_id",
    "asset_key",
    "asset_keys",
    "cell_index",
    "column",
    "content_sha256",
    "entity_id",
    "entity_kind",
    "expected_size_bytes",
    "header_parse_status",
    "linked_assets",
    "linked_count",
    "manifest_path",
    "primary_asset_key",
    "render_status",
    "review_path",
    "reviewable",
    "row",
    "safe_thumbnail_relpath",
    "safe_thumbnail_sha256",
    "safety_flag",
    "schema_version",
    "sheet_file",
    "sheet_index",
    "sheet_sha256",
    "source_height",
    "source_width",
    "stored_relpath",
}
_LINKED_ASSET_KEYS = {
    "actual_sha256",
    "asset_id",
    "asset_key",
    "content_sha256",
    "entity_id",
    "entity_kind",
    "expected_size_bytes",
    "header_parse_status",
    "manifest_path",
    "review_path",
    "reviewable",
    "safe_thumbnail_relpath",
    "safe_thumbnail_sha256",
    "safety_flag",
    "stored_relpath",
}
_BATCH_MANIFEST_BASE_KEYS = {
    "schema_version",
    "source_manifests",
    "batch_total",
    "entity_total",
    "asset_total",
    "sheet_total",
    "batches",
}
_BATCH_MANIFEST_EXTENDED_KEYS = _BATCH_MANIFEST_BASE_KEYS | {
    "sheet_manifest_total"
}
_BATCH_REF_KEYS = {
    "batch_id",
    "batch_kind",
    "file",
    "sha256",
    "entity_annotation_count",
    "sheet_entity_ref_count",
}
_SOURCE_KEYS = {"name", "sha256", "row_count"}
_CONTACT_SOURCE_KEYS = _SOURCE_KEYS | {"sheet_manifest_id"}
_TEMPLATE_KEYS = {
    "schema_version",
    "batch_id",
    "batch_kind",
    "source_manifests",
    "annotation_policy",
    "sheet",
    "sheet_entity_refs",
    "entity_annotations",
}
_ENTITY_TEMPLATE_BASE_KEYS = {
    "identity",
    "home_batch_id",
    "cross_sheet",
    "referenced_sheet_files",
    "asset_refs",
    "annotation",
    "legacy_context",
}
_ENTITY_TEMPLATE_EXTENDED_KEYS = _ENTITY_TEMPLATE_BASE_KEYS | {
    "referenced_sheet_ids"
}
_IDENTITY_KEYS = {"entity_kind", "entity_id", "lifecycle", "visual_status"}
_ASSET_REF_KEYS = {
    "asset_key",
    "asset_id",
    "content_sha256",
    "header_parse_status",
    "safety_flag",
    "sheet_refs",
}
_SHEET_REF_BASE_KEYS = {
    "sheet_file",
    "sheet_index",
    "cell_index",
    "row",
    "column",
    "sheet_sha256",
    "primary_asset_key",
    "render_status",
}
_SHEET_REF_EXTENDED_KEYS = _SHEET_REF_BASE_KEYS | {
    "sheet_manifest_id",
    "sheet_ref_id",
    "batch_id",
}
_DRAFT_ANNOTATION_KEYS = {
    "entity_kind",
    "entity_id",
    "review_state",
    "asset_reviews",
    "visual_observations",
    "trend_cues",
    "evidence",
    "uncertainties",
    "legacy_context_used",
    "summer28_relevance",
}
_DRAFT_ASSET_REVIEW_KEYS = {"asset_key", "status"}
_SHEET_ENTITY_REF_KEYS = {
    "entity_kind",
    "entity_id",
    "home_batch_id",
    "local_asset_keys",
}
_SHEET_TEMPLATE_BASE_KEYS = {
    "sheet_file",
    "sheet_index",
    "sheet_sha256",
}
_SHEET_TEMPLATE_EXTENDED_KEYS = _SHEET_TEMPLATE_BASE_KEYS | {
    "sheet_manifest_id",
    "sheet_ref_id",
}

_EXPECTED_ANNOTATION_POLICY = {
    "annotation_import_path": "entity_annotations[].annotation",
    "draft_review_state": "empty until reviewer sets reviewed or unreviewable",
    "draft_asset_status": (
        "empty until reviewer sets reviewed; frozen unreadable stays unreadable"
    ),
    "allowed_final_review_state": ["reviewed", "unreviewable"],
    "allowed_final_asset_status": ["reviewed", "unreadable", "missing"],
    "legacy_context_is_reference_only": True,
    "legacy_labels_must_not_be_copied_to_annotation": True,
    "selection_decisions_are_out_of_scope": True,
}


class TileReviewCompileError(ValueError):
    """Fail-closed error for tile-to-annotation compilation."""


@dataclass(frozen=True)
class ManifestBinding:
    namespace: str
    path: Path
    source_id: str
    source_order: int
    rows: tuple[Mapping[str, object], ...]
    payload_sha256: str


@dataclass(frozen=True)
class ReviewFileBinding:
    namespace: str
    review_file: str
    review_sha256: str
    sheet_file: str
    sheet_sha256: str


@dataclass(frozen=True)
class TileRecord:
    namespace: str
    sheet_file: str
    sheet_sha256: str
    cell_index: int
    render_status: str
    reviewable: bool
    safe_thumbnail_sha256: str
    linked_assets: tuple[Mapping[str, object], ...]

    @property
    def coordinate(self) -> tuple[str, str, int]:
        return self.namespace, self.sheet_file, self.cell_index


@dataclass(frozen=True)
class ReviewRecord:
    sheet_file: str
    sheet_sha256: str | None
    cell_index: int
    category_observation: str
    colors: tuple[str, ...]
    material_evidence: tuple[tuple[str, str, str], ...]
    forms: tuple[str, ...]
    surfaces: tuple[str, ...]
    patterns: tuple[str, ...]
    crafts: tuple[str, ...]
    scenes: tuple[str, ...]
    trend_cues: tuple[str, ...]
    summer28_relevance: str
    uncertainties: tuple[str, ...]


def _reject_duplicate_keys(
    pairs: list[tuple[str, object]], *, label: str,
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise TileReviewCompileError(f"{label} JSON 字段重复：{key}")
        result[key] = value
    return result


def _stat_identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        int(metadata.st_dev),
        int(metadata.st_ino),
        int(metadata.st_mode),
        int(metadata.st_nlink),
        int(metadata.st_size),
        int(metadata.st_mtime_ns),
        int(metadata.st_ctime_ns),
    )


def _inode_identity(metadata: os.stat_result) -> tuple[int, int]:
    return int(metadata.st_dev), int(metadata.st_ino)


def _path_components(path: Path, *, label: str) -> tuple[str, tuple[str, ...]]:
    expanded = Path(path).expanduser()
    raw = os.fspath(expanded)
    if not raw or "\x00" in raw:
        raise TileReviewCompileError(f"{label}路径无效。")
    parts = expanded.parts
    if expanded.is_absolute():
        anchor = expanded.anchor
        components = tuple(parts[1:])
    else:
        anchor = "."
        components = tuple(parts)
    if not components or any(part in {"", ".", ".."} for part in components):
        raise TileReviewCompileError(f"{label}路径含不允许的组件。")
    return anchor, components


def _open_directory_components(
    anchor: str,
    components: Sequence[str],
    *,
    label: str,
) -> int:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = -1
    try:
        descriptor = os.open(anchor, flags)
        for component in components:
            next_descriptor = os.open(component, flags, dir_fd=descriptor)
            opened = os.fstat(next_descriptor)
            if not stat.S_ISDIR(opened.st_mode):
                os.close(next_descriptor)
                raise TileReviewCompileError(f"{label}路径组件不是目录。")
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except TileReviewCompileError:
        if descriptor >= 0:
            os.close(descriptor)
        raise
    except FileNotFoundError as exc:
        if descriptor >= 0:
            os.close(descriptor)
        raise TileReviewCompileError(f"{label}不存在或路径组件缺失。") from exc
    except OSError as exc:
        if descriptor >= 0:
            os.close(descriptor)
        raise TileReviewCompileError(
            f"{label}无法按非符号链接路径安全打开。"
        ) from exc


def _open_parent_directory(path: Path, *, label: str) -> tuple[int, str, Path]:
    anchor, components = _path_components(path, label=label)
    parent_components = components[:-1]
    parent_descriptor = _open_directory_components(
        anchor, parent_components, label=f"{label}父目录"
    )
    return parent_descriptor, components[-1], Path(path).expanduser()


def _open_directory_path(path: Path, *, label: str) -> tuple[int, Path]:
    anchor, components = _path_components(path, label=label)
    descriptor = _open_directory_components(anchor, components, label=label)
    return descriptor, Path(path).expanduser()


def _read_bound_file(path: Path, *, label: str) -> bytes:
    parent_descriptor = -1
    descriptor = -1
    try:
        parent_descriptor, filename, _display_path = _open_parent_directory(
            Path(path), label=label
        )
        try:
            before = os.stat(filename, dir_fd=parent_descriptor, follow_symlinks=False)
        except OSError as exc:
            raise TileReviewCompileError(f"{label}不存在或无法安全读取：{path}") from exc
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
            raise TileReviewCompileError(f"{label}必须是非符号链接普通文件。")
        if before.st_size > MAX_INPUT_BYTES:
            raise TileReviewCompileError(f"{label}超过大小限制。")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os.open(filename, flags, dir_fd=parent_descriptor)
        except OSError as exc:
            raise TileReviewCompileError(f"{label}无法安全打开。") from exc
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or _stat_identity(before) != _stat_identity(
            opened
        ):
            raise TileReviewCompileError(f"{label}读取前发生变化。")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(
                descriptor, min(READ_CHUNK_BYTES, MAX_INPUT_BYTES + 1 - total)
            )
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_INPUT_BYTES:
                raise TileReviewCompileError(f"{label}超过大小限制。")
        after = os.fstat(descriptor)
        try:
            current = os.stat(
                filename, dir_fd=parent_descriptor, follow_symlinks=False
            )
        except OSError as exc:
            raise TileReviewCompileError(f"{label}读取时 pathname 发生变化。") from exc
        if (
            _stat_identity(opened) != _stat_identity(after)
            or _stat_identity(opened) != _stat_identity(current)
            or total != opened.st_size
        ):
            raise TileReviewCompileError(f"{label}读取时发生变化。")
        return b"".join(chunks)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if parent_descriptor >= 0:
            os.close(parent_descriptor)


def _load_json(path: Path, *, label: str) -> tuple[Mapping[str, object], bytes]:
    payload = _read_bound_file(Path(path), label=label)
    try:
        value = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=lambda pairs: _reject_duplicate_keys(pairs, label=label),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TileReviewCompileError(f"{label}不是有效 UTF-8 JSON。") from exc
    if not isinstance(value, Mapping):
        raise TileReviewCompileError(f"{label}必须是 JSON 对象。")
    return value, payload


def _load_jsonl(
    path: Path, *, label: str, allow_empty: bool = False,
) -> tuple[list[Mapping[str, object]], bytes]:
    payload = _read_bound_file(Path(path), label=label)
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TileReviewCompileError(f"{label}必须是 UTF-8 JSONL。") from exc
    rows: list[Mapping[str, object]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            raise TileReviewCompileError(f"{label}第 {line_number} 行为空。")
        try:
            value = json.loads(
                line,
                object_pairs_hook=lambda pairs: _reject_duplicate_keys(
                    pairs, label=f"{label}第 {line_number} 行"
                ),
            )
        except json.JSONDecodeError as exc:
            raise TileReviewCompileError(
                f"{label}第 {line_number} 行不是有效 JSON。"
            ) from exc
        if not isinstance(value, Mapping):
            raise TileReviewCompileError(f"{label}第 {line_number} 行必须是对象。")
        rows.append(value)
        if len(rows) > MAX_ROWS:
            raise TileReviewCompileError(f"{label}记录数超过限制。")
    if not rows and not allow_empty:
        raise TileReviewCompileError(f"{label}不能为空。")
    return rows, payload


def _sha256(value: object, *, field: str, allow_empty: bool = False) -> str:
    normalized = str(value or "").strip().lower()
    if allow_empty and not normalized:
        return ""
    if not _SHA256_RE.fullmatch(normalized):
        raise TileReviewCompileError(f"{field} 必须是小写 SHA-256。")
    return normalized


def _strict_sha256(value: object, *, field: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise TileReviewCompileError(f"{field} 必须是原样小写 SHA-256。")
    return value


def _positive_int(value: object, *, field: str, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise TileReviewCompileError(f"{field} 必须是正整数。")
    if maximum is not None and value > maximum:
        raise TileReviewCompileError(f"{field} 超过上限。")
    return value


def _nonnegative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TileReviewCompileError(f"{field} 必须是非负整数。")
    return value


def _text(
    value: object, *, field: str, required: bool = False,
    maximum: int = MAX_TEXT_LENGTH,
) -> str:
    if not isinstance(value, str):
        raise TileReviewCompileError(f"{field} 必须是字符串。")
    normalized = " ".join(value.strip().split())
    if required and not normalized:
        raise TileReviewCompileError(f"{field} 不能为空。")
    if len(normalized) > maximum:
        raise TileReviewCompileError(f"{field} 超过长度限制。")
    return normalized


def _string_values(
    value: object, *, field: str, maximum: int = MAX_LIST_ITEMS,
) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise TileReviewCompileError(f"{field} 必须是数组。")
    if len(value) > maximum:
        raise TileReviewCompileError(f"{field} 数量超过限制。")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        normalized = _text(item, field=field, required=True)
        marker = normalized.casefold()
        if marker in seen:
            raise TileReviewCompileError(f"{field} 包含重复值。")
        seen.add(marker)
        result.append(normalized)
    return tuple(result)


def _canonical_trend_values(
    value: object, *, field: str, maximum: int = 200,
) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise TileReviewCompileError(f"{field} 必须是数组。")
    if len(value) > maximum:
        raise TileReviewCompileError(f"{field} 数量超过限制。")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise TileReviewCompileError(f"{field} 必须只含字符串。")
        canonical = " ".join(item.strip().split())
        if not canonical or item != canonical or len(item) > MAX_TEXT_LENGTH:
            raise TileReviewCompileError(f"{field} 必须使用原样 canonical trend key。")
        marker = item.casefold()
        if marker in seen:
            raise TileReviewCompileError(f"{field} 包含重复值。")
        seen.add(marker)
        result.append(item)
    return tuple(result)


def _canonical_entity_kind(value: object, *, field: str) -> str:
    normalized = str(value or "")
    if normalized == "candidate":
        return "candidate_item"
    if normalized not in _ENTITY_KINDS:
        raise TileReviewCompileError(f"{field} 无效。")
    return normalized


def _canonical_entity_id(value: object, *, kind: str, field: str) -> str:
    normalized = str(value or "").strip()
    if kind == "product":
        if not normalized.isdigit() or int(normalized) < 1:
            raise TileReviewCompileError(f"{field} 产品 ID 无效。")
        return str(int(normalized))
    try:
        import uuid

        return str(uuid.UUID(normalized))
    except (ValueError, AttributeError) as exc:
        raise TileReviewCompileError(f"{field} 候选 UUID 无效。") from exc


def _stable_union(values: Sequence[Sequence[str]]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for group in values:
        for value in group:
            marker = value.casefold()
            if marker not in seen:
                seen.add(marker)
                result.append(value)
    return result


def _stable_material_union(
    values: Sequence[Sequence[tuple[str, str, str]]],
) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for group in values:
        for classification, observation, _source_classification in group:
            marker = (classification, observation.casefold())
            if marker not in seen:
                seen.add(marker)
                result.append(
                    {"classification": classification, "observation": observation}
                )
    return result


def _validate_freeze_and_ledger(
    *,
    ledger_value: object,
    library_rows: Sequence[Mapping[str, object]],
    library_payload: bytes,
    image_rows: Sequence[Mapping[str, object]],
    image_payload: bytes,
) -> tuple[
    dict[str, object],
    list[object],
    list[object],
    dict[tuple[str, str], Mapping[str, object]],
    dict[str, Mapping[str, object]],
]:
    try:
        ledger = normalize_ledger(ledger_value)
        freeze_library = _normalize_freeze_library_rows(library_rows)
        freeze_images = _normalize_freeze_image_rows(image_rows)
        batch_entities = _normalize_library(library_rows)
        batch_assets = _normalize_images(image_rows, batch_entities)
    except (ManualReviewLedgerError, BatchTemplateBuildError) as exc:
        raise TileReviewCompileError(f"ledger/freeze 合同无效：{exc}") from exc
    bindings = ledger["source_bindings"]
    if hashlib.sha256(library_payload).hexdigest() != bindings[
        "freeze_library_file_sha256"
    ]:
        raise TileReviewCompileError("freeze library 文件 SHA-256 与 ledger 不一致。")
    if hashlib.sha256(image_payload).hexdigest() != bindings[
        "freeze_image_file_sha256"
    ]:
        raise TileReviewCompileError("freeze image 文件 SHA-256 与 ledger 不一致。")
    if any(entity["state"] != "pending" for entity in ledger["entities"]):
        raise TileReviewCompileError("compiler 只接受全部实体仍为 pending 的新账本。")

    ledger_entities = {
        (str(row["entity_kind"]), str(row["entity_id"])): row
        for row in ledger["entities"]
    }
    if set(ledger_entities) != set(freeze_library):
        raise TileReviewCompileError("freeze library 与 ledger 实体未精确覆盖。")
    ledger_assets = {
        str(asset["asset_key"]): asset
        for entity in ledger["entities"]
        for asset in entity["assets"]
    }
    if set(ledger_assets) != set(freeze_images):
        raise TileReviewCompileError("freeze image 与 ledger asset 未精确覆盖。")
    for identity, entity in ledger_entities.items():
        frozen = freeze_library[identity]
        if (
            entity["lifecycle_status"] != frozen["lifecycle_status"]
            or entity["freeze_visual_status"] != frozen["visual_status"]
        ):
            raise TileReviewCompileError(
                f"freeze library 与 ledger 实体状态不一致：{identity}"
            )
    for asset_key, asset in ledger_assets.items():
        frozen = freeze_images[asset_key]
        if (
            asset["content_sha256"] != frozen["content_sha256"]
            or asset["freeze_header_parse_status"] != frozen["header_parse_status"]
            or asset["freeze_safety_flag"] != frozen["safety_flag"]
        ):
            raise TileReviewCompileError(
                f"freeze image 与 ledger asset 状态不一致：{asset_key}"
            )
    return ledger, batch_entities, batch_assets, ledger_entities, freeze_images


def _manifest_binding(
    namespace: str, path: Path, *, source_order: int,
) -> ManifestBinding:
    if not _NAMESPACE_RE.fullmatch(namespace):
        raise TileReviewCompileError(f"sheet manifest namespace 无效：{namespace}")
    expanded = Path(path).expanduser()
    rows, payload = _load_jsonl(expanded, label=f"sheet manifest {namespace}")
    return ManifestBinding(
        namespace=namespace,
        path=expanded,
        source_id=_sheet_manifest_id(expanded.absolute()),
        source_order=source_order,
        rows=tuple(rows),
        payload_sha256=hashlib.sha256(payload).hexdigest(),
    )


def _validate_contact_shape(
    binding: ManifestBinding,
    *,
    freeze_images: Mapping[str, Mapping[str, object]],
) -> list[TileRecord]:
    tiles: list[TileRecord] = []
    coordinates: set[tuple[str, str, int]] = set()
    for index, row in enumerate(binding.rows, start=1):
        field = f"{binding.namespace}.sheet_manifest[{index}]"
        if set(row) != _CONTACT_KEYS:
            raise TileReviewCompileError(f"{field} 字段集合无效。")
        if row.get("schema_version") != 1:
            raise TileReviewCompileError(f"{field}.schema_version 无效。")
        sheet_file = str(row.get("sheet_file") or "")
        match = _SHEET_FILE_RE.fullmatch(sheet_file)
        if match is None:
            raise TileReviewCompileError(f"{field}.sheet_file 无效。")
        sheet_index = _positive_int(row.get("sheet_index"), field=f"{field}.sheet_index")
        if sheet_index != int(match.group(1)):
            raise TileReviewCompileError(f"{field}.sheet_index 与文件名不一致。")
        cell_index = _positive_int(
            row.get("cell_index"), field=f"{field}.cell_index", maximum=30
        )
        coordinate = (binding.namespace, sheet_file, cell_index)
        if coordinate in coordinates:
            raise TileReviewCompileError(f"contact tile 重复：{coordinate}")
        coordinates.add(coordinate)
        sheet_sha = _sha256(row.get("sheet_sha256"), field=f"{field}.sheet_sha256")
        linked_value = row.get("linked_assets")
        if not isinstance(linked_value, Sequence) or isinstance(
            linked_value, (str, bytes, bytearray)
        ) or not linked_value:
            raise TileReviewCompileError(f"{field}.linked_assets 无效。")
        linked_assets: list[Mapping[str, object]] = []
        for linked_index, raw_linked in enumerate(linked_value, start=1):
            if not isinstance(raw_linked, Mapping) or set(raw_linked) != _LINKED_ASSET_KEYS:
                raise TileReviewCompileError(
                    f"{field}.linked_assets[{linked_index}] 字段集合无效。"
                )
            asset_key = str(raw_linked.get("asset_key") or "")
            frozen = freeze_images.get(asset_key)
            if frozen is None:
                raise TileReviewCompileError(f"{field} 引用未知 freeze asset：{asset_key}")
            actual_sha = _sha256(
                raw_linked.get("actual_sha256"),
                field=f"{field}.linked_assets.actual_sha256",
            )
            content_sha = _sha256(
                raw_linked.get("content_sha256"),
                field=f"{field}.linked_assets.content_sha256",
            )
            if actual_sha != content_sha or content_sha != frozen["content_sha256"]:
                raise TileReviewCompileError(f"{field} linked asset SHA 与 freeze 不一致。")
            if (
                _nonnegative_int(
                    raw_linked.get("expected_size_bytes"),
                    field=f"{field}.linked_assets.expected_size_bytes",
                )
                != frozen["actual_size_bytes"]
                or raw_linked.get("header_parse_status")
                != frozen["header_parse_status"]
                or str(raw_linked.get("safety_flag") or "")
                != frozen["safety_flag"]
                or raw_linked.get("reviewable")
                is not (frozen["header_parse_status"] != "unreadable")
            ):
                raise TileReviewCompileError(f"{field} linked asset 状态与 freeze 不一致。")
            safe_sha = _sha256(
                raw_linked.get("safe_thumbnail_sha256"),
                field=f"{field}.linked_assets.safe_thumbnail_sha256",
                allow_empty=True,
            )
            safe_path = str(raw_linked.get("safe_thumbnail_relpath") or "")
            if bool(frozen["safety_flag"]) != bool(safe_sha and safe_path):
                raise TileReviewCompileError(f"{field} safety thumbnail provenance 不完整。")
            linked_assets.append(dict(raw_linked))
        top_actual = _sha256(row.get("actual_sha256"), field=f"{field}.actual_sha256")
        top_content = _sha256(
            row.get("content_sha256"), field=f"{field}.content_sha256"
        )
        primary_key = str(row.get("primary_asset_key") or "")
        primary = next(
            (
                linked
                for linked in linked_assets
                if str(linked["asset_key"]) == primary_key
            ),
            None,
        )
        if (
            primary is None
            or row.get("asset_key") != primary_key
            or top_actual != top_content
            or top_content != primary["content_sha256"]
            or row.get("asset_keys")
            != [str(linked["asset_key"]) for linked in linked_assets]
            or row.get("linked_count") != len(linked_assets)
        ):
            raise TileReviewCompileError(f"{field} primary/linked asset 映射无效。")
        render_status = str(row.get("render_status") or "")
        reviewable = row.get("reviewable")
        top_safe_sha = _sha256(
            row.get("safe_thumbnail_sha256"),
            field=f"{field}.safe_thumbnail_sha256",
            allow_empty=True,
        )
        top_safe_path = str(row.get("safe_thumbnail_relpath") or "")
        if primary["safety_flag"]:
            if (
                render_status != "safe_thumbnail"
                or reviewable is not True
                or not top_safe_sha
                or not top_safe_path
                or top_safe_sha != primary["safe_thumbnail_sha256"]
            ):
                raise TileReviewCompileError(f"{field} safety tile provenance 无效。")
            if any(
                linked["safe_thumbnail_sha256"] != top_safe_sha
                for linked in linked_assets
            ):
                raise TileReviewCompileError(f"{field} safety linked thumbnail SHA 不一致。")
        elif primary["header_parse_status"] == "unreadable":
            if (
                render_status != "unreadable"
                or reviewable is not False
                or top_safe_sha
                or top_safe_path
            ):
                raise TileReviewCompileError(f"{field} unreadable tile 状态无效。")
        elif (
            render_status != "rendered"
            or reviewable is not True
            or top_safe_sha
            or top_safe_path
        ):
            raise TileReviewCompileError(f"{field} regular tile 状态无效。")
        tiles.append(
            TileRecord(
                namespace=binding.namespace,
                sheet_file=sheet_file,
                sheet_sha256=sheet_sha,
                cell_index=cell_index,
                render_status=render_status,
                reviewable=bool(reviewable),
                safe_thumbnail_sha256=top_safe_sha,
                linked_assets=tuple(linked_assets),
            )
        )
    return tiles


def _load_contact_contract(
    sheet_manifests: Mapping[str, Path],
    *,
    batch_assets: Sequence[object],
    freeze_images: Mapping[str, Mapping[str, object]],
) -> tuple[
    list[ManifestBinding],
    dict[tuple[str, str, int], TileRecord],
    Mapping[str, object],
    Mapping[str, Mapping[str, object]],
]:
    if not sheet_manifests:
        raise TileReviewCompileError("至少需要一个 sheet manifest namespace。")
    bindings: list[ManifestBinding] = []
    seen_paths: set[Path] = set()
    seen_source_ids: set[str] = set()
    tiles: dict[tuple[str, str, int], TileRecord] = {}
    for source_order, (namespace, raw_path) in enumerate(sheet_manifests.items(), start=1):
        path_identity = Path(raw_path).expanduser().absolute()
        if path_identity in seen_paths:
            raise TileReviewCompileError("重复传入同一个 sheet manifest 路径。")
        seen_paths.add(path_identity)
        binding = _manifest_binding(namespace, raw_path, source_order=source_order)
        if binding.source_id in seen_source_ids:
            raise TileReviewCompileError("sheet manifest source_id 冲突。")
        seen_source_ids.add(binding.source_id)
        bindings.append(binding)
        for tile in _validate_contact_shape(binding, freeze_images=freeze_images):
            if tile.coordinate in tiles:
                raise TileReviewCompileError(f"contact tile 重复：{tile.coordinate}")
            tiles[tile.coordinate] = tile
    try:
        refs, sheets = _normalize_contact(
            [
                (binding.source_id, binding.source_order, binding.rows)
                for binding in bindings
            ],
            batch_assets,
        )
    except BatchTemplateBuildError as exc:
        raise TileReviewCompileError(f"contact/freeze 合同无效：{exc}") from exc
    if len(refs) != len(freeze_images):
        raise TileReviewCompileError("contact manifests 未逐asset精确覆盖 freeze。")
    return bindings, tiles, refs, sheets


def _load_review_binding_contract(
    review_binding_manifests: Mapping[str, Path],
    *,
    bindings: Sequence[ManifestBinding],
    tiles: Mapping[tuple[str, str, int], TileRecord],
) -> dict[tuple[str, str], ReviewFileBinding]:
    manifests_by_namespace = {binding.namespace: binding for binding in bindings}
    if set(review_binding_manifests) != set(manifests_by_namespace):
        missing = sorted(set(manifests_by_namespace) - set(review_binding_manifests))
        extra = sorted(set(review_binding_manifests) - set(manifests_by_namespace))
        raise TileReviewCompileError(
            "review binding manifests 必须逐namespace精确覆盖；"
            f"missing={missing}, extra={extra}。"
        )
    expected_sheet_sha: dict[tuple[str, str], str] = {}
    for (namespace, sheet_file, _cell_index), tile in tiles.items():
        logical_sheet = (namespace, sheet_file)
        previous = expected_sheet_sha.setdefault(logical_sheet, tile.sheet_sha256)
        if previous != tile.sheet_sha256:
            raise TileReviewCompileError(
                f"contact manifest 同一 sheet 的 SHA-256 不一致：{logical_sheet}"
            )

    result: dict[tuple[str, str], ReviewFileBinding] = {}
    seen_binding_paths: set[Path] = set()
    bound_sheets: set[tuple[str, str]] = set()
    for namespace, raw_path in review_binding_manifests.items():
        binding_path = Path(raw_path).expanduser()
        path_identity = binding_path.absolute()
        if path_identity in seen_binding_paths:
            raise TileReviewCompileError("重复传入同一个 review binding manifest。")
        seen_binding_paths.add(path_identity)
        value, _payload = _load_json(
            binding_path, label=f"review binding manifest {namespace}"
        )
        if set(value) != _REVIEW_BINDING_KEYS:
            raise TileReviewCompileError(
                f"review binding manifest {namespace} 顶层字段无效。"
            )
        manifest = manifests_by_namespace[namespace]
        if (
            value.get("schema_version") != REVIEW_BINDING_SCHEMA_VERSION
            or value.get("namespace") != namespace
            or value.get("sheet_manifest_id") != manifest.source_id
            or _strict_sha256(
                value.get("sheet_manifest_sha256"),
                field=f"review binding {namespace}.sheet_manifest_sha256",
            )
            != manifest.payload_sha256
        ):
            raise TileReviewCompileError(
                f"review binding manifest {namespace} 未绑定当前 contact manifest。"
            )
        raw_reviews = value.get("reviews")
        if not isinstance(raw_reviews, Sequence) or isinstance(
            raw_reviews, (str, bytes, bytearray)
        ) or not raw_reviews:
            raise TileReviewCompileError(
                f"review binding manifest {namespace}.reviews 无效。"
            )
        for index, raw_review in enumerate(raw_reviews, start=1):
            field = f"review binding {namespace}.reviews[{index}]"
            if not isinstance(raw_review, Mapping) or set(raw_review) != (
                _REVIEW_FILE_BINDING_KEYS
            ):
                raise TileReviewCompileError(f"{field} 字段集合无效。")
            review_file = raw_review.get("review_file")
            sheet_file = raw_review.get("sheet_file")
            if not isinstance(review_file, str) or PurePath(review_file).name != review_file:
                raise TileReviewCompileError(f"{field}.review_file 必须是 basename。")
            match = _JSONL_FILE_RE.fullmatch(review_file) or _TSV_FILE_RE.fullmatch(
                review_file
            )
            if match is None:
                raise TileReviewCompileError(f"{field}.review_file 文件名无效。")
            if not isinstance(sheet_file, str) or sheet_file != f"{match.group(1)}.png":
                raise TileReviewCompileError(
                    f"{field}.sheet_file 与 review_file 不一致。"
                )
            logical_sheet = (namespace, sheet_file)
            expected_sha = expected_sheet_sha.get(logical_sheet)
            sheet_sha = _strict_sha256(
                raw_review.get("sheet_sha256"), field=f"{field}.sheet_sha256"
            )
            if expected_sha is None or sheet_sha != expected_sha:
                raise TileReviewCompileError(
                    f"{field} 未绑定当前 contact sheet SHA-256。"
                )
            review_key = (namespace, review_file)
            if review_key in result or logical_sheet in bound_sheets:
                raise TileReviewCompileError(
                    f"review binding 重复文件或 logical sheet：{review_key}"
                )
            bound_sheets.add(logical_sheet)
            result[review_key] = ReviewFileBinding(
                namespace=namespace,
                review_file=review_file,
                review_sha256=_strict_sha256(
                    raw_review.get("review_sha256"),
                    field=f"{field}.review_sha256",
                ),
                sheet_file=sheet_file,
                sheet_sha256=sheet_sha,
            )
    if bound_sheets != set(expected_sheet_sha):
        missing = sorted(set(expected_sheet_sha) - bound_sheets)[:5]
        extra = sorted(bound_sheets - set(expected_sheet_sha))[:5]
        raise TileReviewCompileError(
            "review binding 必须逐namespace/sheet精确覆盖 contact manifests；"
            f"missing={missing}, extra={extra}。"
        )
    return result


def _source_record(path: Path, payload: bytes, rows: Sequence[object]) -> dict[str, object]:
    return {
        "name": Path(path).name,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "row_count": len(rows),
    }


def _expected_batch_sources(
    *,
    library_path: Path,
    library_payload: bytes,
    library_rows: Sequence[object],
    image_path: Path,
    image_payload: bytes,
    image_rows: Sequence[object],
    bindings: Sequence[ManifestBinding],
) -> dict[str, object]:
    expected: dict[str, object] = {
        "library_manifest": _source_record(
            library_path, library_payload, library_rows
        ),
        "image_manifest": _source_record(image_path, image_payload, image_rows),
    }
    if len(bindings) == 1:
        binding = bindings[0]
        expected["sheet_manifest"] = {
            "name": binding.path.name,
            "sha256": binding.payload_sha256,
            "row_count": len(binding.rows),
        }
    else:
        expected["sheet_manifests"] = [
            {
                "sheet_manifest_id": binding.source_id,
                "name": binding.path.name,
                "sha256": binding.payload_sha256,
                "row_count": len(binding.rows),
            }
            for binding in bindings
        ]
    return expected


def _validate_draft_annotation(
    value: object,
    *,
    identity: tuple[str, str],
    entity_assets: Sequence[Mapping[str, object]],
) -> None:
    if not isinstance(value, Mapping) or set(value) != _DRAFT_ANNOTATION_KEYS:
        raise TileReviewCompileError("batch template draft annotation 字段无效。")
    if (
        value.get("entity_kind") != identity[0]
        or value.get("entity_id") != identity[1]
        or value.get("review_state") != ""
        or value.get("legacy_context_used") is not False
        or value.get("summer28_relevance") != "unassessed"
        or value.get("trend_cues") != []
        or value.get("evidence") != []
        or value.get("uncertainties") != []
    ):
        raise TileReviewCompileError("batch template draft annotation 已被填充或漂移。")
    observations = value.get("visual_observations")
    if (
        not isinstance(observations, Mapping)
        or set(observations) != _VISUAL_KEYS
        or any(observations[key] != [] for key in _VISUAL_KEYS)
    ):
        raise TileReviewCompileError("batch template visual_observations 必须保持空白。")
    raw_reviews = value.get("asset_reviews")
    if not isinstance(raw_reviews, Sequence) or isinstance(
        raw_reviews, (str, bytes, bytearray)
    ):
        raise TileReviewCompileError("batch template asset_reviews 无效。")
    expected = {
        str(asset["asset_key"]): (
            "unreadable"
            if asset["freeze_header_parse_status"] == "unreadable"
            else ""
        )
        for asset in entity_assets
    }
    actual: dict[str, str] = {}
    for raw in raw_reviews:
        if not isinstance(raw, Mapping) or set(raw) != _DRAFT_ASSET_REVIEW_KEYS:
            raise TileReviewCompileError("batch template asset_review 行字段无效。")
        asset_key = str(raw.get("asset_key") or "")
        if asset_key in actual:
            raise TileReviewCompileError("batch template asset_review 重复。")
        actual[asset_key] = str(raw.get("status") or "")
    if actual != expected:
        raise TileReviewCompileError("batch template asset_reviews 与 ledger 不一致。")


def _validate_legacy_shell(value: object) -> None:
    if not isinstance(value, Mapping) or set(value) != {"reference_only"}:
        raise TileReviewCompileError("batch template legacy_context 边界无效。")
    reference = value.get("reference_only")
    if not isinstance(reference, Mapping) or set(reference) != {
        "existing_category",
        "existing_names",
        "recorded_material",
    }:
        raise TileReviewCompileError("batch template legacy_context.reference_only 无效。")
    category = reference.get("existing_category")
    names = reference.get("existing_names")
    if not isinstance(category, Mapping) or set(category) != {
        "category_id",
        "category_name",
        "category_source",
        "confidence",
    }:
        raise TileReviewCompileError("batch template legacy category shell 无效。")
    if not isinstance(names, Mapping) or set(names) != {"name_zh", "name_en"}:
        raise TileReviewCompileError("batch template legacy names shell 无效。")


def _serialized_sheet_ref(sheet_ref: object) -> dict[str, object]:
    result = {
        "sheet_file": sheet_ref.sheet_file,
        "sheet_index": sheet_ref.sheet_index,
        "cell_index": sheet_ref.cell_index,
        "row": sheet_ref.row,
        "column": sheet_ref.column,
        "sheet_sha256": sheet_ref.sheet_sha256,
        "primary_asset_key": sheet_ref.primary_asset_key,
        "render_status": sheet_ref.render_status,
    }
    if sheet_ref.sheet_ref_id != sheet_ref.sheet_file:
        result.update(
            {
                "sheet_manifest_id": sheet_ref.sheet_manifest_id,
                "sheet_ref_id": sheet_ref.sheet_ref_id,
                "batch_id": sheet_ref.batch_id,
            }
        )
    return result


def _validate_entity_template(
    value: object,
    *,
    batch_id: str,
    ledger_entities: Mapping[tuple[str, str], Mapping[str, object]],
    sheet_refs: Mapping[str, object],
) -> tuple[str, str]:
    if not isinstance(value, Mapping) or set(value) not in (
        _ENTITY_TEMPLATE_BASE_KEYS,
        _ENTITY_TEMPLATE_EXTENDED_KEYS,
    ):
        raise TileReviewCompileError("batch template entity 行字段无效。")
    raw_identity = value.get("identity")
    if not isinstance(raw_identity, Mapping) or set(raw_identity) != _IDENTITY_KEYS:
        raise TileReviewCompileError("batch template identity 字段无效。")
    kind = _canonical_entity_kind(
        raw_identity.get("entity_kind"), field="template.identity.entity_kind"
    )
    entity_id = _canonical_entity_id(
        raw_identity.get("entity_id"), kind=kind, field="template.identity.entity_id"
    )
    identity = (kind, entity_id)
    ledger_entity = ledger_entities.get(identity)
    if ledger_entity is None:
        raise TileReviewCompileError(f"batch template 引用未知 ledger 实体：{identity}")
    expected_lifecycle = (
        "candidate" if kind == "candidate_item" else ledger_entity["lifecycle_status"]
    )
    if (
        raw_identity.get("lifecycle") != expected_lifecycle
        or raw_identity.get("visual_status") != ledger_entity["freeze_visual_status"]
        or value.get("home_batch_id") != batch_id
    ):
        raise TileReviewCompileError(f"batch template 实体状态不一致：{identity}")

    entity_assets = list(ledger_entity["assets"])
    raw_asset_refs = value.get("asset_refs")
    if not isinstance(raw_asset_refs, Sequence) or isinstance(
        raw_asset_refs, (str, bytes, bytearray)
    ):
        raise TileReviewCompileError("batch template asset_refs 无效。")
    expected_assets = {str(asset["asset_key"]): asset for asset in entity_assets}
    actual_keys: set[str] = set()
    for raw_asset_ref in raw_asset_refs:
        if not isinstance(raw_asset_ref, Mapping) or set(raw_asset_ref) != _ASSET_REF_KEYS:
            raise TileReviewCompileError("batch template asset_ref 字段无效。")
        asset_key = str(raw_asset_ref.get("asset_key") or "")
        asset = expected_assets.get(asset_key)
        if asset is None or asset_key in actual_keys:
            raise TileReviewCompileError("batch template asset_ref 未精确覆盖 ledger。")
        actual_keys.add(asset_key)
        expected_ref = sheet_refs.get(asset_key)
        raw_sheet_refs = raw_asset_ref.get("sheet_refs")
        expected_sheet_payload = (
            _serialized_sheet_ref(expected_ref) if expected_ref is not None else None
        )
        if (
            expected_ref is None
            or raw_asset_ref.get("asset_id") != asset["asset_id"]
            or raw_asset_ref.get("content_sha256") != asset["content_sha256"]
            or raw_asset_ref.get("header_parse_status")
            != asset["freeze_header_parse_status"]
            or str(raw_asset_ref.get("safety_flag") or "")
            != asset["freeze_safety_flag"]
            or not isinstance(raw_sheet_refs, Sequence)
            or isinstance(raw_sheet_refs, (str, bytes, bytearray))
            or len(raw_sheet_refs) != 1
            or not isinstance(raw_sheet_refs[0], Mapping)
            or set(raw_sheet_refs[0])
            not in (_SHEET_REF_BASE_KEYS, _SHEET_REF_EXTENDED_KEYS)
            or dict(raw_sheet_refs[0]) != expected_sheet_payload
        ):
            raise TileReviewCompileError(f"batch template asset_ref 漂移：{asset_key}")
    if actual_keys != set(expected_assets):
        raise TileReviewCompileError("batch template entity asset_refs 存在漏图。")

    expected_refs = sorted(
        {sheet_refs[key] for key in expected_assets},
        key=lambda ref: (ref.source_order, ref.sheet_index, ref.sheet_file),
    )
    expects_reference_ids = any(
        ref.sheet_ref_id != ref.sheet_file for ref in expected_refs
    )
    if (
        set(value)
        != (
            _ENTITY_TEMPLATE_EXTENDED_KEYS
            if expects_reference_ids
            else _ENTITY_TEMPLATE_BASE_KEYS
        )
        or value.get("cross_sheet") is not (len(expected_refs) > 1)
        or value.get("referenced_sheet_ids")
        != (
            [ref.sheet_ref_id for ref in expected_refs]
            if expects_reference_ids
            else None
        )
        or value.get("referenced_sheet_files")
        != [ref.sheet_file for ref in expected_refs]
    ):
        raise TileReviewCompileError("batch template referenced sheets 漂移。")
    _validate_draft_annotation(
        value.get("annotation"), identity=identity, entity_assets=entity_assets
    )
    _validate_legacy_shell(value.get("legacy_context"))
    return identity


def _load_batch_templates(
    batch_manifest_path: Path,
    *,
    expected_sources: Mapping[str, object],
    ledger_entities: Mapping[tuple[str, str], Mapping[str, object]],
    sheet_refs: Mapping[str, object],
    sheets: Mapping[str, Mapping[str, object]],
) -> None:
    manifest, _manifest_payload = _load_json(
        Path(batch_manifest_path), label="batch manifest"
    )
    expected_manifest_keys = (
        _BATCH_MANIFEST_BASE_KEYS
        if "sheet_manifest" in expected_sources
        else _BATCH_MANIFEST_EXTENDED_KEYS
    )
    if set(manifest) != expected_manifest_keys:
        raise TileReviewCompileError("batch manifest 顶层字段无效。")
    if manifest.get("schema_version") != BATCH_TEMPLATE_SCHEMA:
        raise TileReviewCompileError("batch manifest schema_version 无效。")
    if manifest.get("source_manifests") != expected_sources:
        raise TileReviewCompileError("batch manifest source_manifests 与当前输入不一致。")
    raw_batches = manifest.get("batches")
    if not isinstance(raw_batches, Sequence) or isinstance(
        raw_batches, (str, bytes, bytearray)
    ):
        raise TileReviewCompileError("batch manifest batches 无效。")
    if _nonnegative_int(manifest.get("batch_total"), field="batch_total") != len(
        raw_batches
    ):
        raise TileReviewCompileError("batch manifest batch_total 不一致。")
    expected_asset_total = sum(
        len(entity["assets"]) for entity in ledger_entities.values()
    )
    if (
        _nonnegative_int(manifest.get("entity_total"), field="entity_total")
        != len(ledger_entities)
        or _nonnegative_int(manifest.get("asset_total"), field="asset_total")
        != expected_asset_total
        or (
            "sheet_manifests" in expected_sources
            and _nonnegative_int(
                manifest.get("sheet_manifest_total"),
                field="sheet_manifest_total",
            )
            != len(expected_sources["sheet_manifests"])
        )
        or _nonnegative_int(manifest.get("sheet_total"), field="sheet_total")
        != len(sheets)
    ):
        raise TileReviewCompileError("batch manifest totals 与输入不一致。")

    expected_home_batches: dict[tuple[str, str], str] = {}
    expected_sheet_entity_refs: dict[
        str, dict[tuple[str, str], set[str]]
    ] = defaultdict(lambda: defaultdict(set))
    for identity, entity in ledger_entities.items():
        entity_assets = list(entity["assets"])
        visual_status = str(entity["freeze_visual_status"])
        if visual_status == "no_image":
            home_batch = "special:no-image"
        elif visual_status in {"header_unreadable", "partial_header_parse"}:
            home_batch = "special:unreadable"
        else:
            entity_refs = [
                sheet_refs[str(asset["asset_key"])] for asset in entity_assets
            ]
            if not entity_refs:
                raise TileReviewCompileError(
                    f"可审阅 ledger 实体缺少 sheet ref：{identity}"
                )
            home_batch = min(
                entity_refs,
                key=lambda ref: (
                    ref.source_order,
                    ref.sheet_index,
                    ref.sheet_file,
                ),
            ).batch_id
        expected_home_batches[identity] = home_batch
        for asset in entity_assets:
            asset_key = str(asset["asset_key"])
            ref = sheet_refs[asset_key]
            expected_sheet_entity_refs[ref.batch_id][identity].add(asset_key)

    expected_batch_ids = {
        str(sheet["batch_id"]) for sheet in sheets.values()
    } | set(expected_home_batches.values())

    manifest_dir = Path(batch_manifest_path).parent
    assigned_entities: set[tuple[str, str]] = set()
    seen_files: set[str] = set()
    seen_batch_ids: set[str] = set()
    sheet_batch_total = 0
    for raw_batch in raw_batches:
        if not isinstance(raw_batch, Mapping) or set(raw_batch) != _BATCH_REF_KEYS:
            raise TileReviewCompileError("batch manifest batch 行字段无效。")
        filename = str(raw_batch.get("file") or "")
        if (
            not filename
            or PurePath(filename).name != filename
            or filename in seen_files
        ):
            raise TileReviewCompileError("batch template 文件名无效或重复。")
        seen_files.add(filename)
        batch_id = str(raw_batch.get("batch_id") or "")
        batch_kind = str(raw_batch.get("batch_kind") or "")
        if batch_id in seen_batch_ids or batch_kind not in {
            "sheet",
            "no_image",
            "unreadable",
        }:
            raise TileReviewCompileError("batch id/kind 无效或重复。")
        seen_batch_ids.add(batch_id)
        template, template_payload = _load_json(
            manifest_dir / filename, label=f"batch template {filename}"
        )
        if hashlib.sha256(template_payload).hexdigest() != _sha256(
            raw_batch.get("sha256"), field="batch.sha256"
        ):
            raise TileReviewCompileError(f"batch template SHA-256 漂移：{filename}")
        if set(template) != _TEMPLATE_KEYS:
            raise TileReviewCompileError(f"batch template 顶层字段无效：{filename}")
        if (
            template.get("schema_version") != BATCH_TEMPLATE_SCHEMA
            or template.get("batch_id") != batch_id
            or template.get("batch_kind") != batch_kind
            or template.get("source_manifests") != expected_sources
            or template.get("annotation_policy") != _EXPECTED_ANNOTATION_POLICY
        ):
            raise TileReviewCompileError(f"batch template 合同漂移：{filename}")

        raw_sheet_refs = template.get("sheet_entity_refs")
        if not isinstance(raw_sheet_refs, Sequence) or isinstance(
            raw_sheet_refs, (str, bytes, bytearray)
        ):
            raise TileReviewCompileError("batch template sheet_entity_refs 无效。")
        if _nonnegative_int(
            raw_batch.get("sheet_entity_ref_count"), field="sheet_entity_ref_count"
        ) != len(raw_sheet_refs):
            raise TileReviewCompileError("batch sheet_entity_ref_count 不一致。")
        expected_raw_sheet_refs = [
            {
                "entity_kind": identity[0],
                "entity_id": identity[1],
                "home_batch_id": expected_home_batches[identity],
                "local_asset_keys": sorted(asset_keys),
            }
            for identity, asset_keys in sorted(
                expected_sheet_entity_refs.get(batch_id, {}).items()
            )
        ]
        if list(raw_sheet_refs) != expected_raw_sheet_refs:
            raise TileReviewCompileError(
                "batch sheet_entity_refs 未精确覆盖 ledger/contact。"
            )

        if batch_kind == "sheet":
            sheet_batch_total += 1
            raw_sheet = template.get("sheet")
            if not isinstance(raw_sheet, Mapping) or set(raw_sheet) not in (
                _SHEET_TEMPLATE_BASE_KEYS,
                _SHEET_TEMPLATE_EXTENDED_KEYS,
            ):
                raise TileReviewCompileError("sheet batch 缺少严格 sheet metadata。")
            expected_sheet = sheets.get(str(raw_sheet.get("sheet_ref_id") or ""))
            if expected_sheet is None:
                expected_sheet = sheets.get(str(raw_sheet.get("sheet_file") or ""))
            expected_sheet_payload = None
            if expected_sheet is not None:
                expected_sheet_payload = {
                    key: expected_sheet[key] for key in _SHEET_TEMPLATE_BASE_KEYS
                }
                if expected_sheet["sheet_ref_id"] != expected_sheet["sheet_file"]:
                    expected_sheet_payload.update(
                        {
                            "sheet_manifest_id": expected_sheet["sheet_manifest_id"],
                            "sheet_ref_id": expected_sheet["sheet_ref_id"],
                        }
                    )
            if dict(raw_sheet) != expected_sheet_payload:
                raise TileReviewCompileError("batch template sheet metadata 漂移。")
            if (
                expected_sheet is None
                or expected_sheet["batch_id"] != batch_id
                or expected_sheet["annotation_file"] != filename
            ):
                raise TileReviewCompileError("batch template sheet 文件/batch id 漂移。")
        elif template.get("sheet") is not None or raw_sheet_refs != []:
            raise TileReviewCompileError("special batch 不得携带 sheet metadata。")
        elif (
            batch_id,
            batch_kind,
            filename,
        ) not in {
            (
                "special:no-image",
                "no_image",
                "special-no-image.annotation-template.json",
            ),
            (
                "special:unreadable",
                "unreadable",
                "special-unreadable.annotation-template.json",
            ),
        }:
            raise TileReviewCompileError("special batch id/文件名漂移。")

        raw_entities = template.get("entity_annotations")
        if not isinstance(raw_entities, Sequence) or isinstance(
            raw_entities, (str, bytes, bytearray)
        ):
            raise TileReviewCompileError("batch template entity_annotations 无效。")
        if _nonnegative_int(
            raw_batch.get("entity_annotation_count"),
            field="entity_annotation_count",
        ) != len(raw_entities):
            raise TileReviewCompileError("batch entity_annotation_count 不一致。")
        for raw_entity in raw_entities:
            identity = _validate_entity_template(
                raw_entity,
                batch_id=batch_id,
                ledger_entities=ledger_entities,
                sheet_refs=sheet_refs,
            )
            if identity in assigned_entities:
                raise TileReviewCompileError("batch templates 实体重复。")
            assigned_entities.add(identity)
            if expected_home_batches[identity] != batch_id:
                raise TileReviewCompileError("batch template 实体 home batch 漂移。")
            visual_status = ledger_entities[identity]["freeze_visual_status"]
            expected_kind = (
                "no_image"
                if visual_status == "no_image"
                else "unreadable"
                if visual_status in {"header_unreadable", "partial_header_parse"}
                else "sheet"
            )
            if batch_kind != expected_kind:
                raise TileReviewCompileError("batch template home batch 与 visual_status 不一致。")
    if assigned_entities != set(ledger_entities):
        raise TileReviewCompileError("batch templates 未逐实体精确覆盖 ledger。")
    if sheet_batch_total != len(sheets):
        raise TileReviewCompileError("batch templates 未逐sheet精确覆盖 contact manifests。")
    if seen_batch_ids != expected_batch_ids:
        raise TileReviewCompileError("batch templates batch id 集合不完整或有额外项。")


def _material_values(value: object, *, field: str) -> tuple[tuple[str, str, str], ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise TileReviewCompileError(f"{field} 必须是数组。")
    if len(value) > MAX_LIST_ITEMS:
        raise TileReviewCompileError(f"{field} 数量超过限制。")
    result: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw) != _MATERIAL_KEYS:
            raise TileReviewCompileError(f"{field} 行字段无效。")
        source_classification = str(raw.get("classification") or "")
        classification = _MATERIAL_CLASSIFICATION_MAP.get(source_classification)
        if classification is None:
            raise TileReviewCompileError(f"{field}.classification 无效。")
        observation = _text(
            raw.get("observation"), field=f"{field}.observation", required=True
        )
        marker = (classification, observation.casefold())
        if marker in seen:
            raise TileReviewCompileError(f"{field} 包含重复值。")
        seen.add(marker)
        result.append((classification, observation, source_classification))
    return tuple(result)


def _normalize_review_record(
    value: Mapping[str, object], *, label: str,
) -> ReviewRecord:
    if set(value) != _JSONL_REVIEW_KEYS:
        raise TileReviewCompileError(f"{label} 字段集合无效。")
    if value.get("schema_version") != JSONL_REVIEW_SCHEMA_VERSION:
        raise TileReviewCompileError(f"{label}.schema_version 无效。")
    sheet_file = str(value.get("sheet_file") or "")
    if _SHEET_FILE_RE.fullmatch(sheet_file) is None:
        raise TileReviewCompileError(f"{label}.sheet_file 无效。")
    relevance = str(value.get("summer28_relevance") or "")
    if relevance not in _RELEVANCE_VALUES:
        raise TileReviewCompileError(f"{label}.summer28_relevance 无效。")
    return ReviewRecord(
        sheet_file=sheet_file,
        sheet_sha256=_sha256(
            value.get("sheet_sha256"), field=f"{label}.sheet_sha256"
        ),
        cell_index=_positive_int(
            value.get("cell_index"), field=f"{label}.cell_index", maximum=30
        ),
        category_observation=_text(
            value.get("category_observation"),
            field=f"{label}.category_observation",
            maximum=1_500,
        ),
        colors=_string_values(value.get("colors"), field=f"{label}.colors"),
        material_evidence=_material_values(
            value.get("material_evidence"), field=f"{label}.material_evidence"
        ),
        forms=_string_values(value.get("forms"), field=f"{label}.forms"),
        surfaces=_string_values(value.get("surfaces"), field=f"{label}.surfaces"),
        patterns=_string_values(value.get("patterns"), field=f"{label}.patterns"),
        crafts=_string_values(value.get("crafts"), field=f"{label}.crafts"),
        scenes=_string_values(value.get("scenes"), field=f"{label}.scenes"),
        trend_cues=_canonical_trend_values(
            value.get("trend_cues"), field=f"{label}.trend_cues", maximum=200
        ),
        summer28_relevance=relevance,
        uncertainties=_string_values(
            value.get("uncertainties"), field=f"{label}.uncertainties"
        ),
    )


def _parse_jsonl_reviews(path: Path) -> tuple[str, list[ReviewRecord], str]:
    if _JSONL_FILE_RE.fullmatch(Path(path).name) is None:
        raise TileReviewCompileError("JSONL review 文件名必须是 sheet-NNNN.jsonl。")
    rows, payload = _load_jsonl(path, label=f"tile review {Path(path).name}")
    if len(rows) > MAX_REVIEW_FILE_ROWS:
        raise TileReviewCompileError("单个 tile review 文件不能超过 30 行。")
    records = [
        _normalize_review_record(
            row, label=f"tile review {Path(path).name}[{index}]"
        )
        for index, row in enumerate(rows, start=1)
    ]
    sheet_files = {record.sheet_file for record in records}
    if len(sheet_files) != 1:
        raise TileReviewCompileError("单个 JSONL review 只能包含一个 sheet_file。")
    sheet_file = next(iter(sheet_files))
    expected_file = f"{Path(path).stem}.png"
    if sheet_file != expected_file:
        raise TileReviewCompileError("JSONL review 文件名与 sheet_file 不一致。")
    return sheet_file, records, hashlib.sha256(payload).hexdigest()


def _tsv_values(value: str, *, field: str) -> tuple[str, ...]:
    normalized_value = value.strip()
    if normalized_value == "-":
        return ()
    if not normalized_value:
        raise TileReviewCompileError(f"{field} 空值必须写为 '-'。")
    parts = normalized_value.split("|")
    if any(not part.strip() or part.strip() == "-" for part in parts):
        raise TileReviewCompileError(f"{field} 多值格式无效。")
    return _string_values(parts, field=field, maximum=200)


def _tsv_trend_values(value: str, *, field: str) -> tuple[str, ...]:
    if value == "-":
        return ()
    if not value:
        raise TileReviewCompileError(f"{field} 空值必须写为 '-'。")
    parts = value.split("|")
    if any(not part or part == "-" for part in parts):
        raise TileReviewCompileError(f"{field} 多值格式无效。")
    return _canonical_trend_values(parts, field=field, maximum=200)


def _parse_tsv_reviews(path: Path) -> tuple[str, list[ReviewRecord], str]:
    match = _TSV_FILE_RE.fullmatch(Path(path).name)
    if match is None:
        raise TileReviewCompileError("TSV review 文件名必须是 sheet-NNNN.tsv。")
    payload = _read_bound_file(
        Path(path), label=f"tile review {Path(path).name}"
    )
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TileReviewCompileError("TSV review 必须是 UTF-8。") from exc
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter="\t", strict=True))
    except csv.Error as exc:
        raise TileReviewCompileError("TSV review 解析失败。") from exc
    if not rows or tuple(rows[0]) != TSV_COLUMNS:
        raise TileReviewCompileError("TSV review 表头必须与固定13列完全一致。")
    if len(rows) < 2 or len(rows) - 1 > MAX_REVIEW_FILE_ROWS:
        raise TileReviewCompileError("TSV review 数据行数必须为 1 到 30。")
    sheet_file = f"{match.group(1)}.png"
    records: list[ReviewRecord] = []
    for row_number, row in enumerate(rows[1:], start=2):
        label = f"TSV review {Path(path).name} 第 {row_number} 行"
        if len(row) != len(TSV_COLUMNS):
            raise TileReviewCompileError(f"{label} 列数不是 13。")
        raw = dict(zip(TSV_COLUMNS, row))
        cell_token = raw["cell_index"].strip()
        if re.fullmatch(r"[1-9][0-9]*", cell_token) is None:
            raise TileReviewCompileError(f"{label}.cell_index 无效。")
        cell_index = int(cell_token)
        category = raw["category_observation"].strip()
        if category == "-":
            category = ""
        else:
            category = _text(
                category,
                field=f"{label}.category_observation",
                required=True,
                maximum=1_500,
            )
        classifications = _tsv_values(
            raw["material_classification"],
            field=f"{label}.material_classification",
        )
        observations = _tsv_values(
            raw["material_observation"],
            field=f"{label}.material_observation",
        )
        if len(classifications) != len(observations):
            raise TileReviewCompileError(
                f"{label} material classification/observation 必须逐项等长。"
            )
        materials: list[tuple[str, str, str]] = []
        for classification, observation in zip(classifications, observations):
            normalized_classification = _MATERIAL_CLASSIFICATION_MAP.get(classification)
            if normalized_classification is None:
                raise TileReviewCompileError(
                    f"{label}.material_classification 无效。"
                )
            materials.append(
                (normalized_classification, observation, classification)
            )
        relevance = raw["summer28_relevance"].strip()
        if relevance == "-":
            relevance = "unassessed"
        if relevance not in _RELEVANCE_VALUES:
            raise TileReviewCompileError(f"{label}.summer28_relevance 无效。")
        records.append(
            ReviewRecord(
                sheet_file=sheet_file,
                sheet_sha256=None,
                cell_index=_positive_int(
                    cell_index, field=f"{label}.cell_index", maximum=30
                ),
                category_observation=category,
                colors=_tsv_values(raw["colors"], field=f"{label}.colors"),
                material_evidence=tuple(materials),
                forms=_tsv_values(raw["forms"], field=f"{label}.forms"),
                surfaces=_tsv_values(
                    raw["surfaces"], field=f"{label}.surfaces"
                ),
                patterns=_tsv_values(
                    raw["patterns"], field=f"{label}.patterns"
                ),
                crafts=_tsv_values(raw["crafts"], field=f"{label}.crafts"),
                scenes=_tsv_values(raw["scenes"], field=f"{label}.scenes"),
                trend_cues=_tsv_trend_values(
                    raw["trend_cues"], field=f"{label}.trend_cues"
                ),
                summer28_relevance=relevance,
                uncertainties=_tsv_values(
                    raw["uncertainties"], field=f"{label}.uncertainties"
                ),
            )
        )
    return sheet_file, records, hashlib.sha256(payload).hexdigest()


def _review_is_semantically_empty(review: ReviewRecord) -> bool:
    return (
        not review.category_observation
        and not review.colors
        and not review.material_evidence
        and not review.forms
        and not review.surfaces
        and not review.patterns
        and not review.crafts
        and not review.scenes
        and not review.trend_cues
        and review.summer28_relevance == "unassessed"
        and not review.uncertainties
    )


def _bind_review_records(
    review_inputs: Sequence[tuple[str | None, Path]],
    *,
    bindings: Sequence[ManifestBinding],
    review_file_bindings: Mapping[tuple[str, str], ReviewFileBinding],
    tiles: Mapping[tuple[str, str, int], TileRecord],
    allowed_trend_keys: Sequence[str],
) -> dict[tuple[str, str, int], ReviewRecord]:
    if not review_inputs:
        raise TileReviewCompileError("至少需要一个 tile review 输入。")
    namespaces = {binding.namespace for binding in bindings}
    namespaces_by_sheet: dict[str, set[str]] = defaultdict(set)
    for namespace, sheet_file, _cell in tiles:
        namespaces_by_sheet[sheet_file].add(namespace)
    records: dict[tuple[str, str, int], ReviewRecord] = {}
    seen_paths: set[Path] = set()
    seen_review_sheets: dict[tuple[str, str], Path] = {}
    used_file_bindings: set[tuple[str, str]] = set()
    for explicit_namespace, raw_path in review_inputs:
        path = Path(raw_path).expanduser()
        path_identity = path.absolute()
        if path_identity in seen_paths:
            raise TileReviewCompileError("重复传入同一个 tile review 路径。")
        seen_paths.add(path_identity)
        if path.suffix == ".jsonl":
            sheet_file, file_records, payload_sha = _parse_jsonl_reviews(path)
        elif path.suffix == ".tsv":
            sheet_file, file_records, payload_sha = _parse_tsv_reviews(path)
        else:
            raise TileReviewCompileError("tile review 只允许 .jsonl 或 .tsv。")
        if explicit_namespace is None:
            candidates = namespaces_by_sheet.get(sheet_file, set())
            if len(candidates) != 1:
                raise TileReviewCompileError(
                    f"跨源同名 sheet 歧义，必须显式指定 namespace：{sheet_file}"
                )
            namespace = next(iter(candidates))
        else:
            namespace = explicit_namespace
            if namespace not in namespaces:
                raise TileReviewCompileError(f"tile review namespace 未声明：{namespace}")
        file_binding_key = (namespace, path.name)
        file_binding = review_file_bindings.get(file_binding_key)
        if file_binding is None:
            raise TileReviewCompileError(
                f"tile review 缺少显式可信 binding：{file_binding_key}"
            )
        if (
            payload_sha != file_binding.review_sha256
            or sheet_file != file_binding.sheet_file
        ):
            raise TileReviewCompileError(
                f"tile review 文件 SHA-256 或 sheet 绑定漂移：{file_binding_key}"
            )
        used_file_bindings.add(file_binding_key)
        logical_sheet = (namespace, sheet_file)
        if logical_sheet in seen_review_sheets:
            raise TileReviewCompileError(
                "同一 namespace/sheet 只能由一个 review 文件提供："
                f"{seen_review_sheets[logical_sheet]} 与 {path}"
            )
        seen_review_sheets[logical_sheet] = path
        for review in file_records:
            coordinate = (namespace, review.sheet_file, review.cell_index)
            tile = tiles.get(coordinate)
            if tile is None:
                raise TileReviewCompileError(f"tile review 引用未知 sheet/cell：{coordinate}")
            if coordinate in records:
                raise TileReviewCompileError(f"tile review sheet/cell 重复：{coordinate}")
            if file_binding.sheet_sha256 != tile.sheet_sha256:
                raise TileReviewCompileError(
                    f"tile review binding sheet SHA-256 漂移：{coordinate}"
                )
            if review.sheet_sha256 is not None and (
                review.sheet_sha256 != tile.sheet_sha256
                or review.sheet_sha256 != file_binding.sheet_sha256
            ):
                raise TileReviewCompileError(f"tile review sheet SHA-256 漂移：{coordinate}")
            unsupported = sorted(set(review.trend_cues) - set(allowed_trend_keys))
            if unsupported:
                raise TileReviewCompileError(
                    "tile review trend key 越界：" + ", ".join(unsupported)
                )
            if tile.reviewable:
                if not review.category_observation:
                    raise TileReviewCompileError(
                        f"reviewable tile 必须显式填写 category_observation：{coordinate}"
                    )
            elif not _review_is_semantically_empty(review):
                raise TileReviewCompileError(
                    f"unreadable tile 只能提交空语义占位记录：{coordinate}"
                )
            records[coordinate] = review
    if used_file_bindings != set(review_file_bindings):
        missing = sorted(set(review_file_bindings) - used_file_bindings)[:5]
        extra = sorted(used_file_bindings - set(review_file_bindings))[:5]
        raise TileReviewCompileError(
            "tile reviews 与 review bindings 未逐文件精确覆盖；"
            f"missing={missing}, extra={extra}。"
        )
    if set(records) != set(tiles):
        missing = sorted(set(tiles) - set(records))[:5]
        extra = sorted(set(records) - set(tiles))[:5]
        raise TileReviewCompileError(
            "tile reviews 必须逐sheet/cell精确覆盖全部 contact tiles；"
            f"missing={missing}, extra={extra}。"
        )
    return records


def _discover_review_directories(
    review_directories: Mapping[str, Path],
) -> list[tuple[str, Path]]:
    discovered: list[tuple[str, Path]] = []
    for namespace, raw_directory in review_directories.items():
        if not _NAMESPACE_RE.fullmatch(namespace):
            raise TileReviewCompileError(f"tile review directory namespace 无效：{namespace}")
        directory = Path(raw_directory).expanduser()
        descriptor = -1
        verification_descriptor = -1
        try:
            descriptor, directory = _open_directory_path(
                directory, label=f"tile review directory {namespace}"
            )
            opened = os.fstat(descriptor)
            names = sorted(os.listdir(descriptor))
            if not names:
                raise TileReviewCompileError(f"tile review directory 为空：{directory}")
            seen_sheets: set[str] = set()
            for name in names:
                jsonl_match = _JSONL_FILE_RE.fullmatch(name)
                tsv_match = _TSV_FILE_RE.fullmatch(name)
                try:
                    entry_metadata = os.stat(
                        name, dir_fd=descriptor, follow_symlinks=False
                    )
                except OSError as exc:
                    raise TileReviewCompileError(
                        f"tile review directory entry 无法安全检查：{name}"
                    ) from exc
                if (
                    (jsonl_match is None and tsv_match is None)
                    or not stat.S_ISREG(entry_metadata.st_mode)
                    or stat.S_ISLNK(entry_metadata.st_mode)
                ):
                    raise TileReviewCompileError(
                        f"tile review directory 含非预期文件：{name}"
                    )
                sheet_stem = (jsonl_match or tsv_match).group(1)  # type: ignore[union-attr]
                if sheet_stem in seen_sheets:
                    raise TileReviewCompileError(
                        f"同一 sheet 同时存在双格式或重复文件：{sheet_stem}"
                    )
                seen_sheets.add(sheet_stem)
                discovered.append((namespace, directory / name))
            if _stat_identity(opened) != _stat_identity(os.fstat(descriptor)):
                raise TileReviewCompileError("tile review directory 扫描时发生变化。")
            verification_descriptor, _ = _open_directory_path(
                directory, label=f"tile review directory {namespace}"
            )
            if _inode_identity(opened) != _inode_identity(
                os.fstat(verification_descriptor)
            ):
                raise TileReviewCompileError("tile review directory pathname 发生变化。")
        finally:
            if verification_descriptor >= 0:
                os.close(verification_descriptor)
            if descriptor >= 0:
                os.close(descriptor)
    return discovered


def _evidence_statement(tile: TileRecord, review: ReviewRecord) -> str:
    provenance = (
        f"[tile={tile.namespace}/{tile.sheet_file}#cell-{tile.cell_index:02d}]"
        f"[sheet-sha256={tile.sheet_sha256}]"
    )
    if tile.render_status == "safe_thumbnail":
        provenance += (
            "[safe-thumbnail-sha256=" + tile.safe_thumbnail_sha256 + "]"
        )
    material_sources = sorted(
        {
            f"{source}->{classification}"
            for classification, _observation, source in review.material_evidence
            if source != classification
        }
    )
    if material_sources:
        provenance += "[material-classification-source=" + ",".join(
            material_sources
        ) + "]"
    return _text(
        f"{review.category_observation} {provenance}",
        field="compiled evidence.statement",
        required=True,
    )


def _compile_annotations(
    *,
    ledger: Mapping[str, object],
    tiles: Mapping[tuple[str, str, int], TileRecord],
    reviews: Mapping[tuple[str, str, int], ReviewRecord],
    namespace_order: Mapping[str, int],
) -> list[dict[str, object]]:
    asset_sources: dict[str, tuple[TileRecord, ReviewRecord]] = {}
    ordered_tiles = sorted(
        tiles.values(),
        key=lambda tile: (
            namespace_order[tile.namespace],
            int(_SHEET_FILE_RE.fullmatch(tile.sheet_file).group(1)),  # type: ignore[union-attr]
            tile.cell_index,
        ),
    )
    for tile in ordered_tiles:
        review = reviews[tile.coordinate]
        for linked in tile.linked_assets:
            asset_key = str(linked["asset_key"])
            if asset_key in asset_sources:
                raise TileReviewCompileError(
                    f"contact linked_assets 重复映射同一 asset：{asset_key}"
                )
            asset_sources[asset_key] = (tile, review)

    all_ledger_assets = {
        str(asset["asset_key"])
        for entity in ledger["entities"]
        for asset in entity["assets"]
    }
    if set(asset_sources) != all_ledger_assets:
        raise TileReviewCompileError("tile linked_assets 未逐asset精确覆盖 ledger。")

    trend_order = {
        key: index for index, key in enumerate(ledger["allowed_trend_keys"])
    }
    annotations: list[dict[str, object]] = []
    for entity in ledger["entities"]:
        identity = (str(entity["entity_kind"]), str(entity["entity_id"]))
        entity_assets = list(entity["assets"])
        readable_sources: list[tuple[Mapping[str, object], TileRecord, ReviewRecord]] = []
        asset_reviews: list[dict[str, str]] = []
        evidence: list[dict[str, object]] = []
        for asset in entity_assets:
            asset_key = str(asset["asset_key"])
            tile, review = asset_sources[asset_key]
            linked_identity = next(
                (
                    (
                        _canonical_entity_kind(
                            linked.get("entity_kind"),
                            field="linked_asset.entity_kind",
                        ),
                        str(linked.get("entity_id") or ""),
                    )
                    for linked in tile.linked_assets
                    if linked.get("asset_key") == asset_key
                ),
                None,
            )
            if linked_identity != identity:
                raise TileReviewCompileError(
                    f"linked asset 实体与 ledger 不一致：{asset_key}"
                )
            if asset["freeze_header_parse_status"] == "unreadable":
                asset_reviews.append({"asset_key": asset_key, "status": "unreadable"})
                continue
            if not tile.reviewable:
                raise TileReviewCompileError(
                    f"header-ok asset 被映射到不可审阅 tile：{asset_key}"
                )
            asset_reviews.append({"asset_key": asset_key, "status": "reviewed"})
            readable_sources.append((asset, tile, review))
            evidence.append(
                {
                    "level": "V",
                    "statement": _evidence_statement(tile, review),
                    "asset_keys": [asset_key],
                    "pages": [],
                }
            )

        relevance_values = {
            review.summer28_relevance for _asset, _tile, review in readable_sources
        }
        if len(relevance_values) > 1:
            raise TileReviewCompileError(
                "同一实体跨tile的 summer28_relevance 不一致，拒绝推断："
                f"{identity[0]}:{identity[1]}={sorted(relevance_values)}"
            )
        relevance = (
            next(iter(relevance_values)) if relevance_values else "unassessed"
        )
        visual = {
            "colors": _stable_union(
                [review.colors for _asset, _tile, review in readable_sources]
            ),
            "material_evidence": _stable_material_union(
                [
                    review.material_evidence
                    for _asset, _tile, review in readable_sources
                ]
            ),
            "forms": _stable_union(
                [review.forms for _asset, _tile, review in readable_sources]
            ),
            "surfaces": _stable_union(
                [review.surfaces for _asset, _tile, review in readable_sources]
            ),
            "patterns": _stable_union(
                [review.patterns for _asset, _tile, review in readable_sources]
            ),
            "crafts": _stable_union(
                [review.crafts for _asset, _tile, review in readable_sources]
            ),
            "scenes": _stable_union(
                [review.scenes for _asset, _tile, review in readable_sources]
            ),
        }
        trend_cues = _stable_union(
            [review.trend_cues for _asset, _tile, review in readable_sources]
        )
        trend_cues.sort(key=lambda key: trend_order[key])
        review_state = (
            "reviewed"
            if entity_assets
            and all(row["status"] == "reviewed" for row in asset_reviews)
            else "unreviewable"
        )
        annotations.append(
            {
                "schema_version": ANNOTATION_SCHEMA_VERSION,
                "entity_kind": identity[0],
                "entity_id": identity[1],
                "review_state": review_state,
                "asset_reviews": asset_reviews,
                "visual_observations": visual,
                "trend_cues": trend_cues,
                "evidence": evidence,
                "uncertainties": _stable_union(
                    [
                        review.uncertainties
                        for _asset, _tile, review in readable_sources
                    ]
                ),
                "summer28_relevance": relevance,
                "legacy_context_used": False,
            }
        )
    return annotations


def _annotations_payload(annotations: Sequence[Mapping[str, object]]) -> bytes:
    return b"\n".join(canonical_bytes(row) for row in annotations) + b"\n"


def _cleanup_staging_directory(
    parent_descriptor: int,
    *,
    stage_name: str,
    stage_descriptor: int,
    stage_identity: tuple[int, int] | None,
    payload_identity: tuple[int, int] | None,
) -> None:
    """Remove only objects still proven to be this invocation's staging."""

    if stage_descriptor >= 0 and payload_identity is not None:
        try:
            current_payload = os.stat(
                "payload", dir_fd=stage_descriptor, follow_symlinks=False
            )
        except FileNotFoundError:
            current_payload = None
        if (
            current_payload is not None
            and stat.S_ISREG(current_payload.st_mode)
            and _inode_identity(current_payload) == payload_identity
        ):
            os.unlink("payload", dir_fd=stage_descriptor)
            os.fsync(stage_descriptor)

    if stage_identity is None:
        return
    try:
        current_stage = os.stat(
            stage_name, dir_fd=parent_descriptor, follow_symlinks=False
        )
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(current_stage.st_mode) or _inode_identity(
        current_stage
    ) != stage_identity:
        return
    if stage_descriptor >= 0 and _inode_identity(
        os.fstat(stage_descriptor)
    ) != stage_identity:
        return
    os.rmdir(stage_name, dir_fd=parent_descriptor)
    os.fsync(parent_descriptor)


def _write_new_private_file(path: Path, payload: bytes) -> None:
    target = Path(path)
    parent_descriptor = -1
    verification_descriptor = -1
    stage_descriptor = -1
    payload_descriptor = -1
    stage_name = ""
    stage_identity: tuple[int, int] | None = None
    payload_identity: tuple[int, int] | None = None
    try:
        parent_descriptor, filename, _expanded = _open_parent_directory(
            target, label="输出文件"
        )
        parent_metadata = os.fstat(parent_descriptor)
        if (
            not stat.S_ISDIR(parent_metadata.st_mode)
            or parent_metadata.st_uid != os.geteuid()
            or stat.S_IMODE(parent_metadata.st_mode) & 0o022
        ):
            raise TileReviewCompileError(
                "输出目录必须由当前用户持有且不得允许 group/other 写入。"
            )

        for _attempt in range(16):
            candidate = f".tile-review-staging-{secrets.token_hex(16)}"
            try:
                os.mkdir(candidate, 0o700, dir_fd=parent_descriptor)
            except FileExistsError:
                continue
            stage_name = candidate
            break
        if not stage_name:
            raise TileReviewCompileError("无法创建唯一私有 staging 目录。")
        current_stage = os.stat(
            stage_name, dir_fd=parent_descriptor, follow_symlinks=False
        )
        if (
            not stat.S_ISDIR(current_stage.st_mode)
            or current_stage.st_uid != os.geteuid()
            or stat.S_IMODE(current_stage.st_mode) != 0o700
        ):
            raise TileReviewCompileError("staging 目录身份或权限无效。")
        stage_identity = _inode_identity(current_stage)
        stage_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        stage_descriptor = os.open(
            stage_name, stage_flags, dir_fd=parent_descriptor
        )
        if _inode_identity(os.fstat(stage_descriptor)) != stage_identity:
            raise TileReviewCompileError("staging 目录在打开时发生变化。")

        payload_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        payload_descriptor = os.open(
            "payload", payload_flags, 0o600, dir_fd=stage_descriptor
        )
        created_payload = os.fstat(payload_descriptor)
        if not stat.S_ISREG(created_payload.st_mode):
            raise TileReviewCompileError("staging payload 不是普通文件。")
        payload_identity = _inode_identity(created_payload)
        os.fchmod(payload_descriptor, 0o600)
        offset = 0
        while offset < len(payload):
            written = os.write(payload_descriptor, payload[offset:])
            if written < 1:
                raise OSError("short write")
            offset += written
        os.fsync(payload_descriptor)
        completed_payload = os.fstat(payload_descriptor)
        if (
            not stat.S_ISREG(completed_payload.st_mode)
            or _inode_identity(completed_payload) != payload_identity
            or completed_payload.st_size != len(payload)
            or stat.S_IMODE(completed_payload.st_mode) != 0o600
        ):
            raise TileReviewCompileError("staging payload 完整性校验失败。")
        os.fsync(stage_descriptor)

        os.link(
            "payload",
            filename,
            src_dir_fd=stage_descriptor,
            dst_dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        published = os.stat(
            filename, dir_fd=parent_descriptor, follow_symlinks=False
        )
        if (
            not stat.S_ISREG(published.st_mode)
            or _inode_identity(published) != payload_identity
            or published.st_size != len(payload)
            or stat.S_IMODE(published.st_mode) != 0o600
        ):
            raise TileReviewCompileError("原子发布后的 final 身份校验失败。")
        os.fsync(parent_descriptor)
        verification_descriptor, _verified_name, _ = _open_parent_directory(
            target, label="输出文件"
        )
        if _inode_identity(os.fstat(verification_descriptor)) != _inode_identity(
            parent_metadata
        ):
            raise TileReviewCompileError("输出目录 pathname 在发布期间发生变化。")
    except BaseException as primary:
        if payload_descriptor >= 0:
            os.close(payload_descriptor)
            payload_descriptor = -1
        if parent_descriptor >= 0 and stage_name:
            try:
                _cleanup_staging_directory(
                    parent_descriptor,
                    stage_name=stage_name,
                    stage_descriptor=stage_descriptor,
                    stage_identity=stage_identity,
                    payload_identity=payload_identity,
                )
            except BaseException as cleanup_error:
                if hasattr(primary, "add_note"):
                    primary.add_note(f"staging 安全清理失败：{cleanup_error}")
        raise
    else:
        if payload_descriptor >= 0:
            os.close(payload_descriptor)
            payload_descriptor = -1
        _cleanup_staging_directory(
            parent_descriptor,
            stage_name=stage_name,
            stage_descriptor=stage_descriptor,
            stage_identity=stage_identity,
            payload_identity=payload_identity,
        )
    finally:
        if payload_descriptor >= 0:
            os.close(payload_descriptor)
        if verification_descriptor >= 0:
            os.close(verification_descriptor)
        if stage_descriptor >= 0:
            os.close(stage_descriptor)
        if parent_descriptor >= 0:
            os.close(parent_descriptor)


def compile_tile_reviews(
    *,
    ledger_path: Path,
    library_manifest_path: Path,
    image_manifest_path: Path,
    batch_manifest_path: Path,
    sheet_manifests: Mapping[str, Path],
    review_binding_manifests: Mapping[str, Path],
    tile_reviews: Sequence[tuple[str | None, Path]],
    tile_review_directories: Mapping[str, Path] | None = None,
    output_path: Path,
) -> dict[str, object]:
    """Validate all provenance inputs and publish one importable annotation JSONL."""

    ledger_value, _ledger_payload = _load_json(Path(ledger_path), label="ledger")
    library_rows, library_payload = _load_jsonl(
        Path(library_manifest_path), label="freeze library"
    )
    image_rows, image_payload = _load_jsonl(
        Path(image_manifest_path), label="freeze image"
    )
    (
        ledger,
        _batch_entities,
        batch_assets,
        ledger_entities,
        freeze_images,
    ) = _validate_freeze_and_ledger(
        ledger_value=ledger_value,
        library_rows=library_rows,
        library_payload=library_payload,
        image_rows=image_rows,
        image_payload=image_payload,
    )
    bindings, tiles, sheet_refs, sheets = _load_contact_contract(
        sheet_manifests,
        batch_assets=batch_assets,
        freeze_images=freeze_images,
    )
    review_file_bindings = _load_review_binding_contract(
        review_binding_manifests,
        bindings=bindings,
        tiles=tiles,
    )
    expected_sources = _expected_batch_sources(
        library_path=Path(library_manifest_path),
        library_payload=library_payload,
        library_rows=library_rows,
        image_path=Path(image_manifest_path),
        image_payload=image_payload,
        image_rows=image_rows,
        bindings=bindings,
    )
    _load_batch_templates(
        Path(batch_manifest_path),
        expected_sources=expected_sources,
        ledger_entities=ledger_entities,
        sheet_refs=sheet_refs,
        sheets=sheets,
    )
    review_inputs = list(tile_reviews)
    review_inputs.extend(
        _discover_review_directories(tile_review_directories or {})
    )
    review_records = _bind_review_records(
        review_inputs,
        bindings=bindings,
        review_file_bindings=review_file_bindings,
        tiles=tiles,
        allowed_trend_keys=ledger["allowed_trend_keys"],
    )
    annotations = _compile_annotations(
        ledger=ledger,
        tiles=tiles,
        reviews=review_records,
        namespace_order={
            binding.namespace: binding.source_order for binding in bindings
        },
    )
    payload = _annotations_payload(annotations)
    try:
        import_annotations(
            ledger,
            annotations,
            annotation_payload=payload,
        )
    except ManualReviewLedgerError as exc:
        raise TileReviewCompileError(
            f"编译结果未通过 manual_visual_review_ledger importer：{exc}"
        ) from exc
    _write_new_private_file(Path(output_path), payload)
    return {
        "schema_version": COMPILER_SCHEMA_VERSION,
        "entity_total": len(annotations),
        "asset_total": sum(
            len(annotation["asset_reviews"]) for annotation in annotations
        ),
        "tile_total": len(tiles),
        "sheet_total": len(sheets),
        "sheet_manifest_total": len(bindings),
        "review_file_binding_total": len(review_file_bindings),
        "safe_thumbnail_asset_total": sum(
            len(tile.linked_assets)
            for tile in tiles.values()
            if tile.render_status == "safe_thumbnail"
        ),
        "unreadable_asset_total": sum(
            len(tile.linked_assets)
            for tile in tiles.values()
            if tile.render_status == "unreadable"
        ),
        "annotation_jsonl_sha256": hashlib.sha256(payload).hexdigest(),
    }


def _parse_manifest_argument(value: str) -> tuple[str, Path]:
    namespace, separator, raw_path = value.partition("=")
    if not separator or not _NAMESPACE_RE.fullmatch(namespace) or not raw_path:
        raise argparse.ArgumentTypeError(
            "--sheet-manifest 必须使用 namespace=/absolute/or/relative/path 格式"
        )
    return namespace, Path(raw_path)


def _parse_review_argument(value: str) -> tuple[str | None, Path]:
    prefix, separator, raw_path = value.partition("=")
    if separator and _NAMESPACE_RE.fullmatch(prefix) and raw_path:
        return prefix, Path(raw_path)
    return None, Path(value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把逐sheet tile视觉记录机械编译为ledger annotation JSONL。"
    )
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--library-manifest", required=True, type=Path)
    parser.add_argument("--image-manifest", required=True, type=Path)
    parser.add_argument("--batch-manifest", required=True, type=Path)
    parser.add_argument(
        "--sheet-manifest",
        required=True,
        action="append",
        type=_parse_manifest_argument,
        metavar="NAMESPACE=PATH",
        help="可重复；namespace隔离同名sheet_file。",
    )
    parser.add_argument(
        "--tile-review",
        action="append",
        type=_parse_review_argument,
        metavar="[NAMESPACE=]PATH",
        help="可重复；支持严格JSONL或固定13列TSV。",
    )
    parser.add_argument(
        "--tile-review-dir",
        action="append",
        type=_parse_manifest_argument,
        metavar="NAMESPACE=DIR",
        help="可重复；严格发现目录内sheet-NNNN.jsonl/tsv。",
    )
    parser.add_argument(
        "--review-binding-manifest",
        required=True,
        action="append",
        type=_parse_manifest_argument,
        metavar="NAMESPACE=PATH",
        help=(
            "可重复；显式可信sidecar，逐文件锁定review SHA、sheet SHA和"
            "contact manifest。"
        ),
    )
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args(argv)
    sheet_manifests: dict[str, Path] = {}
    for namespace, path in arguments.sheet_manifest:
        if namespace in sheet_manifests:
            parser.error(f"sheet manifest namespace 重复：{namespace}")
        sheet_manifests[namespace] = path
    review_directories: dict[str, Path] = {}
    for namespace, path in arguments.tile_review_dir or []:
        if namespace in review_directories:
            parser.error(f"tile review directory namespace 重复：{namespace}")
        review_directories[namespace] = path
    review_binding_manifests: dict[str, Path] = {}
    for namespace, path in arguments.review_binding_manifest:
        if namespace in review_binding_manifests:
            parser.error(f"review binding manifest namespace 重复：{namespace}")
        review_binding_manifests[namespace] = path
    if not arguments.tile_review and not review_directories:
        parser.error("至少需要一个 --tile-review 或 --tile-review-dir。")
    try:
        result = compile_tile_reviews(
            ledger_path=arguments.ledger,
            library_manifest_path=arguments.library_manifest,
            image_manifest_path=arguments.image_manifest,
            batch_manifest_path=arguments.batch_manifest,
            sheet_manifests=sheet_manifests,
            review_binding_manifests=review_binding_manifests,
            tile_reviews=arguments.tile_review or [],
            tile_review_directories=review_directories,
            output_path=arguments.output,
        )
    except (TileReviewCompileError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
