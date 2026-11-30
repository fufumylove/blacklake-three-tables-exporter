#!/usr/bin/env python3
"""Build empty, traceable manual-review annotation batches from frozen manifests.

The command consumes only local JSONL manifests.  It never opens product
images, performs visual analysis, or copies legacy labels into annotation
fields.  Legacy category/name/material values remain isolated below
``legacy_context.reference_only`` as optional human reference.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence


OUTPUT_SCHEMA = "summer28-manual-review-batch-template-v1"
LIBRARY_SCHEMA = "summer28-library-freeze-v1"
IMAGE_SCHEMA = "summer28-image-freeze-v1"
MAX_INPUT_BYTES = 128 * 1024 * 1024
MAX_ROWS = 100_000
READ_CHUNK_BYTES = 1024 * 1024
ASSETS_PER_SHEET = 30

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
_SHEET_FILE_RE = re.compile(r"^sheet-([0-9]{4})\.png$")
_LIBRARY_VISUAL_STATUSES = {
    "header_parse_ok",
    "no_image",
    "header_unreadable",
    "partial_header_parse",
}
_HEADER_STATUSES = {"ok", "unreadable"}
_SAFETY_FLAGS = {
    "",
    "decompression_bomb_warning",
    "decompression_bomb_error",
}
_ANNOTATION_VISUAL_KEYS = {
    "colors",
    "material_evidence",
    "forms",
    "surfaces",
    "patterns",
    "crafts",
    "scenes",
}


class BatchTemplateBuildError(ValueError):
    """Fail-closed validation error for review-batch generation."""


@dataclass(frozen=True)
class SourceManifest:
    name: str
    sha256: str
    row_count: int


@dataclass(frozen=True)
class LibraryEntity:
    entity_kind: str
    entity_id: str
    lifecycle: str
    visual_status: str
    image_asset_ids: tuple[str, ...]
    header_parse_ok_count: int
    existing_category: Mapping[str, object]
    existing_description: Mapping[str, object]

    @property
    def identity(self) -> tuple[str, str]:
        return self.entity_kind, self.entity_id


@dataclass(frozen=True)
class ImageAsset:
    asset_key: str
    entity_kind: str
    entity_id: str
    asset_id: str
    lifecycle: str
    content_sha256: str
    header_parse_status: str
    safety_flag: str
    sort_order: int
    stored_relpath: str

    @property
    def entity_identity(self) -> tuple[str, str]:
        return self.entity_kind, self.entity_id


@dataclass(frozen=True)
class SheetRef:
    sheet_manifest_id: str
    sheet_ref_id: str
    source_order: int
    batch_id: str
    sheet_file: str
    sheet_index: int
    cell_index: int
    row: int
    column: int
    sheet_sha256: str
    primary_asset_key: str
    render_status: str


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


def _read_regular_file(path: Path, *, label: str) -> bytes:
    try:
        before = path.lstat()
    except FileNotFoundError as exc:
        raise BatchTemplateBuildError(f"{label}不存在：{path}") from exc
    if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise BatchTemplateBuildError(f"{label}必须是非符号链接普通文件。")
    if before.st_size > MAX_INPUT_BYTES:
        raise BatchTemplateBuildError(f"{label}超过大小限制。")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise BatchTemplateBuildError(f"{label}无法安全打开。") from exc
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or _stat_identity(before) != _stat_identity(
            opened
        ):
            raise BatchTemplateBuildError(f"{label}读取前发生变化。")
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
                raise BatchTemplateBuildError(f"{label}超过大小限制。")
        after = os.fstat(descriptor)
        if _stat_identity(opened) != _stat_identity(after) or total != opened.st_size:
            raise BatchTemplateBuildError(f"{label}读取时发生变化。")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _load_jsonl(path: Path, *, label: str) -> tuple[list[Mapping[str, object]], SourceManifest]:
    payload = _read_regular_file(path, label=label)
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BatchTemplateBuildError(f"{label}必须是 UTF-8 JSONL。") from exc

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise BatchTemplateBuildError(f"{label} JSON 字段重复：{key}")
            result[key] = value
        return result

    rows: list[Mapping[str, object]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line, object_pairs_hook=reject_duplicates)
        except json.JSONDecodeError as exc:
            raise BatchTemplateBuildError(
                f"{label}第 {line_number} 行不是有效 JSON。"
            ) from exc
        if not isinstance(value, Mapping):
            raise BatchTemplateBuildError(f"{label}第 {line_number} 行必须是对象。")
        rows.append(value)
        if len(rows) > MAX_ROWS:
            raise BatchTemplateBuildError(f"{label}记录数超过限制。")
    if not rows:
        raise BatchTemplateBuildError(f"{label}不能为空。")
    return rows, SourceManifest(
        name=path.name,
        sha256=hashlib.sha256(payload).hexdigest(),
        row_count=len(rows),
    )


def _identifier(value: object, *, field: str) -> str:
    if isinstance(value, bool):
        raise BatchTemplateBuildError(f"{field}无效。")
    normalized = str(value or "").strip()
    if not _IDENTIFIER_RE.fullmatch(normalized):
        raise BatchTemplateBuildError(f"{field}必须是安全标识符。")
    return normalized


def _entity_kind(value: object, *, field: str) -> str:
    kind = _identifier(value, field=field)
    if kind == "candidate":
        return "candidate_item"
    if kind not in {"candidate_item", "product"}:
        raise BatchTemplateBuildError(f"{field}只允许 candidate/product。")
    return kind


def _sha256(value: object, *, field: str) -> str:
    digest = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        raise BatchTemplateBuildError(f"{field}必须是 64 位 SHA-256。")
    return digest


def _nonnegative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BatchTemplateBuildError(f"{field}必须是非负整数。")
    return value


def _positive_int(value: object, *, field: str) -> int:
    number = _nonnegative_int(value, field=field)
    if number < 1:
        raise BatchTemplateBuildError(f"{field}必须是正整数。")
    return number


def _mapping(value: object, *, field: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise BatchTemplateBuildError(f"{field}必须是对象。")
    return value


def _sequence(value: object, *, field: str) -> Sequence[object]:
    if not isinstance(value, Sequence) or isinstance(
        value, (str, bytes, bytearray)
    ):
        raise BatchTemplateBuildError(f"{field}必须是数组。")
    return value


def _relative_path(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise BatchTemplateBuildError(f"{field}必须是相对 POSIX 路径。")
    pure = PurePosixPath(value)
    if (
        not value
        or len(value) > 1024
        or "\x00" in value
        or "\\" in value
        or pure.is_absolute()
        or value != pure.as_posix()
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise BatchTemplateBuildError(f"{field}路径越界或不规范。")
    return value


def _normalize_library(rows: Sequence[Mapping[str, object]]) -> list[LibraryEntity]:
    entities: list[LibraryEntity] = []
    identities: set[tuple[str, str]] = set()
    for index, row in enumerate(rows):
        field = f"library_manifest[{index}]"
        if row.get("schema_version") != LIBRARY_SCHEMA:
            raise BatchTemplateBuildError(f"{field}.schema_version 无效。")
        if row.get("eligible_state") != "active":
            raise BatchTemplateBuildError(f"{field}.eligible_state 必须是 active。")
        kind = _entity_kind(row.get("entity_kind"), field=f"{field}.entity_kind")
        entity_id = _identifier(row.get("entity_id"), field=f"{field}.entity_id")
        identity = (kind, entity_id)
        if identity in identities:
            raise BatchTemplateBuildError(f"library entity 重复：{kind}:{entity_id}")
        identities.add(identity)
        lifecycle = str(row.get("lifecycle") or "")
        expected_lifecycles = {"candidate"} if kind == "candidate_item" else {
            "sampling",
            "shipped",
        }
        if lifecycle not in expected_lifecycles:
            raise BatchTemplateBuildError(f"{field}.lifecycle 无效。")
        visual_status = str(row.get("visual_status") or "")
        if visual_status not in _LIBRARY_VISUAL_STATUSES:
            raise BatchTemplateBuildError(f"{field}.visual_status 无效。")
        raw_asset_ids = _sequence(
            row.get("image_asset_ids"), field=f"{field}.image_asset_ids"
        )
        asset_ids = tuple(
            _identifier(value, field=f"{field}.image_asset_ids")
            for value in raw_asset_ids
        )
        if len(set(asset_ids)) != len(asset_ids):
            raise BatchTemplateBuildError(f"{field}.image_asset_ids 重复。")
        image_count = _nonnegative_int(row.get("image_count"), field=f"{field}.image_count")
        if image_count != len(asset_ids):
            raise BatchTemplateBuildError(f"{field}.image_count 与 asset IDs 不一致。")
        if (visual_status == "no_image") != (image_count == 0):
            raise BatchTemplateBuildError(f"{field}.visual_status 与 image_count 冲突。")
        existing_category = _mapping(
            row.get("existing_category"), field=f"{field}.existing_category"
        )
        existing_description = _mapping(
            row.get("existing_description"), field=f"{field}.existing_description"
        )
        if existing_category.get("reference_only") is not True:
            raise BatchTemplateBuildError(f"{field}.existing_category 必须 reference_only。")
        if existing_description.get("reference_only") is not True:
            raise BatchTemplateBuildError(
                f"{field}.existing_description 必须 reference_only。"
            )
        entities.append(
            LibraryEntity(
                entity_kind=kind,
                entity_id=entity_id,
                lifecycle=lifecycle,
                visual_status=visual_status,
                image_asset_ids=asset_ids,
                header_parse_ok_count=_nonnegative_int(
                    row.get("header_parse_ok_count"),
                    field=f"{field}.header_parse_ok_count",
                ),
                existing_category=dict(existing_category),
                existing_description=dict(existing_description),
            )
        )
    entities.sort(key=lambda entity: entity.identity)
    return entities


def _normalize_images(
    rows: Sequence[Mapping[str, object]],
    entities: Sequence[LibraryEntity],
) -> list[ImageAsset]:
    entity_by_identity = {entity.identity: entity for entity in entities}
    assets: list[ImageAsset] = []
    asset_keys: set[str] = set()
    by_entity: dict[tuple[str, str], list[ImageAsset]] = defaultdict(list)
    for index, row in enumerate(rows):
        field = f"image_manifest[{index}]"
        if row.get("schema_version") != IMAGE_SCHEMA:
            raise BatchTemplateBuildError(f"{field}.schema_version 无效。")
        kind = _entity_kind(row.get("entity_kind"), field=f"{field}.entity_kind")
        entity_id = _identifier(row.get("entity_id"), field=f"{field}.entity_id")
        identity = (kind, entity_id)
        entity = entity_by_identity.get(identity)
        if entity is None:
            raise BatchTemplateBuildError(f"{field}引用未知实体。")
        lifecycle = str(row.get("lifecycle") or "")
        if lifecycle != entity.lifecycle:
            raise BatchTemplateBuildError(f"{field}.lifecycle 与 library 不一致。")
        if row.get("asset_type") != "image":
            raise BatchTemplateBuildError(f"{field}.asset_type 必须是 image。")
        asset_id = _identifier(row.get("asset_id"), field=f"{field}.asset_id")
        asset_key = f"{kind}:{entity_id}:{asset_id}"
        if asset_key in asset_keys:
            raise BatchTemplateBuildError(f"image asset 重复：{asset_key}")
        asset_keys.add(asset_key)
        actual = _mapping(row.get("actual"), field=f"{field}.actual")
        header_status = str(actual.get("header_parse_status") or "")
        if header_status not in _HEADER_STATUSES:
            raise BatchTemplateBuildError(f"{field}.actual.header_parse_status 无效。")
        safety_flag = str(actual.get("safety_flag") or "")
        if safety_flag not in _SAFETY_FLAGS:
            raise BatchTemplateBuildError(f"{field}.actual.safety_flag 无效。")
        if header_status == "unreadable" and safety_flag:
            raise BatchTemplateBuildError(f"{field} unreadable/safety_flag 冲突。")
        asset = ImageAsset(
            asset_key=asset_key,
            entity_kind=kind,
            entity_id=entity_id,
            asset_id=asset_id,
            lifecycle=lifecycle,
            content_sha256=_sha256(
                actual.get("sha256"), field=f"{field}.actual.sha256"
            ),
            header_parse_status=header_status,
            safety_flag=safety_flag,
            sort_order=_nonnegative_int(
                row.get("sort_order"), field=f"{field}.sort_order"
            ),
            stored_relpath=_relative_path(
                row.get("stored_relpath"), field=f"{field}.stored_relpath"
            ),
        )
        assets.append(asset)
        by_entity[identity].append(asset)

    for entity in entities:
        entity_assets = by_entity.get(entity.identity, [])
        actual_ids = {asset.asset_id for asset in entity_assets}
        if actual_ids != set(entity.image_asset_ids):
            raise BatchTemplateBuildError(
                f"library/image asset 覆盖不一致：{entity.entity_kind}:{entity.entity_id}"
            )
        header_ok = sum(asset.header_parse_status == "ok" for asset in entity_assets)
        statuses = {asset.header_parse_status for asset in entity_assets}
        expected_status = (
            "no_image"
            if not entity_assets
            else "header_parse_ok"
            if statuses == {"ok"}
            else "header_unreadable"
            if statuses == {"unreadable"}
            else "partial_header_parse"
        )
        if entity.visual_status != expected_status:
            raise BatchTemplateBuildError(
                f"library/image visual_status 不一致：{entity.entity_kind}:{entity.entity_id}"
            )
        if entity.header_parse_ok_count != header_ok:
            raise BatchTemplateBuildError(
                "library/image header_parse_ok_count 不一致："
                f"{entity.entity_kind}:{entity.entity_id}"
            )
    assets.sort(
        key=lambda asset: (
            asset.entity_kind,
            asset.entity_id,
            asset.sort_order,
            asset.asset_id,
        )
    )
    return assets


def _normalize_contact(
    sources: Sequence[tuple[str, int, Sequence[Mapping[str, object]]]],
    assets: Sequence[ImageAsset],
) -> tuple[dict[str, SheetRef], dict[str, dict[str, object]]]:
    asset_by_key = {asset.asset_key: asset for asset in assets}
    refs: dict[str, SheetRef] = {}
    sheets: dict[str, dict[str, object]] = {}
    occupied_cells: set[tuple[str, str, int]] = set()
    sheet_hash_sources: dict[tuple[str, str], str] = {}
    multiple_sources = len(sources) > 1
    indexed_rows = [
        (source_id, source_order, index, row)
        for source_id, source_order, rows in sources
        for index, row in enumerate(rows)
    ]
    for source_id, source_order, index, row in indexed_rows:
        field = f"{source_id}.sheet_manifest[{index}]"
        if row.get("schema_version") != 1:
            raise BatchTemplateBuildError(f"{field}.schema_version 无效。")
        sheet_file = str(row.get("sheet_file") or "")
        match = _SHEET_FILE_RE.fullmatch(sheet_file)
        if match is None:
            raise BatchTemplateBuildError(f"{field}.sheet_file 无效。")
        sheet_index = _positive_int(row.get("sheet_index"), field=f"{field}.sheet_index")
        if sheet_index != int(match.group(1)):
            raise BatchTemplateBuildError(f"{field}.sheet_index 与文件名不一致。")
        cell_index = _positive_int(row.get("cell_index"), field=f"{field}.cell_index")
        row_number = _positive_int(row.get("row"), field=f"{field}.row")
        column = _positive_int(row.get("column"), field=f"{field}.column")
        if cell_index > ASSETS_PER_SHEET or row_number > 5 or column > 6:
            raise BatchTemplateBuildError(f"{field} sheet cell 越界。")
        if row_number != (cell_index - 1) // 6 + 1 or column != (cell_index - 1) % 6 + 1:
            raise BatchTemplateBuildError(f"{field} row/column 与 cell 不一致。")
        sheet_ref_id = (
            f"{source_id}:{sheet_file}" if multiple_sources else sheet_file
        )
        batch_id = (
            f"sheet:{source_id}:{sheet_index:04d}"
            if multiple_sources
            else f"sheet:{sheet_index:04d}"
        )
        annotation_file = (
            f"{source_id}-sheet-{sheet_index:04d}.annotation-template.json"
            if multiple_sources
            else f"sheet-{sheet_index:04d}.annotation-template.json"
        )
        cell_identity = (source_id, sheet_file, cell_index)
        if cell_identity in occupied_cells:
            raise BatchTemplateBuildError(f"{field} sheet cell 重复。")
        occupied_cells.add(cell_identity)
        sheet_sha = _sha256(row.get("sheet_sha256"), field=f"{field}.sheet_sha256")
        source_sheet_hash = (source_id, sheet_sha)
        previous_sheet_file = sheet_hash_sources.get(source_sheet_hash)
        if previous_sheet_file is not None and previous_sheet_file != sheet_file:
            raise BatchTemplateBuildError(
                f"{field} 在同一来源内重复引用 sheet SHA：{previous_sheet_file}。"
            )
        sheet_hash_sources[source_sheet_hash] = sheet_file
        sheet_state = sheets.setdefault(
            sheet_ref_id,
            {
                "sheet_manifest_id": source_id,
                "sheet_ref_id": sheet_ref_id,
                "source_order": source_order,
                "batch_id": batch_id,
                "annotation_file": annotation_file,
                "sheet_file": sheet_file,
                "sheet_index": sheet_index,
                "sheet_sha256": sheet_sha,
            },
        )
        if sheet_state != {
            "sheet_manifest_id": source_id,
            "sheet_ref_id": sheet_ref_id,
            "source_order": source_order,
            "batch_id": batch_id,
            "annotation_file": annotation_file,
            "sheet_file": sheet_file,
            "sheet_index": sheet_index,
            "sheet_sha256": sheet_sha,
        }:
            raise BatchTemplateBuildError(f"{field} sheet metadata 不一致。")
        primary_key = str(row.get("primary_asset_key") or "")
        if str(row.get("asset_key") or "") != primary_key:
            raise BatchTemplateBuildError(f"{field}.asset_key 必须等于 primary_asset_key。")
        raw_asset_keys = _sequence(row.get("asset_keys"), field=f"{field}.asset_keys")
        asset_keys = [str(value or "") for value in raw_asset_keys]
        linked_rows = _sequence(row.get("linked_assets"), field=f"{field}.linked_assets")
        if (
            not asset_keys
            or len(set(asset_keys)) != len(asset_keys)
            or len(asset_keys) != len(linked_rows)
            or _positive_int(
                row.get("linked_count"), field=f"{field}.linked_count"
            )
            != len(asset_keys)
            or primary_key not in asset_keys
        ):
            raise BatchTemplateBuildError(f"{field} linked asset 映射无效。")
        linked_keys: list[str] = []
        linked_assets_for_tile: list[ImageAsset] = []
        for linked_index, raw_linked in enumerate(linked_rows):
            linked = _mapping(raw_linked, field=f"{field}.linked_assets[{linked_index}]")
            asset_key = str(linked.get("asset_key") or "")
            asset = asset_by_key.get(asset_key)
            if asset is None or asset_key in refs:
                raise BatchTemplateBuildError(f"{field} asset 未知或重复：{asset_key}")
            linked_kind = _entity_kind(
                linked.get("entity_kind"), field=f"{field}.linked_assets.entity_kind"
            )
            linked_entity_id = _identifier(
                linked.get("entity_id"), field=f"{field}.linked_assets.entity_id"
            )
            linked_asset_id = _identifier(
                linked.get("asset_id"), field=f"{field}.linked_assets.asset_id"
            )
            if (
                (linked_kind, linked_entity_id, linked_asset_id)
                != (asset.entity_kind, asset.entity_id, asset.asset_id)
                or _sha256(
                    linked.get("content_sha256"),
                    field=f"{field}.linked_assets.content_sha256",
                )
                != asset.content_sha256
                or linked.get("header_parse_status") != asset.header_parse_status
                or str(linked.get("safety_flag") or "") != asset.safety_flag
                or linked.get("reviewable")
                is not (asset.header_parse_status != "unreadable")
            ):
                raise BatchTemplateBuildError(f"{field} linked asset 与 freeze 不一致。")
            render_status = str(row.get("render_status") or "")
            expected_render = (
                "unreadable"
                if asset.header_parse_status == "unreadable"
                else "safe_thumbnail"
                if asset.safety_flag
                else "rendered"
            )
            if render_status != expected_render:
                raise BatchTemplateBuildError(f"{field}.render_status 与 asset 不一致。")
            refs[asset_key] = SheetRef(
                sheet_manifest_id=source_id,
                sheet_ref_id=sheet_ref_id,
                source_order=source_order,
                batch_id=batch_id,
                sheet_file=sheet_file,
                sheet_index=sheet_index,
                cell_index=cell_index,
                row=row_number,
                column=column,
                sheet_sha256=sheet_sha,
                primary_asset_key=primary_key,
                render_status=render_status,
            )
            linked_keys.append(asset_key)
            linked_assets_for_tile.append(asset)
        if linked_keys != asset_keys:
            raise BatchTemplateBuildError(f"{field}.asset_keys 顺序/内容不一致。")
        primary_asset = asset_by_key.get(primary_key)
        if (
            primary_asset is None
            or len({asset.content_sha256 for asset in linked_assets_for_tile}) != 1
            or _sha256(row.get("content_sha256"), field=f"{field}.content_sha256")
            != primary_asset.content_sha256
            or row.get("header_parse_status") != primary_asset.header_parse_status
            or str(row.get("safety_flag") or "") != primary_asset.safety_flag
            or row.get("reviewable")
            is not (primary_asset.header_parse_status != "unreadable")
        ):
            raise BatchTemplateBuildError(f"{field} primary/tile 内容映射不一致。")
    if set(refs) != set(asset_by_key):
        missing = len(set(asset_by_key) - set(refs))
        extra = len(set(refs) - set(asset_by_key))
        raise BatchTemplateBuildError(
            f"contact manifest 必须逐 asset 精确覆盖；missing={missing}, extra={extra}。"
        )
    return refs, sheets


def _source_manifest_payload(
    library: SourceManifest,
    images: SourceManifest,
    contacts: Sequence[tuple[str, SourceManifest]],
) -> dict[str, object]:
    result: dict[str, object] = {
        "library_manifest": vars(library),
        "image_manifest": vars(images),
    }
    if len(contacts) == 1:
        result["sheet_manifest"] = vars(contacts[0][1])
    else:
        result["sheet_manifests"] = [
            {"sheet_manifest_id": source_id, **vars(source)}
            for source_id, source in contacts
        ]
    return result


def _sheet_manifest_id(path: Path) -> str:
    canonical_path = os.path.abspath(os.fspath(path))
    path_digest = hashlib.sha256(os.fsencode(canonical_path)).hexdigest()[:16]
    return f"sheet-manifest-{path_digest}"


def _empty_annotation(entity: LibraryEntity, assets: Sequence[ImageAsset]) -> dict[str, object]:
    return {
        "entity_kind": entity.entity_kind,
        "entity_id": entity.entity_id,
        "review_state": "",
        "asset_reviews": [
            {
                "asset_key": asset.asset_key,
                "status": (
                    "unreadable" if asset.header_parse_status == "unreadable" else ""
                ),
            }
            for asset in assets
        ],
        "visual_observations": {
            "colors": [],
            "material_evidence": [],
            "forms": [],
            "surfaces": [],
            "patterns": [],
            "crafts": [],
            "scenes": [],
        },
        "trend_cues": [],
        "evidence": [],
        "uncertainties": [],
        "legacy_context_used": False,
        "summer28_relevance": "unassessed",
    }


def _legacy_context(entity: LibraryEntity) -> dict[str, object]:
    category = entity.existing_category
    description = entity.existing_description
    return {
        "reference_only": {
            "existing_category": {
                "category_id": category.get("category_id"),
                "category_name": category.get("category_name"),
                "category_source": category.get("category_source"),
                "confidence": category.get("confidence"),
            },
            "existing_names": {
                "name_zh": description.get("name_zh", ""),
                "name_en": description.get("name_en", ""),
            },
            "recorded_material": description.get("material", ""),
        }
    }


def _asset_ref(asset: ImageAsset, sheet_ref: SheetRef) -> dict[str, object]:
    sheet_payload = {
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
        sheet_payload.update(
            {
                "sheet_manifest_id": sheet_ref.sheet_manifest_id,
                "sheet_ref_id": sheet_ref.sheet_ref_id,
                "batch_id": sheet_ref.batch_id,
            }
        )
    return {
        "asset_key": asset.asset_key,
        "asset_id": asset.asset_id,
        "content_sha256": asset.content_sha256,
        "header_parse_status": asset.header_parse_status,
        "safety_flag": asset.safety_flag,
        "sheet_refs": [sheet_payload],
    }


def _entity_template(
    entity: LibraryEntity,
    assets: Sequence[ImageAsset],
    refs: Mapping[str, SheetRef],
    *,
    home_batch_id: str,
) -> dict[str, object]:
    referenced_sheet_refs = sorted(
        {refs[asset.asset_key] for asset in assets},
        key=lambda ref: (ref.source_order, ref.sheet_index, ref.sheet_file),
    )
    result = {
        "identity": {
            "entity_kind": entity.entity_kind,
            "entity_id": entity.entity_id,
            "lifecycle": entity.lifecycle,
            "visual_status": entity.visual_status,
        },
        "home_batch_id": home_batch_id,
        "cross_sheet": len(referenced_sheet_refs) > 1,
        "referenced_sheet_files": [ref.sheet_file for ref in referenced_sheet_refs],
        "asset_refs": [_asset_ref(asset, refs[asset.asset_key]) for asset in assets],
        "annotation": _empty_annotation(entity, assets),
        "legacy_context": _legacy_context(entity),
    }
    if any(ref.sheet_ref_id != ref.sheet_file for ref in referenced_sheet_refs):
        result["referenced_sheet_ids"] = [
            ref.sheet_ref_id for ref in referenced_sheet_refs
        ]
    return result


def _annotation_policy() -> dict[str, object]:
    return {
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


def _build_batches(
    entities: Sequence[LibraryEntity],
    assets: Sequence[ImageAsset],
    refs: Mapping[str, SheetRef],
    sheets: Mapping[str, Mapping[str, object]],
    source_manifests: Mapping[str, object],
) -> list[tuple[str, dict[str, object]]]:
    assets_by_entity: dict[tuple[str, str], list[ImageAsset]] = defaultdict(list)
    for asset in assets:
        assets_by_entity[asset.entity_identity].append(asset)

    home_batch_by_entity: dict[tuple[str, str], str] = {}
    entity_templates: dict[tuple[str, str], dict[str, object]] = {}
    for entity in entities:
        entity_assets = assets_by_entity.get(entity.identity, [])
        if entity.visual_status == "no_image":
            home_batch = "special:no-image"
        elif entity.visual_status in {"header_unreadable", "partial_header_parse"}:
            home_batch = "special:unreadable"
        else:
            entity_sheet_refs = [refs[asset.asset_key] for asset in entity_assets]
            if not entity_sheet_refs:
                raise BatchTemplateBuildError(
                    f"可审阅实体缺少 sheet ref：{entity.entity_kind}:{entity.entity_id}"
                )
            home_batch = min(
                entity_sheet_refs,
                key=lambda ref: (ref.source_order, ref.sheet_index, ref.sheet_file),
            ).batch_id
        home_batch_by_entity[entity.identity] = home_batch
        entity_templates[entity.identity] = _entity_template(
            entity,
            entity_assets,
            refs,
            home_batch_id=home_batch,
        )

    entity_refs_by_sheet: dict[str, dict[tuple[str, str], set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for asset in assets:
        sheet_ref_id = refs[asset.asset_key].sheet_ref_id
        entity_refs_by_sheet[sheet_ref_id][asset.entity_identity].add(asset.asset_key)

    batches: list[tuple[str, dict[str, object]]] = []
    for sheet_ref_id, sheet in sorted(
        sheets.items(),
        key=lambda item: (
            int(item[1]["source_order"]),
            int(item[1]["sheet_index"]),
        ),
    ):
        batch_id = str(sheet["batch_id"])
        home_entities = [
            entity_templates[identity]
            for identity in sorted(entity_templates)
            if home_batch_by_entity[identity] == batch_id
        ]
        sheet_entity_refs = [
            {
                "entity_kind": identity[0],
                "entity_id": identity[1],
                "home_batch_id": home_batch_by_entity[identity],
                "local_asset_keys": sorted(asset_keys),
            }
            for identity, asset_keys in sorted(
                entity_refs_by_sheet[sheet_ref_id].items()
            )
        ]
        sheet_payload = {
            key: value
            for key, value in sheet.items()
            if key not in {"annotation_file", "batch_id", "source_order"}
        }
        if sheet["sheet_ref_id"] == sheet["sheet_file"]:
            sheet_payload.pop("sheet_manifest_id")
            sheet_payload.pop("sheet_ref_id")
        batches.append(
            (
                str(sheet["annotation_file"]),
                {
                    "schema_version": OUTPUT_SCHEMA,
                    "batch_id": batch_id,
                    "batch_kind": "sheet",
                    "source_manifests": source_manifests,
                    "annotation_policy": _annotation_policy(),
                    "sheet": sheet_payload,
                    "sheet_entity_refs": sheet_entity_refs,
                    "entity_annotations": home_entities,
                },
            )
        )

    special_definitions = (
        ("special:no-image", "no_image", "special-no-image.annotation-template.json"),
        (
            "special:unreadable",
            "unreadable",
            "special-unreadable.annotation-template.json",
        ),
    )
    for batch_id, batch_kind, filename in special_definitions:
        special_entities = [
            entity_templates[identity]
            for identity in sorted(entity_templates)
            if home_batch_by_entity[identity] == batch_id
        ]
        if special_entities:
            batches.append(
                (
                    filename,
                    {
                        "schema_version": OUTPUT_SCHEMA,
                        "batch_id": batch_id,
                        "batch_kind": batch_kind,
                        "source_manifests": source_manifests,
                        "annotation_policy": _annotation_policy(),
                        "sheet": None,
                        "sheet_entity_refs": [],
                        "entity_annotations": special_entities,
                    },
                )
            )
    return batches


def _json_payload(value: Mapping[str, object]) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def _write_private_file(path: Path, payload: bytes) -> None:
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = -1
    try:
        descriptor = os.open(path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        offset = 0
        while offset < len(payload):
            written = os.write(descriptor, payload[offset:])
            if written < 1:
                raise OSError("short write")
            offset += written
        os.fsync(descriptor)
    except Exception:
        if descriptor >= 0:
            os.close(descriptor)
            descriptor = -1
        path.unlink(missing_ok=True)
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _validate_output(output_dir: Path) -> Path:
    parent = output_dir.parent
    try:
        metadata = parent.lstat()
    except FileNotFoundError as exc:
        raise BatchTemplateBuildError("输出目录父目录必须已存在。") from exc
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise BatchTemplateBuildError("输出目录父目录必须是非符号链接目录。")
    if os.path.lexists(output_dir):
        raise BatchTemplateBuildError("输出目录必须是尚不存在的新路径。")
    return parent


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def build_batch_templates(
    *,
    library_manifest_path: Path,
    image_manifest_path: Path,
    sheet_manifest_path: Path | None = None,
    sheet_manifest_paths: Sequence[Path] | None = None,
    output_dir: Path,
) -> dict[str, object]:
    """Validate frozen manifests and publish empty annotation batches."""

    library_rows, library_source = _load_jsonl(
        Path(library_manifest_path).expanduser(), label="library manifest"
    )
    image_rows, image_source = _load_jsonl(
        Path(image_manifest_path).expanduser(), label="image manifest"
    )
    if sheet_manifest_path is not None and sheet_manifest_paths is not None:
        raise BatchTemplateBuildError(
            "sheet_manifest_path 与 sheet_manifest_paths 不能同时传入。"
        )
    raw_contact_paths = (
        [Path(sheet_manifest_path)]
        if sheet_manifest_path is not None
        else [Path(path) for path in sheet_manifest_paths or ()]
    )
    if not raw_contact_paths:
        raise BatchTemplateBuildError("至少需要一个 sheet manifest。")
    contact_inputs: list[
        tuple[str, int, list[Mapping[str, object]], SourceManifest]
    ] = []
    seen_contact_paths: set[Path] = set()
    seen_source_ids: set[str] = set()
    for source_order, raw_path in enumerate(raw_contact_paths, start=1):
        contact_path = raw_path.expanduser()
        path_identity = contact_path.absolute()
        if path_identity in seen_contact_paths:
            raise BatchTemplateBuildError("重复传入同一个 sheet manifest 路径。")
        seen_contact_paths.add(path_identity)
        source_id = _sheet_manifest_id(path_identity)
        if source_id in seen_source_ids:
            raise BatchTemplateBuildError("sheet manifest 来源标签冲突。")
        seen_source_ids.add(source_id)
        rows, source = _load_jsonl(
            contact_path, label=f"sheet manifest {source_order}"
        )
        contact_inputs.append((source_id, source_order, rows, source))
    entities = _normalize_library(library_rows)
    assets = _normalize_images(image_rows, entities)
    refs, sheets = _normalize_contact(
        [(source_id, source_order, rows) for source_id, source_order, rows, _ in contact_inputs],
        assets,
    )
    sources = _source_manifest_payload(
        library_source,
        image_source,
        [(source_id, source) for source_id, _, _, source in contact_inputs],
    )
    batches = _build_batches(entities, assets, refs, sheets, sources)
    target = Path(output_dir).expanduser()
    parent = _validate_output(target)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.staging-", dir=parent))
    os.chmod(staging, 0o700)
    summary: dict[str, object] | None = None
    try:
        batch_manifest_rows: list[dict[str, object]] = []
        assigned_entities: set[tuple[str, str]] = set()
        for filename, batch in batches:
            payload = _json_payload(batch)
            _write_private_file(staging / filename, payload)
            for item in batch["entity_annotations"]:  # type: ignore[index]
                identity = item["identity"]  # type: ignore[index]
                key = (str(identity["entity_kind"]), str(identity["entity_id"]))
                if key in assigned_entities:
                    raise BatchTemplateBuildError(f"输出实体重复：{key[0]}:{key[1]}")
                assigned_entities.add(key)
            batch_manifest_rows.append(
                {
                    "batch_id": batch["batch_id"],
                    "batch_kind": batch["batch_kind"],
                    "file": filename,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "entity_annotation_count": len(batch["entity_annotations"]),
                    "sheet_entity_ref_count": len(batch["sheet_entity_refs"]),
                }
            )
        expected_entities = {entity.identity for entity in entities}
        if assigned_entities != expected_entities:
            raise BatchTemplateBuildError("输出未逐实体精确覆盖。")
        batch_manifest = {
            "schema_version": OUTPUT_SCHEMA,
            "source_manifests": sources,
            "batch_total": len(batch_manifest_rows),
            "entity_total": len(entities),
            "asset_total": len(assets),
            "sheet_total": len(sheets),
            "batches": batch_manifest_rows,
        }
        if len(contact_inputs) > 1:
            batch_manifest["sheet_manifest_total"] = len(contact_inputs)
        manifest_payload = _json_payload(batch_manifest)
        _write_private_file(staging / "batch_manifest.json", manifest_payload)
        for path in staging.iterdir():
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
                raise BatchTemplateBuildError("输出文件类型或权限无效。")
        _fsync_directory(staging)
        summary = {
            "schema_version": OUTPUT_SCHEMA,
            "batch_total": len(batch_manifest_rows),
            "entity_total": len(entities),
            "asset_total": len(assets),
            "sheet_total": len(sheets),
            "batch_manifest_sha256": hashlib.sha256(manifest_payload).hexdigest(),
        }
        if len(contact_inputs) > 1:
            summary["sheet_manifest_total"] = len(contact_inputs)
        if os.path.lexists(target):
            raise BatchTemplateBuildError("输出目录在生成期间被占用。")
        os.rename(staging, target)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise
    if summary is None:  # pragma: no cover - internal invariant
        raise BatchTemplateBuildError("annotation batch 构建未完成。")
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从冻结 manifests 生成空的人工视觉标注批次模板。"
    )
    parser.add_argument("--library-manifest", required=True, type=Path)
    parser.add_argument("--image-manifest", required=True, type=Path)
    parser.add_argument(
        "--sheet-manifest",
        required=True,
        action="append",
        type=Path,
        help="可重复传入；至少一个。",
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = build_batch_templates(
            library_manifest_path=args.library_manifest,
            image_manifest_path=args.image_manifest,
            sheet_manifest_paths=args.sheet_manifest,
            output_dir=args.output_dir,
        )
    except (BatchTemplateBuildError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
