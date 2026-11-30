#!/usr/bin/env python3
"""Build deterministic private contact sheets from a trusted image manifest.

The default input is JSON Lines with these fields::

    entity_kind, entity_id, asset_id, review_path, actual_sha256

Schema-v4 snapshot JSON is supported without rewriting provenance by passing::

    --input-array-key image_manifest \
    --path-field stored_relpath \
    --sha-field content_sha256

``summer28-image-freeze-v1`` JSONL is detected automatically.  Its
``candidate`` entity kind is normalized to ``candidate_item`` and its
``actual.sha256`` field is used as the content digest.  Conflicting or mixed
input schemas are rejected rather than guessed.

Every source image is opened below ``--asset-root`` without following symbolic
links and hashed from its exact bytes.  By default identical content is
rendered once while the output manifest retains every linked asset;
``--include-duplicates`` requests one tile per asset.  The script does not
inspect product semantics and never writes to a source path.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import warnings
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError
except ImportError:  # pragma: no cover - production dependency guard
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    UnidentifiedImageError = OSError  # type: ignore[assignment,misc]


SCHEMA_VERSION = 1
SHEET_COLUMNS = 6
SHEET_ROWS = 5
ASSETS_PER_SHEET = SHEET_COLUMNS * SHEET_ROWS
CELL_WIDTH = 400
CELL_HEIGHT = 320
LABEL_HEIGHT = 102
CELL_PADDING = 10
SHEET_WIDTH = SHEET_COLUMNS * CELL_WIDTH
SHEET_HEIGHT = SHEET_ROWS * CELL_HEIGHT
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_ROWS = 100_000
MAX_IMAGE_BYTES = 256 * 1024 * 1024
MAX_IMAGE_PIXELS = 100_000_000
HASH_CHUNK_BYTES = 1024 * 1024

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_ENTITY_KINDS = {"product", "candidate_item"}


class ContactSheetBuildError(ValueError):
    """Fail-closed validation error for a contact-sheet build."""


@dataclass(frozen=True)
class FieldMapping:
    entity_kind: str = "entity_kind"
    entity_id: str = "entity_id"
    asset_id: str = "asset_id"
    review_path: str = "review_path"
    actual_sha256: str = "actual_sha256"
    asset_key: str = "asset_key"


@dataclass(frozen=True)
class AssetRecord:
    asset_key: str
    entity_kind: str
    entity_id: str
    asset_id: str
    manifest_path: str
    review_path: str
    actual_sha256: str
    header_parse_status: str
    safety_flag: str


@dataclass(frozen=True)
class TileRecord:
    primary: AssetRecord
    linked_assets: tuple[AssetRecord, ...]


@dataclass(frozen=True)
class SafeThumbnail:
    review_path: str
    actual_sha256: str


_INPUT_SCHEMAS = {"auto", "legacy-jsonl", "v4", "summer28-image-freeze-v1"}
_LEGACY_MAPPING = FieldMapping()
_V4_MAPPING = FieldMapping(
    review_path="stored_relpath", actual_sha256="content_sha256"
)
_FREEZE_MAPPING = FieldMapping(
    review_path="stored_relpath", actual_sha256="actual.sha256"
)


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


def _read_regular_bytes(path: Path, *, label: str, max_bytes: int) -> bytes:
    try:
        before = path.lstat()
    except FileNotFoundError as exc:
        raise ContactSheetBuildError(f"{label}不存在：{path}") from exc
    if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise ContactSheetBuildError(f"{label}必须是非符号链接普通文件。")
    if before.st_size > max_bytes:
        raise ContactSheetBuildError(f"{label}超过大小限制。")

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ContactSheetBuildError(f"{label}无法安全打开。") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or _stat_identity(before) != _stat_identity(opened)
        ):
            raise ContactSheetBuildError(f"{label}读取前发生变化。")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(HASH_CHUNK_BYTES, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise ContactSheetBuildError(f"{label}超过大小限制。")
        after = os.fstat(descriptor)
        if _stat_identity(opened) != _stat_identity(after) or total != opened.st_size:
            raise ContactSheetBuildError(f"{label}读取时发生变化。")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _lookup(value: Mapping[str, object], dotted_name: str, *, required: bool) -> object:
    if not dotted_name:
        if required:
            raise ContactSheetBuildError("字段映射不能为空。")
        return None
    current: object = value
    for part in dotted_name.split("."):
        if not part or not isinstance(current, Mapping) or part not in current:
            if required:
                raise ContactSheetBuildError(f"输入记录缺少字段：{dotted_name}")
            return None
        current = current[part]
    return current


def _load_raw_rows(payload: bytes, *, input_array_key: str | None) -> list[Mapping[str, object]]:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContactSheetBuildError("image manifest 必须是 UTF-8。") from exc

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ContactSheetBuildError(f"image manifest JSON 字段重复：{key}")
            result[key] = value
        return result

    raw_rows: object
    if input_array_key:
        try:
            document = json.loads(text, object_pairs_hook=reject_duplicate_keys)
        except json.JSONDecodeError as exc:
            raise ContactSheetBuildError("image manifest 不是有效 JSON。") from exc
        if not isinstance(document, Mapping):
            raise ContactSheetBuildError("数组模式要求顶层 JSON 对象。")
        raw_rows = _lookup(document, input_array_key, required=True)
        if not isinstance(raw_rows, Sequence) or isinstance(
            raw_rows, (str, bytes, bytearray)
        ):
            raise ContactSheetBuildError(f"{input_array_key} 必须是数组。")
    else:
        parsed: list[object] = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                parsed.append(
                    json.loads(line, object_pairs_hook=reject_duplicate_keys)
                )
            except json.JSONDecodeError as exc:
                raise ContactSheetBuildError(
                    f"image manifest 第 {line_number} 行不是有效 JSON。"
                ) from exc
        raw_rows = parsed

    rows = list(raw_rows)
    if not rows:
        raise ContactSheetBuildError("image manifest 不能为空。")
    if len(rows) > MAX_MANIFEST_ROWS:
        raise ContactSheetBuildError("image manifest 记录数超过限制。")
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ContactSheetBuildError(f"image manifest 第 {index + 1} 条必须是对象。")
    return rows  # type: ignore[return-value]


def _identifier(value: object, *, field: str) -> str:
    if isinstance(value, bool):
        raise ContactSheetBuildError(f"{field} 无效。")
    normalized = str(value or "").strip()
    if not _IDENTIFIER_RE.fullmatch(normalized):
        raise ContactSheetBuildError(f"{field} 必须是 1 到 64 位安全标识符。")
    return normalized


def _relative_review_path(value: object) -> str:
    if not isinstance(value, str):
        raise ContactSheetBuildError("review_path 必须是相对 POSIX 路径。")
    raw = value
    pure = PurePosixPath(raw)
    if (
        not raw
        or len(raw) > 1_024
        or "\x00" in raw
        or "\\" in raw
        or pure.is_absolute()
        or raw != pure.as_posix()
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise ContactSheetBuildError(f"review_path 越界或不规范：{raw!r}")
    return raw


def _sha256(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise ContactSheetBuildError("actual_sha256 必须是 64 位 SHA-256。")
    return normalized


def _row_input_schema(row: Mapping[str, object], *, index: int) -> str:
    marker = row.get("schema_version")
    has_freeze_actual = "actual" in row
    has_legacy = "review_path" in row or "actual_sha256" in row
    has_v4_digest = "content_sha256" in row

    if marker == "summer28-image-freeze-v1" or has_freeze_actual:
        if marker != "summer28-image-freeze-v1":
            raise ContactSheetBuildError(
                f"第 {index + 1} 条 actual 字段缺少 summer28-image-freeze-v1 标记。"
            )
        if has_legacy or has_v4_digest:
            raise ContactSheetBuildError(
                f"第 {index + 1} 条同时包含 freeze 与其他 SHA/路径字段，"
                "schema 有歧义。"
            )
        actual = row.get("actual")
        if not isinstance(actual, Mapping):
            raise ContactSheetBuildError(f"第 {index + 1} 条 actual 必须是对象。")
        if "sha256" not in actual or "header_parse_status" not in actual:
            raise ContactSheetBuildError(
                f"第 {index + 1} 条 freeze actual 字段不完整。"
            )
        if "stored_relpath" not in row:
            raise ContactSheetBuildError(
                f"第 {index + 1} 条 freeze 缺少 stored_relpath。"
            )
        return "summer28-image-freeze-v1"

    if has_legacy:
        if "review_path" not in row or "actual_sha256" not in row:
            raise ContactSheetBuildError(f"第 {index + 1} 条 legacy 字段不完整。")
        if "stored_relpath" in row or has_v4_digest:
            raise ContactSheetBuildError(
                f"第 {index + 1} 条同时包含 legacy 与 v4 字段，schema 有歧义。"
            )
        return "legacy-jsonl"

    if has_v4_digest or "stored_relpath" in row:
        if not has_v4_digest or "stored_relpath" not in row:
            raise ContactSheetBuildError(f"第 {index + 1} 条 v4 字段不完整。")
        return "v4"
    raise ContactSheetBuildError(f"第 {index + 1} 条无法识别输入 schema。")


def _resolve_input_schema(
    rows: Sequence[Mapping[str, object]],
    *,
    requested_schema: str,
    supplied_mapping: FieldMapping | None,
) -> tuple[str, FieldMapping]:
    if requested_schema not in _INPUT_SCHEMAS:
        raise ContactSheetBuildError(f"不支持 input schema：{requested_schema}")
    detected = {_row_input_schema(row, index=index) for index, row in enumerate(rows)}
    if len(detected) != 1:
        raise ContactSheetBuildError("image manifest 混用了多个输入 schema。")
    detected_schema = next(iter(detected))
    if requested_schema != "auto" and requested_schema != detected_schema:
        raise ContactSheetBuildError(
            f"声明 input schema={requested_schema}，实际为 {detected_schema}。"
        )
    expected_mapping = {
        "legacy-jsonl": _LEGACY_MAPPING,
        "v4": _V4_MAPPING,
        "summer28-image-freeze-v1": _FREEZE_MAPPING,
    }[detected_schema]
    if supplied_mapping is not None and supplied_mapping != expected_mapping:
        raise ContactSheetBuildError(
            f"字段映射与识别出的 {detected_schema} schema 冲突。"
        )
    return detected_schema, expected_mapping


def _normalize_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    mapping: FieldMapping,
    input_schema: str,
    allow_manifest_unreadable: bool,
) -> list[AssetRecord]:
    normalized: list[AssetRecord] = []
    identities: set[tuple[str, str, str]] = set()
    asset_keys: set[str] = set()
    for index, row in enumerate(rows):
        raw_entity_kind = _identifier(
            _lookup(row, mapping.entity_kind, required=True),
            field=f"第 {index + 1} 条 entity_kind",
        )
        entity_kind = (
            "candidate_item"
            if input_schema == "summer28-image-freeze-v1"
            and raw_entity_kind == "candidate"
            else raw_entity_kind
        )
        if (
            input_schema == "summer28-image-freeze-v1"
            and raw_entity_kind not in {"candidate", "product"}
        ):
            raise ContactSheetBuildError(
                f"第 {index + 1} 条 freeze entity_kind 只允许 candidate 或 product。"
            )
        if entity_kind not in _ENTITY_KINDS:
            raise ContactSheetBuildError(
                f"第 {index + 1} 条 entity_kind 只允许 product 或 candidate_item。"
            )
        entity_id = _identifier(
            _lookup(row, mapping.entity_id, required=True),
            field=f"第 {index + 1} 条 entity_id",
        )
        asset_id = _identifier(
            _lookup(row, mapping.asset_id, required=True),
            field=f"第 {index + 1} 条 asset_id",
        )
        identity = (entity_kind, entity_id, asset_id)
        constructed_key = ":".join(identity)
        supplied_key = _lookup(row, mapping.asset_key, required=False)
        if supplied_key is not None:
            asset_key = str(supplied_key).strip()
            if asset_key != constructed_key:
                raise ContactSheetBuildError(
                    f"第 {index + 1} 条 asset_key 与实体/图片 ID 不一致。"
                )
        else:
            asset_key = constructed_key
        if identity in identities or asset_key in asset_keys:
            raise ContactSheetBuildError(f"重复 asset：{asset_key}")
        identities.add(identity)
        asset_keys.add(asset_key)
        header_parse_status = "unspecified"
        safety_flag = ""
        if input_schema == "summer28-image-freeze-v1":
            header_parse_status = str(
                _lookup(row, "actual.header_parse_status", required=True) or ""
            )
            if header_parse_status not in {"ok", "unreadable"}:
                raise ContactSheetBuildError(
                    f"第 {index + 1} 条 actual.header_parse_status 无效。"
                )
            if header_parse_status == "unreadable" and not allow_manifest_unreadable:
                raise ContactSheetBuildError(
                    "freeze manifest 含 unreadable 图片；仅可显式传入 "
                    "--allow-manifest-unreadable 生成不可审阅占位 tile。"
                )
            safety_flag = str(_lookup(row, "actual.safety_flag", required=True) or "")
            if safety_flag not in {
                "",
                "decompression_bomb_warning",
                "decompression_bomb_error",
            }:
                raise ContactSheetBuildError(
                    f"第 {index + 1} 条 actual.safety_flag 无效。"
                )
            if header_parse_status == "unreadable" and safety_flag:
                raise ContactSheetBuildError(
                    f"第 {index + 1} 条 unreadable 与 safety_flag 语义冲突。"
                )
        elif input_schema == "v4":
            file_status = str(row.get("file_status") or "")
            if file_status != "available":
                raise ContactSheetBuildError(
                    f"第 {index + 1} 条 v4 file_status 必须是 available。"
                )
            header_parse_status = "available"

        normalized_path = _relative_review_path(
            _lookup(row, mapping.review_path, required=True)
        )
        normalized.append(
            AssetRecord(
                asset_key=asset_key,
                entity_kind=entity_kind,
                entity_id=entity_id,
                asset_id=asset_id,
                manifest_path=normalized_path,
                review_path=normalized_path,
                actual_sha256=_sha256(
                    _lookup(row, mapping.actual_sha256, required=True)
                ),
                header_parse_status=header_parse_status,
                safety_flag=safety_flag,
            )
        )
    normalized.sort(key=lambda row: row.asset_key)
    return normalized


def _tile_records(
    assets: Sequence[AssetRecord], *, include_duplicates: bool
) -> list[TileRecord]:
    if include_duplicates:
        return [TileRecord(primary=asset, linked_assets=(asset,)) for asset in assets]
    by_digest: dict[str, list[AssetRecord]] = {}
    for asset in assets:
        by_digest.setdefault(asset.actual_sha256, []).append(asset)
    tiles: list[TileRecord] = []
    for linked_assets in by_digest.values():
        statuses = {
            (asset.header_parse_status, asset.safety_flag) for asset in linked_assets
        }
        if len(statuses) != 1:
            raise ContactSheetBuildError(
                "相同 content_sha256 的 header_parse_status/safety_flag 不一致。"
            )
        tiles.append(
            TileRecord(primary=linked_assets[0], linked_assets=tuple(linked_assets))
        )
    tiles.sort(key=lambda tile: tile.primary.asset_key)
    return tiles


def _load_path_map(path: Path, assets: Sequence[AssetRecord]) -> dict[str, str]:
    payload = _read_regular_bytes(path, label="path map", max_bytes=MAX_MANIFEST_BYTES)

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ContactSheetBuildError(f"path map 重复 asset_key：{key}")
            result[key] = value
        return result

    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except UnicodeDecodeError as exc:
        raise ContactSheetBuildError("path map 必须是 UTF-8 JSON。") from exc
    except json.JSONDecodeError as exc:
        raise ContactSheetBuildError("path map 不是有效 JSON。") from exc
    if not isinstance(value, Mapping):
        raise ContactSheetBuildError(
            "path map 必须是 asset_key 到相对路径的 JSON 对象。"
        )
    expected = {asset.asset_key for asset in assets}
    actual = set(value)
    if actual != expected:
        missing = len(expected - actual)
        extra = len(actual - expected)
        raise ContactSheetBuildError(
            f"path map 必须精确覆盖全部 asset；missing={missing}, extra={extra}。"
        )
    return {key: _relative_review_path(value[key]) for key in sorted(value)}


def _load_safe_thumbnail_map(
    path: Path, assets: Sequence[AssetRecord]
) -> dict[str, SafeThumbnail]:
    payload = _read_regular_bytes(
        path, label="safe thumbnail map", max_bytes=MAX_MANIFEST_BYTES
    )

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ContactSheetBuildError(
                    f"safe thumbnail map 重复字段或 asset_key：{key}"
                )
            result[key] = value
        return result

    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except UnicodeDecodeError as exc:
        raise ContactSheetBuildError("safe thumbnail map 必须是 UTF-8 JSON。") from exc
    except json.JSONDecodeError as exc:
        raise ContactSheetBuildError("safe thumbnail map 不是有效 JSON。") from exc
    if not isinstance(value, Mapping):
        raise ContactSheetBuildError("safe thumbnail map 必须是 JSON 对象。")
    expected = {asset.asset_key for asset in assets if asset.safety_flag}
    actual = set(value)
    if actual != expected:
        raise ContactSheetBuildError(
            "safe thumbnail map 必须精确覆盖全部 safety_flag asset；"
            f"missing={len(expected - actual)}, extra={len(actual - expected)}。"
        )
    result: dict[str, SafeThumbnail] = {}
    for asset_key in sorted(expected):
        raw = value[asset_key]
        if not isinstance(raw, Mapping) or set(raw) != {
            "thumbnail_relpath",
            "thumbnail_sha256",
        }:
            raise ContactSheetBuildError(
                "safe thumbnail map 每项必须仅含 thumbnail_relpath/thumbnail_sha256。"
            )
        result[asset_key] = SafeThumbnail(
            review_path=_relative_review_path(raw["thumbnail_relpath"]),
            actual_sha256=_sha256(raw["thumbnail_sha256"]),
        )
    return result


def _open_asset_root(asset_root: Path) -> int:
    try:
        before = asset_root.lstat()
    except FileNotFoundError as exc:
        raise ContactSheetBuildError("asset root 不存在。") from exc
    if not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise ContactSheetBuildError("asset root 必须是非符号链接目录。")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(asset_root, flags)
    except OSError as exc:
        raise ContactSheetBuildError("asset root 无法安全打开。") from exc
    opened = os.fstat(descriptor)
    if not stat.S_ISDIR(opened.st_mode) or _stat_identity(before) != _stat_identity(opened):
        os.close(descriptor)
        raise ContactSheetBuildError("asset root 打开时发生变化。")
    return descriptor


def _read_asset_bytes(root_descriptor: int, relative_path: str) -> bytes:
    parts = PurePosixPath(relative_path).parts
    directory_descriptor = os.dup(root_descriptor)
    file_descriptor = -1
    directory_flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    file_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        for part in parts[:-1]:
            try:
                next_descriptor = os.open(part, directory_flags, dir_fd=directory_descriptor)
            except OSError as exc:
                raise ContactSheetBuildError(
                    f"review_path 包含符号链接或不安全目录：{relative_path}"
                ) from exc
            metadata = os.fstat(next_descriptor)
            if not stat.S_ISDIR(metadata.st_mode):
                os.close(next_descriptor)
                raise ContactSheetBuildError(f"review_path 目录无效：{relative_path}")
            os.close(directory_descriptor)
            directory_descriptor = next_descriptor

        try:
            before = os.stat(parts[-1], dir_fd=directory_descriptor, follow_symlinks=False)
        except OSError as exc:
            raise ContactSheetBuildError(f"review_path 不存在：{relative_path}") from exc
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
            raise ContactSheetBuildError(
                f"review_path 必须是非符号链接普通文件：{relative_path}"
            )
        if before.st_size > MAX_IMAGE_BYTES:
            raise ContactSheetBuildError(f"图片超过大小限制：{relative_path}")
        try:
            file_descriptor = os.open(parts[-1], file_flags, dir_fd=directory_descriptor)
        except OSError as exc:
            raise ContactSheetBuildError(f"图片无法安全打开：{relative_path}") from exc
        opened = os.fstat(file_descriptor)
        if not stat.S_ISREG(opened.st_mode) or _stat_identity(before) != _stat_identity(opened):
            raise ContactSheetBuildError(f"图片读取前发生变化：{relative_path}")

        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(file_descriptor, HASH_CHUNK_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                raise ContactSheetBuildError(f"图片超过大小限制：{relative_path}")
        after = os.fstat(file_descriptor)
        if _stat_identity(opened) != _stat_identity(after) or total != opened.st_size:
            raise ContactSheetBuildError(f"图片读取时发生变化：{relative_path}")
        return b"".join(chunks)
    finally:
        if file_descriptor >= 0:
            os.close(file_descriptor)
        os.close(directory_descriptor)


def _renderable_image(payload: bytes, *, review_path: str) -> tuple[object, int, int]:
    if Image is None or ImageOps is None:
        raise ContactSheetBuildError("Pillow 未安装，无法生成 contact sheet。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(payload)) as source:
                width, height = (int(source.width), int(source.height))
                if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                    raise ContactSheetBuildError(f"图片像素尺寸无效：{review_path}")
                source.seek(0)
                source.load()
                oriented = ImageOps.exif_transpose(source)
                rgba = oriented.convert("RGBA")
                flattened = Image.new("RGB", rgba.size, "white")
                flattened.paste(rgba, mask=rgba.getchannel("A"))
                return flattened, width, height
    except ContactSheetBuildError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ContactSheetBuildError(f"图片像素超过安全限制：{review_path}") from exc
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        raise ContactSheetBuildError(
            f"图片无法由 Pillow 安全读取：{review_path}"
        ) from exc


def _font(size: int) -> object:
    if ImageFont is None:
        raise ContactSheetBuildError("Pillow 字体组件不可用。")
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - compatibility with old Pillow
        return ImageFont.load_default()


def _new_sheet() -> object:
    if Image is None or ImageDraw is None:
        raise ContactSheetBuildError("Pillow 未安装，无法生成 contact sheet。")
    sheet = Image.new("RGB", (SHEET_WIDTH, SHEET_HEIGHT), "white")
    draw = ImageDraw.Draw(sheet)
    for cell_index in range(ASSETS_PER_SHEET):
        row = cell_index // SHEET_COLUMNS
        column = cell_index % SHEET_COLUMNS
        left = column * CELL_WIDTH
        top = row * CELL_HEIGHT
        draw.rectangle(
            (left, top, left + CELL_WIDTH - 1, top + CELL_HEIGHT - 1),
            fill="#f3f4f6",
            outline="#374151",
            width=2,
        )
        draw.rectangle(
            (left + 2, top + 2, left + CELL_WIDTH - 3, top + LABEL_HEIGHT),
            fill="white",
        )
    return sheet


def _paste_asset(
    sheet: object,
    *,
    cell_index: int,
    asset: AssetRecord,
    linked_count: int,
    rendered: object,
) -> None:
    if Image is None or ImageDraw is None or ImageOps is None:
        raise ContactSheetBuildError("Pillow 未安装，无法生成 contact sheet。")
    row = cell_index // SHEET_COLUMNS
    column = cell_index % SHEET_COLUMNS
    left = column * CELL_WIDTH
    top = row * CELL_HEIGHT
    draw = ImageDraw.Draw(sheet)
    label_font = _font(10)
    lines = _wrap_label(
        draw,
        f"primary: {asset.asset_key}",
        font=label_font,
        max_width=CELL_WIDTH - 2 * CELL_PADDING,
    )
    lines.extend(
        (
            f"linked_count: {linked_count}",
            f"sha256: {asset.actual_sha256[:20]}",
        )
    )
    for line_index, line in enumerate(lines):
        draw.text(
            (left + CELL_PADDING, top + 5 + line_index * 17),
            line,
            fill="black",
            font=label_font,
        )
    max_size = (
        CELL_WIDTH - 2 * CELL_PADDING,
        CELL_HEIGHT - LABEL_HEIGHT - 2 * CELL_PADDING,
    )
    thumbnail = ImageOps.contain(rendered, max_size, method=Image.Resampling.LANCZOS)
    image_left = left + (CELL_WIDTH - thumbnail.width) // 2
    image_top = top + LABEL_HEIGHT + (CELL_HEIGHT - LABEL_HEIGHT - thumbnail.height) // 2
    sheet.paste(thumbnail, (image_left, image_top))
    thumbnail.close()


def _wrap_label(
    draw: object, text: str, *, font: object, max_width: int
) -> list[str]:
    lines: list[str] = []
    current = ""
    for character in text:
        candidate = current + character
        bounds = draw.textbbox((0, 0), candidate, font=font)
        if current and bounds[2] - bounds[0] > max_width:
            lines.append(current)
            current = character
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _unreadable_preview() -> object:
    if Image is None or ImageDraw is None:
        raise ContactSheetBuildError("Pillow 未安装，无法生成 contact sheet。")
    preview = Image.new("RGB", (320, 150), "#b91c1c")
    draw = ImageDraw.Draw(preview)
    font = _font(18)
    draw.text((86, 48), "UNREADABLE", fill="white", font=font)
    draw.text((44, 82), "NOT ELIGIBLE FOR REVIEW", fill="white", font=_font(12))
    return preview


def _png_payload(sheet: object) -> bytes:
    output = io.BytesIO()
    sheet.save(output, format="PNG", optimize=False, compress_level=9)
    return output.getvalue()


def _canonical_json_line(value: Mapping[str, object]) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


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
        raise ContactSheetBuildError("输出目录的父目录必须已存在。") from exc
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise ContactSheetBuildError("输出目录的父目录必须是非符号链接目录。")
    if os.path.lexists(output_dir):
        raise ContactSheetBuildError("输出目录必须是尚不存在的新路径。")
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


def build_contact_sheets(
    *,
    manifest_path: Path,
    asset_root: Path,
    output_dir: Path,
    input_array_key: str | None = None,
    field_mapping: FieldMapping | None = None,
    path_map_path: Path | None = None,
    input_schema: str = "auto",
    include_duplicates: bool = False,
    allow_manifest_unreadable: bool = False,
    safe_thumbnail_map_path: Path | None = None,
) -> dict[str, object]:
    """Validate all inputs and atomically publish private 6x5 sheets."""

    manifest = Path(manifest_path).expanduser()
    root = Path(asset_root).expanduser()
    target = Path(output_dir).expanduser()
    payload = _read_regular_bytes(
        manifest, label="image manifest", max_bytes=MAX_MANIFEST_BYTES
    )
    rows = _load_raw_rows(payload, input_array_key=input_array_key)
    resolved_schema, mapping = _resolve_input_schema(
        rows,
        requested_schema=input_schema,
        supplied_mapping=field_mapping,
    )
    assets = _normalize_rows(
        rows,
        mapping=mapping,
        input_schema=resolved_schema,
        allow_manifest_unreadable=allow_manifest_unreadable,
    )
    if path_map_path is not None:
        path_map = _load_path_map(Path(path_map_path).expanduser(), assets)
        assets = [replace(asset, review_path=path_map[asset.asset_key]) for asset in assets]
    safety_assets = [asset for asset in assets if asset.safety_flag]
    if safety_assets and safe_thumbnail_map_path is None:
        raise ContactSheetBuildError(
            "freeze manifest 含 safety_flag 图片；必须传入 --safe-thumbnail-map，"
            "且不会关闭 Pillow MAX_IMAGE_PIXELS 防护。"
        )
    safe_thumbnails = (
        _load_safe_thumbnail_map(Path(safe_thumbnail_map_path).expanduser(), assets)
        if safe_thumbnail_map_path is not None
        else {}
    )
    tiles = _tile_records(assets, include_duplicates=include_duplicates)
    parent = _validate_output(target)

    staging = Path(
        tempfile.mkdtemp(prefix=f".{target.name}.staging-", dir=parent)
    )
    os.chmod(staging, 0o700)
    summary: dict[str, object] | None = None
    try:
        root_descriptor = _open_asset_root(root)
        try:
            manifest_rows: list[dict[str, object]] = []
            sheet_digests: list[str] = []
            for sheet_offset in range(0, len(tiles), ASSETS_PER_SHEET):
                sheet_tiles = tiles[sheet_offset : sheet_offset + ASSETS_PER_SHEET]
                sheet_index = sheet_offset // ASSETS_PER_SHEET + 1
                sheet_name = f"sheet-{sheet_index:04d}.png"
                sheet = _new_sheet()
                pending_rows: list[dict[str, object]] = []
                try:
                    for cell_index, tile in enumerate(sheet_tiles):
                        primary = tile.primary
                        primary_payload: bytes | None = None
                        primary_thumbnail_payload: bytes | None = None
                        for linked_asset in tile.linked_assets:
                            source_payload = _read_asset_bytes(
                                root_descriptor, linked_asset.review_path
                            )
                            actual_digest = hashlib.sha256(source_payload).hexdigest()
                            if actual_digest != linked_asset.actual_sha256:
                                raise ContactSheetBuildError(
                                    f"图片 SHA-256 漂移：{linked_asset.review_path}"
                                )
                            if linked_asset.asset_key == primary.asset_key:
                                primary_payload = source_payload
                            if linked_asset.safety_flag:
                                thumbnail = safe_thumbnails[linked_asset.asset_key]
                                thumbnail_payload = _read_asset_bytes(
                                    root_descriptor, thumbnail.review_path
                                )
                                thumbnail_digest = hashlib.sha256(
                                    thumbnail_payload
                                ).hexdigest()
                                if thumbnail_digest != thumbnail.actual_sha256:
                                    raise ContactSheetBuildError(
                                        "安全缩略图 SHA-256 漂移："
                                        f"{thumbnail.review_path}"
                                    )
                                if linked_asset.asset_key == primary.asset_key:
                                    primary_thumbnail_payload = thumbnail_payload
                        if primary_payload is None:  # pragma: no cover - internal invariant
                            raise ContactSheetBuildError("tile 缺少 primary asset。")

                        reviewable = primary.header_parse_status != "unreadable"
                        if primary.safety_flag:
                            if primary_thumbnail_payload is None:  # pragma: no cover
                                raise ContactSheetBuildError(
                                    "safety_flag tile 缺少安全缩略图。"
                                )
                            rendered, source_width, source_height = _renderable_image(
                                primary_thumbnail_payload,
                                review_path=safe_thumbnails[
                                    primary.asset_key
                                ].review_path,
                            )
                            render_status = "safe_thumbnail"
                        elif reviewable:
                            rendered, source_width, source_height = _renderable_image(
                                primary_payload, review_path=primary.review_path
                            )
                            render_status = "rendered"
                        else:
                            rendered = _unreadable_preview()
                            source_width = 0
                            source_height = 0
                            render_status = "unreadable"
                        try:
                            _paste_asset(
                                sheet,
                                cell_index=cell_index,
                                asset=primary,
                                linked_count=len(tile.linked_assets),
                                rendered=rendered,
                            )
                        finally:
                            rendered.close()
                        linked_mappings = [
                            {
                                "asset_key": linked.asset_key,
                                "entity_kind": linked.entity_kind,
                                "entity_id": linked.entity_id,
                                "asset_id": linked.asset_id,
                                "manifest_path": linked.manifest_path,
                                "stored_relpath": linked.manifest_path,
                                "review_path": linked.review_path,
                                "actual_sha256": linked.actual_sha256,
                                "content_sha256": linked.actual_sha256,
                                "header_parse_status": linked.header_parse_status,
                                "safety_flag": linked.safety_flag,
                                "safe_thumbnail_relpath": (
                                    safe_thumbnails[linked.asset_key].review_path
                                    if linked.safety_flag
                                    else ""
                                ),
                                "safe_thumbnail_sha256": (
                                    safe_thumbnails[linked.asset_key].actual_sha256
                                    if linked.safety_flag
                                    else ""
                                ),
                                "reviewable": linked.header_parse_status != "unreadable",
                            }
                            for linked in tile.linked_assets
                        ]
                        pending_rows.append(
                            {
                                "schema_version": SCHEMA_VERSION,
                                "asset_key": primary.asset_key,
                                "primary_asset_key": primary.asset_key,
                                "asset_keys": [
                                    linked.asset_key for linked in tile.linked_assets
                                ],
                                "linked_count": len(tile.linked_assets),
                                "linked_assets": linked_mappings,
                                "entity_kind": primary.entity_kind,
                                "entity_id": primary.entity_id,
                                "asset_id": primary.asset_id,
                                "manifest_path": primary.manifest_path,
                                "stored_relpath": primary.manifest_path,
                                "review_path": primary.review_path,
                                "actual_sha256": primary.actual_sha256,
                                "content_sha256": primary.actual_sha256,
                                "header_parse_status": primary.header_parse_status,
                                "safety_flag": primary.safety_flag,
                                "safe_thumbnail_relpath": (
                                    safe_thumbnails[primary.asset_key].review_path
                                    if primary.safety_flag
                                    else ""
                                ),
                                "safe_thumbnail_sha256": (
                                    safe_thumbnails[primary.asset_key].actual_sha256
                                    if primary.safety_flag
                                    else ""
                                ),
                                "render_status": render_status,
                                "reviewable": reviewable,
                                "sheet_file": sheet_name,
                                "sheet_index": sheet_index,
                                "cell_index": cell_index + 1,
                                "row": cell_index // SHEET_COLUMNS + 1,
                                "column": cell_index % SHEET_COLUMNS + 1,
                                "source_width": source_width,
                                "source_height": source_height,
                            }
                        )
                    sheet_payload = _png_payload(sheet)
                finally:
                    sheet.close()
                sheet_digest = hashlib.sha256(sheet_payload).hexdigest()
                _write_private_file(staging / sheet_name, sheet_payload)
                sheet_digests.append(sheet_digest)
                for row in pending_rows:
                    row["sheet_sha256"] = sheet_digest
                    manifest_rows.append(row)

            manifest_payload = (
                "\n".join(_canonical_json_line(row) for row in manifest_rows) + "\n"
            ).encode("utf-8")
            _write_private_file(staging / "sheet_manifest.jsonl", manifest_payload)

            for output_file in staging.iterdir():
                metadata = output_file.lstat()
                if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
                    raise ContactSheetBuildError("输出文件权限或类型无效。")
            _fsync_directory(staging)
            summary = {
                "schema_version": SCHEMA_VERSION,
                "input_schema": resolved_schema,
                "asset_total": len(assets),
                "unique_content_total": len({asset.actual_sha256 for asset in assets}),
                "tile_total": len(tiles),
                "duplicate_asset_total": len(assets)
                - len({asset.actual_sha256 for asset in assets}),
                "include_duplicates": include_duplicates,
                "unreadable_asset_total": sum(
                    asset.header_parse_status == "unreadable" for asset in assets
                ),
                "safe_thumbnail_asset_total": len(safety_assets),
                "sheet_total": len(sheet_digests),
                "sheet_sha256": sheet_digests,
                "sheet_manifest_sha256": hashlib.sha256(manifest_payload).hexdigest(),
            }
        finally:
            os.close(root_descriptor)

        if os.path.lexists(target):
            raise ContactSheetBuildError("输出目录在生成期间被占用。")
        os.rename(staging, target)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise

    if summary is None:  # pragma: no cover - internal invariant
        raise ContactSheetBuildError("contact sheet 构建未完成。")
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从只读 image manifest 生成确定性 6x5 私有审阅预览表。"
    )
    parser.add_argument("--image-manifest", required=True, type=Path)
    parser.add_argument("--asset-root", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument(
        "--path-map",
        type=Path,
        help=(
            "可选私有 JSON 对象：asset_key 到 --asset-root 下相对审阅路径；"
            "必须精确覆盖全部 asset。"
        ),
    )
    parser.add_argument(
        "--safe-thumbnail-map",
        type=Path,
        help=(
            "仅用于 freeze safety_flag 图片的 JSON 对象；必须逐 asset_key "
            "精确覆盖，"
            "每项仅含 thumbnail_relpath 与 thumbnail_sha256。"
        ),
    )
    parser.add_argument(
        "--input-array-key",
        help=(
            "读取顶层 JSON 对象中的数组；不传时按 JSONL 读取。"
            "支持点号路径。"
        ),
    )
    parser.add_argument(
        "--input-schema",
        choices=sorted(_INPUT_SCHEMAS),
        default="auto",
        help=(
            "默认严格自动识别 legacy、v4 或 summer28 freeze；"
            "混合/歧义输入拒绝。"
        ),
    )
    parser.add_argument(
        "--include-duplicates",
        action="store_true",
        help="逐 asset 生成 tile；默认按 content_sha256 合并重复字节。",
    )
    parser.add_argument(
        "--allow-manifest-unreadable",
        action="store_true",
        help=(
            "仅允许 freeze 已声明 unreadable 且 SHA 匹配的图片生成红色"
            "不可审阅占位；"
            "不会容忍普通图片解码失败。"
        ),
    )
    parser.add_argument("--entity-kind-field", default="entity_kind")
    parser.add_argument("--entity-id-field", default="entity_id")
    parser.add_argument("--asset-id-field", default="asset_id")
    parser.add_argument("--path-field", default="review_path")
    parser.add_argument("--sha-field", default="actual_sha256")
    parser.add_argument("--asset-key-field", default="asset_key")
    args = parser.parse_args(argv)
    supplied_mapping = FieldMapping(
        entity_kind=args.entity_kind_field,
        entity_id=args.entity_id_field,
        asset_id=args.asset_id_field,
        review_path=args.path_field,
        actual_sha256=args.sha_field,
        asset_key=args.asset_key_field,
    )
    if supplied_mapping == _LEGACY_MAPPING:
        supplied_mapping = None
    try:
        result = build_contact_sheets(
            manifest_path=args.image_manifest,
            asset_root=args.asset_root,
            output_dir=args.output_dir,
            input_array_key=args.input_array_key,
            path_map_path=args.path_map,
            safe_thumbnail_map_path=args.safe_thumbnail_map,
            input_schema=args.input_schema,
            include_duplicates=args.include_duplicates,
            allow_manifest_unreadable=args.allow_manifest_unreadable,
            field_mapping=supplied_mapping,
        )
    except (ContactSheetBuildError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
