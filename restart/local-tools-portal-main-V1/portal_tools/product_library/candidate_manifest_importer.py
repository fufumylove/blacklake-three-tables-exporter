"""Fail-closed importer for the image-first candidate material pool.

Candidate material is intentionally *not* a product.  This manifest therefore
has no product identity, lifecycle, public-token, or pricing fields.  Every
item is a group of verified raster images plus an optional visual category and
typed tags.  ``category: null`` is an explicit, importable "unclassified"
state for material that must not be forced into a formal-product category.

Schema v1::

    {
      "schema_version": 1,
      "manifest_id": "<canonical sha256 excluding this field>",
      "items": [{
        "source_item_id": "folder-a/item-001",
        "category": {
          "value": "午餐包", "source": "ai", "confidence": null,
          "evidence": ["visual-audit.jsonl#candidate-001:category"]
        },
        "grouping_kind": "single",
        "tags": {"type": [{
          "value": "保温午餐包", "source": "ai", "confidence": null,
          "evidence": ["visual-audit.jsonl#candidate-001:type"]
        }]},
        "assets": [{
          "source_item_id": "folder-a/item-001/image-001",
          "asset_type": "image",
          "size_bytes": 123,
          "sha256": "...",
          "source": {"kind": "loose", "path": "folder-a/image.png"}
        }]
      }]
    }

All source text and metadata are data only.  Nothing in a manifest is opened as
an URL, evaluated, or executed.  The public functions require explicit source,
database, and asset roots; this module exposes no web route and no production
default path.
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import io
import json
import math
import os
import sqlite3
import stat
import warnings
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterator
from urllib.parse import quote

from PIL import Image, UnidentifiedImageError

from portal_tools.product_library.manifest_importer import (
    IMAGE_FORMATS,
    IMAGE_MIMETYPES,
    MAX_ASSET_BYTES,
    MAX_ASSETS,
    MAX_IMAGE_PIXELS,
    MAX_PRODUCTS,
    MAX_TOTAL_ASSET_BYTES,
    ManifestImportError,
    _asset_root,
    _canonical_bytes,
    _ensure_destination_parent,
    _load_manifest,
    _nonnegative_int,
    _optional_text,
    _read_pptx_member,
    _read_regular_file,
    _reject_unknown_keys,
    _relative_posix_path,
    _required_text,
    _safe_destination,
    _safe_existing_source,
    _sha256_text,
    _source_root,
)


SCHEMA_VERSION = 1
GROUPING_KINDS = frozenset({"single", "same_product_multiview", "variant_family"})
TAG_TYPES = frozenset(
    {
        "type",
        "style",
        "material",
        "color",
        "shape",
        "pattern",
        "function",
        "scenario",
        "audience",
        "keywords",
    }
)
FORMAL_PRODUCT_FIELDS = frozenset(
    {
        "keycode",
        "name",
        "name_zh",
        "name_en",
        "stage",
        "lifecycle_status",
        "public_token",
        "public_fields",
        "public_fields_json",
        "barcode",
        "price",
        "material",
    }
)

_TOP_LEVEL_KEYS = frozenset({"schema_version", "manifest_id", "items"})
_ITEM_KEYS = frozenset(
    {"source_item_id", "category", "grouping_kind", "tags", "assets"}
)
_ASSET_KEYS = frozenset(
    {
        "source_item_id",
        "asset_type",
        "original_name",
        "asset_role",
        "size_bytes",
        "sha256",
        "format",
        "source",
    }
)
_SOURCE_KEYS = frozenset({"kind", "path", "relative_path", "member", "member_path"})
_PROVENANCE_KEYS = frozenset({"value", "source", "confidence", "evidence"})
_FORMAT_ALIASES = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "image/jpeg": "JPEG",
    "png": "PNG",
    "image/png": "PNG",
    "webp": "WEBP",
    "image/webp": "WEBP",
    "gif": "GIF",
    "image/gif": "GIF",
    "bmp": "BMP",
    "image/bmp": "BMP",
    "tif": "TIFF",
    "tiff": "TIFF",
    "image/tiff": "TIFF",
}
_FORMAT_SUFFIX = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "GIF": ".gif",
    "BMP": ".bmp",
    "TIFF": ".tiff",
}

# Both names are exported so callers can distinguish the workflow without
# breaking code that already catches the product-material importer exception.
CandidateManifestImportError = ManifestImportError


@dataclass(frozen=True)
class _PreparedCandidateAsset:
    source_item_id: str
    source_kind: str
    source_ref: str
    source_path: str
    source_member: str
    original_name: str
    asset_role: str
    sort_order: int
    size_bytes: int
    sha256: str
    mimetype: str
    suffix: str
    width: int
    height: int
    content: bytes
    stored_relpath: str


@dataclass(frozen=True)
class _PreparedCandidateItem:
    source_item_id: str
    source_sha256: str
    content_hash: str
    category_id: int | None
    category_name: str
    category_source: str
    category_confidence: float | None
    category_evidence: tuple[str, ...]
    grouping_kind: str
    tags: tuple[dict[str, Any], ...]
    assets: tuple[_PreparedCandidateAsset, ...]


@dataclass(frozen=True)
class _PreparedCandidateManifest:
    manifest_id: str
    items: tuple[_PreparedCandidateItem, ...]
    asset_root: Path
    total_asset_bytes: int
    replay: bool
    report: dict[str, Any]


def compute_candidate_manifest_id(manifest: Mapping[str, Any]) -> str:
    """Return canonical SHA-256 after excluding top-level ``manifest_id``."""

    if not isinstance(manifest, Mapping):
        raise ManifestImportError("候选素材 Manifest 根节点必须是对象。")
    payload = copy.deepcopy(dict(manifest))
    payload.pop("manifest_id", None)
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


compute_manifest_id = compute_candidate_manifest_id


def _validated_document(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
) -> tuple[dict[str, Any], str]:
    document = _load_manifest(manifest)
    _reject_unknown_keys(document, _TOP_LEVEL_KEYS, "候选素材 Manifest")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise ManifestImportError("候选素材 Manifest schema_version 必须是 1。")
    manifest_id = _sha256_text(document.get("manifest_id"), label="manifest_id")
    if document.get("manifest_id") != manifest_id:
        raise ManifestImportError("manifest_id 必须使用小写十六进制。")
    if compute_candidate_manifest_id(document) != manifest_id:
        raise ManifestImportError("manifest_id 与排除自身后的 canonical SHA-256 不一致。")
    return document, manifest_id


@contextmanager
def _readonly_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    if db_path.is_symlink():
        raise ManifestImportError("产品资料库数据库不能是符号链接。")
    try:
        resolved = db_path.resolve(strict=True)
        if not resolved.is_file():
            raise ManifestImportError("产品资料库数据库必须是已存在文件。")
    except ManifestImportError:
        raise
    except OSError as exc:
        raise ManifestImportError("产品资料库数据库不存在或不可读。") from exc
    connection = sqlite3.connect(
        f"file:{quote(str(resolved), safe='/')}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
    finally:
        connection.close()


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _decode_string_list(value: object) -> list[str]:
    try:
        decoded = json.loads(str(value or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(decoded, list):
        return []
    return [str(item).strip() for item in decoded if isinstance(item, str) and item.strip()]


def _load_snapshot(db_path: Path) -> dict[str, Any]:
    try:
        with _readonly_connection(db_path) as connection:
            quick_rows = [str(row[0]) for row in connection.execute("PRAGMA quick_check")]
            if quick_rows != ["ok"]:
                raise ManifestImportError("产品资料库数据库 quick_check 未通过。")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise ManifestImportError("产品资料库数据库存在外键错误。")
            if not _table_exists(connection, "product_categories"):
                raise ManifestImportError("产品资料库尚未启用品类表。")
            categories = [
                dict(row)
                for row in connection.execute(
                    "SELECT id, name, aliases_json, is_active FROM product_categories ORDER BY id"
                )
            ]
            batches: list[dict[str, Any]] = []
            blobs: list[dict[str, Any]] = []
            candidates: list[dict[str, Any]] = []
            if _table_exists(connection, "candidate_import_batches"):
                batches = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT * FROM candidate_import_batches ORDER BY created_at, id"
                    )
                ]
            if _table_exists(connection, "candidate_blobs"):
                blobs = [
                    dict(row)
                    for row in connection.execute("SELECT * FROM candidate_blobs ORDER BY sha256")
                ]
            if _table_exists(connection, "candidate_items"):
                candidates = [
                    dict(row)
                    for row in connection.execute(
                        """
                        SELECT id, content_hash, grouping_kind, category_id,
                               category_source, category_confidence,
                               category_evidence_json, status
                        FROM candidate_items ORDER BY id
                        """
                    )
                ]
                for candidate in candidates:
                    candidate["category_evidence"] = _decode_string_list(
                        candidate.pop("category_evidence_json", "[]")
                    )
    except ManifestImportError:
        raise
    except sqlite3.Error as exc:
        raise ManifestImportError("候选素材库结构不兼容或无法读取。") from exc
    return {
        "integrity": {"quick_check": "ok", "foreign_key_violations": 0},
        "categories": categories,
        "batches": batches,
        "blobs": blobs,
        "candidates": candidates,
    }


def _category_lookup(
    snapshot: Mapping[str, Any],
) -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_id: dict[int, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for raw in snapshot["categories"]:
        category = dict(raw)
        if not bool(category.get("is_active")):
            continue
        category_id = int(category["id"])
        by_id[category_id] = category
        for value in [
            str(category.get("name") or ""),
            *_decode_string_list(category.get("aliases_json")),
        ]:
            normalized = value.strip().casefold()
            if normalized:
                by_name[normalized] = category
    return by_id, by_name


def _confidence(value: object, *, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ManifestImportError(f"{label}必须为 null 或 0 到 1 之间的数字。")
    normalized = float(value)
    if not math.isfinite(normalized) or normalized < 0 or normalized > 1:
        raise ManifestImportError(f"{label}必须为 null 或 0 到 1 之间的数字。")
    return normalized


def _evidence(value: object, *, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ManifestImportError(f"{label}必须是字符串数组。")
    if len(value) > 50:
        raise ManifestImportError(f"{label}最多包含 50 条证据。")
    result: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(value):
        text = _required_text(raw, label=f"{label}[{index}]", limit=500)
        folded = text.casefold()
        if folded in seen:
            raise ManifestImportError(f"{label}含大小写不敏感重复证据。")
        seen.add(folded)
        result.append(text)
    return tuple(result)


def _provenance(
    value: Mapping[str, Any], *, label: str
) -> tuple[str, str, float | None, tuple[str, ...]]:
    _reject_unknown_keys(value, _PROVENANCE_KEYS, label)
    missing = sorted(({"value", "source", "evidence"}) - set(value))
    if missing:
        raise ManifestImportError(f"{label}缺少 provenance 字段：{', '.join(missing)}")
    display = _required_text(value.get("value"), label=f"{label}.value", limit=240)
    source = _required_text(value.get("source"), label=f"{label}.source", limit=20).lower()
    if source not in {"ai", "import"}:
        raise ManifestImportError(f"{label}.source 只能是 ai 或 import；禁止伪造 manual。")
    confidence = _confidence(value.get("confidence"), label=f"{label}.confidence")
    evidence = _evidence(value.get("evidence"), label=f"{label}.evidence")
    if source == "ai" and not evidence:
        raise ManifestImportError(f"{label}的 AI 建议必须包含证据。")
    return display, source, confidence, evidence


def _resolve_category(
    raw: Mapping[str, Any],
    *,
    by_id: Mapping[int, dict[str, Any]],
    by_name: Mapping[str, dict[str, Any]],
    label: str,
) -> tuple[dict[str, Any] | None, str, float | None, tuple[str, ...]]:
    del by_id  # Schema v1 is portable by name and deliberately rejects local IDs.
    raw_category = raw.get("category")
    if raw_category is None:
        return None, "", None, ()
    if not isinstance(raw_category, Mapping):
        raise ManifestImportError(
            f"{label}.category 必须是 null 或含 value/source/confidence/evidence 的 provenance 对象。"
        )
    category_name, source, confidence, evidence = _provenance(
        raw_category, label=f"{label}.category"
    )
    category = by_name.get(category_name.casefold())
    if category is None:
        raise ManifestImportError(
            f"{label}指定的品类不存在或已停用；候选素材导入器不会自动建品类。"
        )
    return category, source, confidence, evidence


def _prepare_tags(value: object, *, label: str) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, Mapping):
        raise ManifestImportError(f"{label}必须是标签类型到 provenance 数组的对象。")
    unknown = sorted(set(value) - TAG_TYPES)
    if unknown:
        raise ManifestImportError(f"{label}包含未允许的标签类型：{', '.join(unknown)}")
    normalized: list[dict[str, Any]] = []
    total = 0
    for tag_type in sorted(value):
        raw_values = value[tag_type]
        if not isinstance(raw_values, list):
            raise ManifestImportError(f"{label}.{tag_type} 必须是 provenance 数组。")
        seen: set[str] = set()
        if len(raw_values) > 100:
            raise ManifestImportError(f"{label}.{tag_type} 最多包含 100 个标签。")
        for index, raw_value in enumerate(raw_values):
            item_label = f"{label}.{tag_type}[{index}]"
            if not isinstance(raw_value, Mapping):
                raise ManifestImportError(
                    f"{item_label}必须是含 value/source/confidence/evidence 的 provenance 对象。"
                )
            tag_value, source, confidence, evidence = _provenance(
                raw_value, label=item_label
            )
            folded = " ".join(tag_value.casefold().split())
            if folded in seen:
                raise ManifestImportError(f"{label}.{tag_type} 含大小写不敏感重复标签。")
            seen.add(folded)
            normalized.append(
                {
                    "tag_type": tag_type,
                    "tag_value": tag_value,
                    "source": source,
                    "confidence": confidence,
                    "evidence": list(evidence),
                    "decision": "accepted",
                }
            )
            total += 1
            if total > 500:
                raise ManifestImportError(f"{label}最多包含 500 个标签。")
    return tuple(normalized)


def _image_metadata(
    content: bytes,
    suffix: str,
    *,
    declared_format: object,
    label: str,
) -> tuple[str, str, int, int]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as image:
                width, height = image.size
                image_format = str(image.format or "").upper()
                if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                    raise ManifestImportError(f"{label}图片像素尺寸超过 40MP 安全限制。")
                if image_format not in IMAGE_FORMATS.get(suffix, set()):
                    raise ManifestImportError(f"{label}图片真实格式与来源文件后缀不一致。")
                if declared_format not in (None, ""):
                    declared = _required_text(
                        declared_format, label=f"{label}.format", limit=40
                    ).casefold()
                    expected = _FORMAT_ALIASES.get(declared)
                    if expected is None or expected != image_format:
                        raise ManifestImportError(f"{label}.format 与图片真实格式不一致。")
                image.verify()
    except ManifestImportError:
        raise
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        ValueError,
    ) as exc:
        raise ManifestImportError(f"{label}不是可验证的安全栅格图片。") from exc
    canonical_suffix = _FORMAT_SUFFIX.get(image_format)
    if canonical_suffix is None:
        raise ManifestImportError(f"{label}图片格式不在白名单中。")
    return image_format, canonical_suffix, int(width), int(height)


def _blob_relpath(sha256: str, suffix: str) -> str:
    return PurePosixPath(
        "candidate_pool", "blobs", sha256[:2], f"{sha256}{suffix}"
    ).as_posix()


def _prepare_asset(
    raw: object,
    *,
    label: str,
    source_root: Path,
    asset_root: Path,
    sort_order: int,
) -> _PreparedCandidateAsset:
    if not isinstance(raw, Mapping):
        raise ManifestImportError(f"{label}必须是对象。")
    _reject_unknown_keys(raw, _ASSET_KEYS, label)
    source_item_id = _required_text(
        raw.get("source_item_id"), label=f"{label}.source_item_id", limit=240
    )
    asset_type = _required_text(
        raw.get("asset_type", "image"), label=f"{label}.asset_type", limit=20
    ).lower()
    if asset_type != "image":
        raise ManifestImportError(f"{label}.asset_type 只能是 image。")
    size_bytes = _nonnegative_int(raw.get("size_bytes"), label=f"{label}.size_bytes")
    if size_bytes > MAX_ASSET_BYTES:
        raise ManifestImportError(f"{label}超过 128MB 限制。")
    expected_sha256 = _sha256_text(raw.get("sha256"), label=f"{label}.sha256")
    source = raw.get("source")
    if not isinstance(source, Mapping):
        raise ManifestImportError(f"{label}.source 必须是对象。")
    _reject_unknown_keys(source, _SOURCE_KEYS, f"{label}.source")
    kind = _required_text(
        source.get("kind"), label=f"{label}.source.kind", limit=30
    ).lower()
    if "path" in source and "relative_path" in source:
        raise ManifestImportError(f"{label}.source 不能同时指定 path 和 relative_path。")
    relative_path = _relative_posix_path(
        source.get("path", source.get("relative_path")), label=f"{label}.source.path"
    )
    source_path = _safe_existing_source(
        source_root, relative_path, label=f"{label}.source.path"
    )
    member_path = ""
    if kind in {"loose", "loose_file"}:
        if "member" in source or "member_path" in source:
            raise ManifestImportError(f"{label}的 loose source 不能指定 PPTX 成员。")
        suffix = source_path.suffix.casefold()
        content = _read_regular_file(source_path, size_limit=MAX_ASSET_BYTES, label=label)
        default_name = source_path.name
        normalized_kind = "loose"
        source_ref = relative_path
    elif kind == "pptx_member":
        if source_path.suffix.casefold() != ".pptx":
            raise ManifestImportError(f"{label}的 PPTX 来源必须使用 .pptx 后缀。")
        if "member" in source and "member_path" in source:
            raise ManifestImportError(
                f"{label}.source 不能同时指定 member 和 member_path。"
            )
        member_path = _relative_posix_path(
            source.get("member", source.get("member_path")),
            label=f"{label}.source.member",
            limit=1_000,
        )
        if not member_path.casefold().startswith("ppt/media/"):
            raise ManifestImportError(f"{label}只允许读取 ppt/media 下的媒体成员。")
        suffix = PurePosixPath(member_path).suffix.casefold()
        content = _read_pptx_member(source_path, member_path, label=label)
        default_name = PurePosixPath(member_path).name
        normalized_kind = "pptx_member"
        source_ref = f"{relative_path}#{member_path}"
    else:
        raise ManifestImportError(
            f"{label}.source.kind 只能是 loose 或 pptx_member。"
        )
    if suffix not in IMAGE_FORMATS:
        raise ManifestImportError(f"{label}图片来源后缀不在白名单中。")
    if len(content) != size_bytes:
        raise ManifestImportError(f"{label}的 size_bytes 与源文件不一致。")
    actual_sha256 = hashlib.sha256(content).hexdigest()
    if actual_sha256 != expected_sha256:
        raise ManifestImportError(f"{label}的 SHA-256 与源文件不一致。")
    _image_format, canonical_suffix, width, height = _image_metadata(
        content, suffix, declared_format=raw.get("format"), label=label
    )
    original_name = _optional_text(
        raw.get("original_name"), label=f"{label}.original_name", limit=255
    ) or default_name
    if "/" in original_name or "\\" in original_name or original_name in {".", ".."}:
        raise ManifestImportError(f"{label}.original_name 必须是单一文件名。")
    asset_role = _optional_text(
        raw.get("asset_role"), label=f"{label}.asset_role", limit=40
    ) or ("primary" if sort_order == 0 else "image")
    stored_relpath = _blob_relpath(actual_sha256, canonical_suffix)
    _safe_destination(asset_root, stored_relpath)
    return _PreparedCandidateAsset(
        source_item_id=source_item_id,
        source_kind=normalized_kind,
        source_ref=source_ref,
        source_path=relative_path,
        source_member=member_path,
        original_name=original_name,
        asset_role=asset_role,
        sort_order=sort_order,
        size_bytes=len(content),
        sha256=actual_sha256,
        mimetype=IMAGE_MIMETYPES[canonical_suffix],
        suffix=canonical_suffix,
        width=width,
        height=height,
        content=content,
        stored_relpath=stored_relpath,
    )


def _content_hash(assets: Sequence[_PreparedCandidateAsset]) -> str:
    """Hash the order-independent set of image digests for one material group."""

    digests = sorted({asset.sha256 for asset in assets})
    return hashlib.sha256(_canonical_bytes(digests)).hexdigest()


def _batch_summary(batch: Mapping[str, Any]) -> dict[str, Any]:
    value = batch.get("summary", batch.get("summary_json", {}))
    if isinstance(value, Mapping):
        return dict(value)
    try:
        decoded = json.loads(str(value or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return dict(decoded) if isinstance(decoded, Mapping) else {}


def _category_provenance_sha256(
    items: Sequence[_PreparedCandidateItem],
) -> str:
    payload = [
        {
            "category": item.category_name,
            "confidence": item.category_confidence,
            "evidence": list(item.category_evidence),
            "source": item.category_source,
            "source_item_id": item.source_item_id,
        }
        for item in sorted(items, key=lambda value: value.source_item_id.casefold())
    ]
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _manifest_batches(snapshot: Mapping[str, Any], manifest_id: str) -> list[dict[str, Any]]:
    return [
        dict(batch)
        for batch in snapshot["batches"]
        if str(batch.get("manifest_hash") or "").lower() == manifest_id
    ]


def _verify_existing_blob(asset_root: Path, asset: _PreparedCandidateAsset) -> None:
    destination = _safe_destination(asset_root, asset.stored_relpath)
    if destination.is_symlink() or not destination.is_file():
        raise ManifestImportError("候选素材既有 blob 文件缺失或不安全。")
    content = _read_regular_file(
        destination, size_limit=MAX_ASSET_BYTES, label="候选素材既有 blob"
    )
    if len(content) != asset.size_bytes or hashlib.sha256(content).hexdigest() != asset.sha256:
        raise ManifestImportError("候选素材既有 blob 文件内容冲突。")


def _replay_matches(
    prepared_items: Sequence[_PreparedCandidateItem],
    *,
    db_path: Path,
    manifest_id: str,
    snapshot: Mapping[str, Any],
    asset_root: Path,
) -> bool:
    batches = _manifest_batches(snapshot, manifest_id)
    live = [
        batch
        for batch in batches
        if str(batch.get("status") or "").lower() != "rolled_back"
    ]
    if len(live) > 1:
        raise ManifestImportError("同一 manifest_id 存在多个活动候选素材批次。")
    if not live:
        return False
    batch = live[0]
    status = str(batch.get("status") or "").lower()
    if status != "completed":
        return False
    summary = _batch_summary(batch)
    expected_hashes = sorted(item.content_hash for item in prepared_items)
    if (
        str(summary.get("manifest_id") or "") != manifest_id
        or int(summary.get("item_count") or -1) != len(prepared_items)
        or list(summary.get("content_hashes") or []) != expected_hashes
        or str(summary.get("category_provenance_sha256") or "")
        != _category_provenance_sha256(prepared_items)
    ):
        raise ManifestImportError("同一 manifest_id 的既有完成批次摘要与当前内容冲突。")
    try:
        validation = _store_module().validate_candidate_import_batch(
            db_path, batch["id"]
        )
    except Exception as exc:
        raise ManifestImportError(
            "同一 manifest_id 的既有完成批次未通过逐项零写重放校验。"
        ) from exc
    expected_assets = sum(len(item.assets) for item in prepared_items)
    expected_tags = sum(len(item.tags) for item in prepared_items)
    kind_counts = validation.get("kind_counts")
    if (
        str(validation.get("manifest_hash") or "") != manifest_id
        or not isinstance(kind_counts, Mapping)
        or int(kind_counts.get("candidate") or 0) != len(prepared_items)
        or int(kind_counts.get("blob") or 0) != expected_assets
        or int(kind_counts.get("asset") or 0) != expected_assets
        or int(kind_counts.get("source") or 0) != expected_assets
        or int(kind_counts.get("tag") or 0) != expected_tags
        or int(kind_counts.get("link") or 0) != 0
    ):
        raise ManifestImportError("同一 manifest_id 的逐项导入清单与当前 Manifest 不一致。")
    candidates_by_hash = {
        str(candidate.get("content_hash") or "").lower(): dict(candidate)
        for candidate in snapshot["candidates"]
    }
    if any(content_hash not in candidates_by_hash for content_hash in expected_hashes):
        raise ManifestImportError("同一 manifest_id 的既有候选素材记录缺失。")
    unique_assets = {asset.sha256: asset for item in prepared_items for asset in item.assets}
    blobs_by_sha = {
        str(blob.get("sha256") or "").lower(): dict(blob) for blob in snapshot["blobs"]
    }
    for sha256, asset in unique_assets.items():
        blob = blobs_by_sha.get(sha256)
        if blob is None:
            raise ManifestImportError("同一 manifest_id 的候选素材 blob 记录缺失。")
        if (
            str(blob.get("stored_relpath") or "") != asset.stored_relpath
            or int(blob.get("size_bytes") or -1) != asset.size_bytes
            or int(blob.get("width") or -1) != asset.width
            or int(blob.get("height") or -1) != asset.height
        ):
            raise ManifestImportError("同一 manifest_id 的候选素材 blob 元数据冲突。")
        _verify_existing_blob(asset_root, asset)
    return True


def _prepare_manifest(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str],
    source_root: str | os.PathLike[str],
    asset_root: str | os.PathLike[str],
    allow_recovery_orphans: bool = False,
) -> _PreparedCandidateManifest:
    document, manifest_id = _validated_document(manifest)
    trusted_source_root = _source_root(source_root)
    trusted_asset_root = _asset_root(asset_root, source_root=trusted_source_root)
    snapshot = _load_snapshot(Path(db_path))
    categories_by_id, categories_by_name = _category_lookup(snapshot)
    raw_items = document.get("items")
    if not isinstance(raw_items, list):
        raise ManifestImportError("候选素材 Manifest.items 必须是数组。")
    if not raw_items:
        raise ManifestImportError("候选素材 Manifest.items 不能为空。")
    if len(raw_items) > MAX_PRODUCTS:
        raise ManifestImportError("候选素材数量超过 10000 条限制。")
    source_item_ids: set[str] = set()
    asset_source_item_ids: set[str] = set()
    prepared_items: list[_PreparedCandidateItem] = []
    total_asset_bytes = 0
    total_assets = 0
    for item_index, raw_item in enumerate(raw_items):
        label = f"items[{item_index}]"
        if not isinstance(raw_item, Mapping):
            raise ManifestImportError(f"{label}必须是对象。")
        forbidden = sorted(set(raw_item) & FORMAL_PRODUCT_FIELDS)
        if forbidden:
            raise ManifestImportError(
                f"{label}不能包含正式产品字段：{', '.join(forbidden)}；候选素材不是产品。"
            )
        _reject_unknown_keys(raw_item, _ITEM_KEYS, label)
        missing = sorted(_ITEM_KEYS - set(raw_item))
        if missing:
            raise ManifestImportError(f"{label}缺少必填字段：{', '.join(missing)}")
        source_item_id = _required_text(
            raw_item.get("source_item_id"),
            label=f"{label}.source_item_id",
            limit=240,
        )
        folded_source_id = source_item_id.casefold()
        if folded_source_id in source_item_ids:
            raise ManifestImportError("候选素材 source_item_id 大小写不敏感重复。")
        source_item_ids.add(folded_source_id)
        grouping_kind = _required_text(
            raw_item.get("grouping_kind"),
            label=f"{label}.grouping_kind",
            limit=40,
        ).lower()
        if grouping_kind not in GROUPING_KINDS:
            raise ManifestImportError(
                f"{label}.grouping_kind 只能是 single/same_product_multiview/variant_family。"
            )
        category, category_source, category_confidence, category_evidence = _resolve_category(
            raw_item,
            by_id=categories_by_id,
            by_name=categories_by_name,
            label=label,
        )
        tags = _prepare_tags(raw_item.get("tags"), label=f"{label}.tags")
        raw_assets = raw_item.get("assets")
        if not isinstance(raw_assets, list):
            raise ManifestImportError(f"{label}.assets 必须是数组。")
        if not raw_assets:
            raise ManifestImportError(f"{label}.assets 至少需要一张图片。")
        if grouping_kind == "single" and len(raw_assets) != 1:
            raise ManifestImportError(f"{label}的 single 分组必须且只能包含一张图片。")
        if grouping_kind != "single" and len(raw_assets) < 2:
            raise ManifestImportError(f"{label}的多图分组至少需要两张图片。")
        prepared_assets: list[_PreparedCandidateAsset] = []
        item_shas: set[str] = set()
        for asset_index, raw_asset in enumerate(raw_assets):
            asset = _prepare_asset(
                raw_asset,
                label=f"{label}.assets[{asset_index}]",
                source_root=trusted_source_root,
                asset_root=trusted_asset_root,
                sort_order=asset_index,
            )
            folded_asset_id = asset.source_item_id.casefold()
            if folded_asset_id in asset_source_item_ids:
                raise ManifestImportError("附件 source_item_id 大小写不敏感重复。")
            asset_source_item_ids.add(folded_asset_id)
            if asset.sha256 in item_shas:
                raise ManifestImportError("同一候选素材组不能重复引用相同图片内容。")
            item_shas.add(asset.sha256)
            prepared_assets.append(asset)
            total_assets += 1
            total_asset_bytes += asset.size_bytes
            if total_assets > MAX_ASSETS:
                raise ManifestImportError("候选素材附件数量超过 20000 条限制。")
            if total_asset_bytes > MAX_TOTAL_ASSET_BYTES:
                raise ManifestImportError("候选素材附件总量超过 512MB 限制。")
        source_sha256 = hashlib.sha256(_canonical_bytes(raw_item)).hexdigest()
        prepared_tuple = tuple(prepared_assets)
        prepared_items.append(
            _PreparedCandidateItem(
                source_item_id=source_item_id,
                source_sha256=source_sha256,
                content_hash=_content_hash(prepared_tuple),
                category_id=(int(category["id"]) if category is not None else None),
                category_name=(str(category.get("name") or "") if category is not None else ""),
                category_source=category_source,
                category_confidence=category_confidence,
                category_evidence=category_evidence,
                grouping_kind=grouping_kind,
                tags=tags,
                assets=prepared_tuple,
            )
        )
    content_hashes = [item.content_hash for item in prepared_items]
    if len(set(content_hashes)) != len(content_hashes):
        raise ManifestImportError("Manifest 内多个候选素材组具有相同的图片 SHA 集合。")
    prepared_tuple = tuple(prepared_items)
    candidates_by_hash = {
        str(candidate.get("content_hash") or "").lower(): dict(candidate)
        for candidate in snapshot["candidates"]
    }
    for item in prepared_tuple:
        existing_candidate = candidates_by_hash.get(item.content_hash)
        if existing_candidate is None:
            continue
        if str(existing_candidate.get("status") or "") not in {
            "active",
            "promoted",
            "archived",
        }:
            raise ManifestImportError("既有相同内容的候选素材状态无效。")
        existing_category_id = existing_candidate.get("category_id")
        normalized_existing_category_id = (
            int(existing_category_id) if existing_category_id is not None else None
        )
        if normalized_existing_category_id != item.category_id:
            raise ManifestImportError("既有相同内容的候选素材品类与 Manifest 冲突。")
        if str(existing_candidate.get("grouping_kind") or "") != item.grouping_kind:
            raise ManifestImportError("既有相同内容的候选素材分组类型与 Manifest 冲突。")
        existing_confidence = existing_candidate.get("category_confidence")
        if (
            str(existing_candidate.get("category_source") or "") != item.category_source
            or (
                None if existing_confidence is None else float(existing_confidence)
            )
            != item.category_confidence
            or list(existing_candidate.get("category_evidence") or [])
            != list(item.category_evidence)
        ):
            raise ManifestImportError("既有相同内容的候选素材分类来源与 Manifest 冲突。")
    replay = _replay_matches(
        prepared_tuple,
        db_path=Path(db_path),
        manifest_id=manifest_id,
        snapshot=snapshot,
        asset_root=trusted_asset_root,
    )
    unique_assets = {
        asset.sha256: asset for item in prepared_tuple for asset in item.assets
    }
    blobs_by_sha = {
        str(blob.get("sha256") or "").lower(): dict(blob) for blob in snapshot["blobs"]
    }
    recovery_batch_exists = any(
        str(batch.get("status") or "").lower()
        in {"started", "processing", "failed", "rolled_back"}
        for batch in _manifest_batches(snapshot, manifest_id)
    )
    existing_blob_count = 0
    for sha256, asset in unique_assets.items():
        destination = _safe_destination(trusted_asset_root, asset.stored_relpath)
        database_blob = blobs_by_sha.get(sha256)
        if database_blob is not None:
            if str(database_blob.get("stored_relpath") or "") != asset.stored_relpath:
                raise ManifestImportError("既有候选素材 blob 的内容寻址路径冲突。")
            _verify_existing_blob(trusted_asset_root, asset)
            existing_blob_count += 1
        elif destination.exists() or destination.is_symlink():
            if not allow_recovery_orphans or not recovery_batch_exists:
                raise ManifestImportError("候选素材确定性 blob 目标已存在但数据库没有对应记录。")
            # A crash may occur after the exclusive file create and before the
            # per-item database transaction.  Only a same-manifest recovery is
            # allowed to adopt that exact, hash-verified orphan.
            _verify_existing_blob(trusted_asset_root, asset)
    tag_count = sum(len(item.tags) for item in prepared_tuple)
    tag_source_counts: dict[str, int] = {"ai": 0, "import": 0}
    category_source_counts: dict[str, int] = {"ai": 0, "import": 0, "unclassified": 0}
    for item in prepared_tuple:
        category_source_counts[item.category_source or "unclassified"] += 1
        for tag in item.tags:
            tag_source_counts[str(tag["source"])] += 1
    status = "idempotent_replay" if replay else "ready"
    writes_planned = 0 if replay else (
        1
        + len(prepared_tuple)
        + len(unique_assets) - existing_blob_count
        + total_assets
        + total_assets
        + tag_count
    )
    report = {
        "schema_version": SCHEMA_VERSION,
        "manifest_id": manifest_id,
        "status": status,
        "replay": replay,
        "item_count": len(prepared_tuple),
        "asset_count": total_assets,
        "unique_blob_count": len(unique_assets),
        "existing_blob_count": existing_blob_count,
        "tag_count": tag_count,
        "total_asset_bytes": total_asset_bytes,
        "content_hashes": sorted(content_hashes),
        "category_provenance_sha256": _category_provenance_sha256(prepared_tuple),
        "category_source_counts": category_source_counts,
        "tag_source_counts": tag_source_counts,
        "database_integrity": snapshot["integrity"],
        "writes_planned": writes_planned,
    }
    return _PreparedCandidateManifest(
        manifest_id=manifest_id,
        items=prepared_tuple,
        asset_root=trusted_asset_root,
        total_asset_bytes=total_asset_bytes,
        replay=replay,
        report=report,
    )


def preflight_candidate_manifest(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str],
    source_root: str | os.PathLike[str],
    asset_root: str | os.PathLike[str],
) -> dict[str, Any]:
    """Fully validate a candidate manifest without any database/file writes."""

    return copy.deepcopy(
        _prepare_manifest(
            manifest,
            db_path=db_path,
            source_root=source_root,
            asset_root=asset_root,
        ).report
    )


# Explicit alias for callers that use the longer pool-oriented name.
preflight_candidate_pool_manifest = preflight_candidate_manifest


@contextmanager
def _candidate_import_lock(asset_root: Path) -> Iterator[None]:
    lock_relpath = PurePosixPath(".candidate-manifest-locks", "import-v1.lock").as_posix()
    lock_path = _ensure_destination_parent(asset_root, lock_relpath)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ManifestImportError("候选素材导入锁不是普通文件。")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _materialize_blob(asset_root: Path, asset: _PreparedCandidateAsset) -> bool:
    """Create one content-addressed blob; return whether this call created it."""

    destination = _safe_destination(asset_root, asset.stored_relpath)
    if destination.exists() or destination.is_symlink():
        _verify_existing_blob(asset_root, asset)
        return False
    destination = _ensure_destination_parent(asset_root, asset.stored_relpath)
    temporary: Path | None = None
    placeholder_created = False
    content_replaced = False
    try:
        import tempfile

        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".candidate-blob-", dir=destination.parent
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as file_object:
            file_object.write(asset.content)
            file_object.flush()
            os.fsync(file_object.fileno())
        placeholder = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(placeholder)
        placeholder_created = True
        os.replace(temporary, destination)
        temporary = None
        content_replaced = True
        directory_descriptor = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
        _verify_existing_blob(asset_root, asset)
    except BaseException:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        # Once content has been atomically installed, never unlink it as an
        # online compensation step: another writer could have linked the same
        # content-addressed path after our last database observation.  A same-
        # manifest retry may adopt the exact hash-verified orphan.
        if placeholder_created and not content_replaced:
            try:
                destination.unlink()
            except OSError:
                pass
        raise
    return True


def _store_module():
    # Delayed import keeps read-only preflight usable while an older release has
    # not yet installed the additive candidate store module.
    from portal_tools.product_library import candidate_store

    return candidate_store


def _blob_payload(asset: _PreparedCandidateAsset) -> dict[str, Any]:
    return {
        "sha256": asset.sha256,
        "stored_relpath": asset.stored_relpath,
        "mimetype": asset.mimetype,
        "size_bytes": asset.size_bytes,
        "width": asset.width,
        "height": asset.height,
        "original_name": asset.original_name,
        "asset_role": asset.asset_role,
        "sort_order": asset.sort_order,
    }


def _source_payload(asset: _PreparedCandidateAsset) -> dict[str, Any]:
    return {
        "source_type": asset.source_kind,
        "source_ref": asset.source_ref,
        "original_name": asset.original_name,
        "metadata": {
            "source_item_id": asset.source_item_id,
            "path": asset.source_path,
            "member": asset.source_member,
            "sha256": asset.sha256,
        },
    }


def import_candidate_manifest(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str],
    source_root: str | os.PathLike[str],
    asset_root: str | os.PathLike[str],
    dry_run: bool = False,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Preflight and create-only import one complete candidate manifest.

    All source bytes are prepared before the first lock, schema, batch, file or
    candidate write.  After obtaining the process lock, the complete preflight
    is repeated to close the ordinary source-file TOCTOU window.
    """

    initial = _prepare_manifest(
        manifest,
        db_path=db_path,
        source_root=source_root,
        asset_root=asset_root,
        allow_recovery_orphans=True,
    )
    if dry_run:
        return {**copy.deepcopy(initial.report), "dry_run": True}
    database_path = Path(db_path)
    with _candidate_import_lock(initial.asset_root):
        store = _store_module()
        store.ensure_candidate_store(database_path)
        prepared = _prepare_manifest(
            manifest,
            db_path=database_path,
            source_root=source_root,
            asset_root=initial.asset_root,
            allow_recovery_orphans=True,
        )
        if prepared.replay:
            return {**copy.deepcopy(prepared.report), "dry_run": False}

        existing_batch = store.get_candidate_import_batch_by_manifest(
            database_path, prepared.manifest_id
        )
        recovered_batch_ids: list[str] = []
        restarted_batch: dict[str, Any] | None = None
        if existing_batch is not None:
            status = str(existing_batch.get("status") or "").lower()
            if status not in {"completed", "rolled_back"}:
                rollback_result = store.rollback_candidate_import_batch(
                    database_path, existing_batch["id"]
                )
                if str(rollback_result.get("status") or "") != "rolled_back":
                    raise ManifestImportError(
                        "同一 manifest_id 的未完成批次无法安全全量回滚。"
                    )
                recovered_batch_ids.append(str(existing_batch["id"]))
                status = "rolled_back"
            if status == "rolled_back":
                restarted_batch = store.restart_candidate_import_batch(
                    database_path,
                    existing_batch["id"],
                    summary=prepared.report,
                )

        # Recovery may have removed candidate/blob rows.  Rebuild the entire
        # source-byte plan and database view before creating the retry batch.
        prepared = _prepare_manifest(
            manifest,
            db_path=database_path,
            source_root=source_root,
            asset_root=initial.asset_root,
            allow_recovery_orphans=True,
        )
        if prepared.replay:
            return {
                **copy.deepcopy(prepared.report),
                "dry_run": False,
                "recovered_batch_ids": recovered_batch_ids,
            }

        idempotency_key = f"candidate-manifest-v1:{prepared.manifest_id}"
        batch = restarted_batch
        if batch is None:
            batch = store.create_candidate_import_batch(
                database_path,
                idempotency_key=idempotency_key,
                manifest_hash=prepared.manifest_id,
                source_name="candidate-manifest-v1.json",
                created_by_user_id=user_id,
            )
        batch_id = str(batch["id"])
        store.update_candidate_import_batch(
            database_path,
            batch_id,
            status="processing",
            summary=prepared.report,
        )
        unique_assets = {
            asset.sha256: asset for item in prepared.items for asset in item.assets
        }
        created_relpaths: set[str] = set()
        created_candidate_ids: list[str] = []
        reused_candidate_ids: list[str] = []
        try:
            for item in prepared.items:
                for asset in item.assets:
                    if _materialize_blob(prepared.asset_root, asset):
                        created_relpaths.add(asset.stored_relpath)
                result = store.create_candidate_for_import(
                    database_path,
                    import_batch_id=batch_id,
                    source_item_id=item.source_item_id,
                    content_hash=item.content_hash,
                    blobs=[_blob_payload(asset) for asset in item.assets],
                    sources=[_source_payload(asset) for asset in item.assets],
                    tags=[dict(tag) for tag in item.tags],
                    category_id=item.category_id,
                    grouping_kind=item.grouping_kind,
                    category_source=item.category_source,
                    category_confidence=item.category_confidence,
                    category_evidence=list(item.category_evidence),
                    created_by_user_id=user_id,
                )
                candidate = result.get("candidate", result)
                candidate_id = str(candidate["id"])
                created_counts = result.get("created")
                candidate_was_created = (
                    int(created_counts.get("candidate") or 0) > 0
                    if isinstance(created_counts, Mapping)
                    else not bool(candidate.get("reused", False))
                )
                if not candidate_was_created:
                    reused_candidate_ids.append(candidate_id)
                else:
                    created_candidate_ids.append(candidate_id)
            completed_summary = {
                **prepared.report,
                "status": "completed",
                "created_candidate_count": len(created_candidate_ids),
                "reused_candidate_count": len(reused_candidate_ids),
                "created_blob_file_count": len(created_relpaths),
            }
            store.update_candidate_import_batch(
                database_path,
                batch_id,
                status="completed",
                summary=completed_summary,
            )
            integrity = _load_snapshot(database_path)["integrity"]
            return {
                **completed_summary,
                "batch_id": batch_id,
                "candidate_ids": created_candidate_ids + reused_candidate_ids,
                "created_candidate_ids": created_candidate_ids,
                "reused_candidate_ids": reused_candidate_ids,
                "database_integrity": integrity,
                "dry_run": False,
                "recovered_batch_ids": recovered_batch_ids,
            }
        except BaseException as original_error:
            try:
                store.update_candidate_import_batch(
                    database_path,
                    batch_id,
                    status="failed",
                    summary=prepared.report,
                    error_message=str(original_error)[:1000],
                )
            except BaseException:
                pass
            rollback_error: BaseException | None = None
            rollback_result: dict[str, Any] | None = None
            try:
                rollback_result = store.rollback_candidate_import_batch(
                    database_path, batch_id
                )
            except BaseException as exc:
                rollback_error = exc
            if (
                rollback_error is not None
                or rollback_result is None
                or str(rollback_result.get("status") or "") != "rolled_back"
            ):
                raise ManifestImportError(
                    "候选素材导入失败且未能证明全量补偿；已保留现场，禁止自动重试。"
                ) from original_error
            raise


import_candidate_pool_manifest = import_candidate_manifest


def rollback_candidate_batch(
    db_path: str | os.PathLike[str],
    batch_id: str,
) -> dict[str, Any]:
    """Conservatively roll back database records for one candidate batch.

    Blob files are deliberately not guessed from arbitrary batch input here.
    The store only removes unreferenced blob rows and reports partial rollback
    when any row cannot be proven owned by the batch.  File garbage collection
    remains a separate, hash-audited maintenance operation.
    """

    store = _store_module()
    result = store.rollback_candidate_import_batch(Path(db_path), batch_id)
    if str(result.get("status") or "") not in {"rolled_back", "rollback_partial"}:
        raise ManifestImportError("候选素材批次回滚返回未知状态。")
    return dict(result)


rollback_candidate_import_batch = rollback_candidate_batch
