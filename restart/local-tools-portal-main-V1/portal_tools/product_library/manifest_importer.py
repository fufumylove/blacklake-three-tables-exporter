"""Fail-closed, internal-only product-material manifest importer.

This module deliberately has no Flask route and no default runtime path.  A
caller must provide the existing product-library database, a trusted source
root, and a separate asset root explicitly.

Manifest schema v1 (abridged)::

    {
      "schema_version": 1,
      "manifest_id": "<canonical sha256 without this field>",
      "products": [{
        "source_item_id": "product-001",
        "keycode": "P-001",
        "stage": "sampling",
        "category": "午餐包",
        "assets": [{
          "source_item_id": "asset-001",
          "asset_type": "image",
          "size_bytes": 123,
          "sha256": "...",
          "source": {"kind": "loose", "path": "bags/001.png"}
        }, {
          "source_item_id": "asset-002",
          "asset_type": "image",
          "size_bytes": 456,
          "sha256": "...",
          "source": {
            "kind": "pptx_member",
            "path": "bags/deck.pptx",
            "member": "ppt/media/image1.png"
          }
        }]
      }]
    }

Text in a manifest or source document is data only.  It is never evaluated,
executed, opened as a URL, or used as a command.
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import io
import json
import math
import mimetypes
import os
import secrets
import sqlite3
import stat
import tempfile
import warnings
import zipfile
from collections.abc import Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator
from urllib.parse import quote
from xml.etree import ElementTree

from PIL import Image, UnidentifiedImageError

from product_library_store import (
    add_asset_for_import,
    create_import_batch,
    create_product_for_import,
    rollback_import_batch,
    update_import_batch,
)


SCHEMA_VERSION = 1
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_PRODUCTS = 10_000
MAX_ASSETS = 20_000
MAX_ASSET_BYTES = 128 * 1024 * 1024
MAX_TOTAL_ASSET_BYTES = 512 * 1024 * 1024
MAX_PPTX_MEMBERS = 5_000
MAX_PPTX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_PPTX_COMPRESSION_RATIO = 1_000
MAX_RELATIONSHIP_XML_BYTES = 2 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000

LIFECYCLE_STATUSES = frozenset({"sampling", "shipped"})
ASSET_EXTENSIONS = {
    "image": frozenset(
        {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
    ),
    "cad": frozenset({".dwg", ".dxf"}),
    "model3d": frozenset({".obj", ".fbx", ".glb", ".gltf", ".3ds"}),
    "stp": frozenset({".stp", ".step"}),
}
COMMAND_EXTENSIONS = frozenset(
    {".app", ".bat", ".cmd", ".com", ".exe", ".js", ".msi", ".ps1", ".scr", ".sh", ".vbs"}
)
IMAGE_MIMETYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff",
}
IMAGE_FORMATS = {
    ".jpg": {"JPEG"}, ".jpeg": {"JPEG"}, ".png": {"PNG"},
    ".webp": {"WEBP"}, ".gif": {"GIF"}, ".bmp": {"BMP"},
    ".tif": {"TIFF"}, ".tiff": {"TIFF"},
}

_TOP_LEVEL_KEYS = frozenset(
    {"schema_version", "manifest_id", "products", "metadata", "source_root"}
)
_PRODUCT_KEYS = frozenset(
    {
        "source_item_id",
        "keycode",
        "barcode",
        "name_zh",
        "name_en",
        "material",
        "price",
        "stage",
        "lifecycle_status",
        "category",
        "category_id",
        "public_fields",
        "assets",
    }
)
_ASSET_KEYS = frozenset(
    {"source_item_id", "asset_type", "original_name", "size_bytes", "sha256", "source"}
)
_SOURCE_KEYS = frozenset(
    {"kind", "path", "relative_path", "member", "member_path"}
)


class ManifestImportError(ValueError):
    """Raised when a manifest cannot be proven safe and internally consistent."""


@dataclass(frozen=True)
class _PreparedAsset:
    source_item_id: str
    asset_type: str
    original_name: str
    size_bytes: int
    sha256: str
    mimetype: str
    suffix: str
    content: bytes
    stored_relpath: str


@dataclass(frozen=True)
class _PreparedProduct:
    source_item_id: str
    source_sha256: str
    keycode: str
    barcode: str
    name_zh: str
    name_en: str
    material: str
    price: str
    lifecycle_status: str
    category_id: int
    category_name: str
    public_fields: tuple[str, ...] | None
    assets: tuple[_PreparedAsset, ...]


@dataclass(frozen=True)
class _PreparedManifest:
    manifest_id: str
    products: tuple[_PreparedProduct, ...]
    total_asset_bytes: int
    replay: bool
    report: dict[str, Any]
    asset_root: Path


def _canonical_bytes(value: object) -> bytes:
    try:
        rendered = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ManifestImportError("Manifest 必须只包含有效的 JSON 数据。") from exc
    return rendered.encode("utf-8")


def compute_manifest_id(manifest: Mapping[str, Any]) -> str:
    """Return the v1 canonical digest after excluding top-level ``manifest_id``."""

    if not isinstance(manifest, Mapping):
        raise ManifestImportError("Manifest 根节点必须是对象。")
    payload = copy.deepcopy(dict(manifest))
    payload.pop("manifest_id", None)
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _validated_manifest_document(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
) -> tuple[dict[str, Any], str]:
    document = _load_manifest(manifest)
    _reject_unknown_keys(document, _TOP_LEVEL_KEYS, "Manifest")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise ManifestImportError("Manifest schema_version 必须是 1。")
    manifest_id = _sha256_text(document.get("manifest_id"), label="manifest_id")
    if str(document.get("manifest_id")) != manifest_id:
        raise ManifestImportError("manifest_id 必须使用小写十六进制。")
    if compute_manifest_id(document) != manifest_id:
        raise ManifestImportError("manifest_id 与排除自身后的 canonical SHA-256 不一致。")
    if "metadata" in document and not isinstance(document["metadata"], Mapping):
        raise ManifestImportError("Manifest.metadata 必须是对象。")
    return document, manifest_id


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestImportError(f"Manifest JSON 含重复字段：{key}")
        result[key] = value
    return result


def _load_manifest(manifest: Mapping[str, Any] | str | os.PathLike[str]) -> dict[str, Any]:
    if isinstance(manifest, Mapping):
        try:
            return copy.deepcopy(dict(manifest))
        except Exception as exc:
            raise ManifestImportError("Manifest 对象无法安全复制。") from exc
    path = Path(manifest)
    try:
        if path.is_symlink():
            raise ManifestImportError("Manifest 文件不能是符号链接。")
        file_stat = path.stat()
        if not stat.S_ISREG(file_stat.st_mode):
            raise ManifestImportError("Manifest 必须是普通文件。")
        if file_stat.st_size > MAX_MANIFEST_BYTES:
            raise ManifestImportError("Manifest 文件超过 16MB 限制。")
        raw = path.read_bytes()
    except ManifestImportError:
        raise
    except OSError as exc:
        raise ManifestImportError("Manifest 文件无法读取。") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestImportError("Manifest 文件超过 16MB 限制。")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_json_keys)
    except ManifestImportError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestImportError("Manifest 不是有效的 UTF-8 JSON。") from exc
    if not isinstance(payload, dict):
        raise ManifestImportError("Manifest 根节点必须是对象。")
    return payload


def _reject_unknown_keys(value: Mapping[str, object], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ManifestImportError(f"{label}包含未允许字段：{', '.join(unknown)}")


def _required_text(value: object, *, label: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ManifestImportError(f"{label}必须是字符串。")
    text = value.strip()
    if not text:
        raise ManifestImportError(f"{label}不能为空。")
    if len(text) > limit:
        raise ManifestImportError(f"{label}不能超过 {limit} 个字符。")
    if any(ord(character) < 32 for character in text):
        raise ManifestImportError(f"{label}不能包含控制字符。")
    return text


def _optional_text(value: object, *, label: str, limit: int) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ManifestImportError(f"{label}必须是文本或数字。")
    if isinstance(value, float) and not math.isfinite(value):
        raise ManifestImportError(f"{label}不能是 NaN 或无穷值。")
    text = str(value).strip()
    if len(text) > limit:
        raise ManifestImportError(f"{label}不能超过 {limit} 个字符。")
    if any(ord(character) < 32 for character in text):
        raise ManifestImportError(f"{label}不能包含控制字符。")
    return text


def _sha256_text(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        raise ManifestImportError(f"{label}必须是 SHA-256 字符串。")
    digest = value.strip().lower()
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ManifestImportError(f"{label}必须是 64 位十六进制 SHA-256。")
    return digest


def _nonnegative_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestImportError(f"{label}必须是非负整数。")
    if value < 0:
        raise ManifestImportError(f"{label}必须是非负整数。")
    return value


def _relative_posix_path(value: object, *, label: str, limit: int = 500) -> str:
    text = _required_text(value, label=label, limit=limit)
    if "\\" in text:
        raise ManifestImportError(f"{label}不能包含反斜线。")
    if PurePosixPath(text).is_absolute() or PureWindowsPath(text).is_absolute() or PureWindowsPath(text).drive:
        raise ManifestImportError(f"{label}不能是绝对路径。")
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ManifestImportError(f"{label}包含不安全的路径片段。")
    return PurePosixPath(*parts).as_posix()


def _source_root(path: str | os.PathLike[str]) -> Path:
    raw = Path(path)
    try:
        if raw.is_symlink():
            raise ManifestImportError("source_root 不能是符号链接。")
        resolved = raw.resolve(strict=True)
        if not resolved.is_dir():
            raise ManifestImportError("source_root 必须是已存在目录。")
    except ManifestImportError:
        raise
    except OSError as exc:
        raise ManifestImportError("source_root 不存在或无法读取。") from exc
    return resolved


def _asset_root(path: str | os.PathLike[str], *, source_root: Path) -> Path:
    raw = Path(path)
    if raw.exists() and raw.is_symlink():
        raise ManifestImportError("asset_root 不能是符号链接。")
    try:
        resolved = raw.resolve(strict=False)
    except OSError as exc:
        raise ManifestImportError("asset_root 无法解析。") from exc
    if resolved.exists() and not resolved.is_dir():
        raise ManifestImportError("asset_root 必须是目录。")
    if resolved == source_root or source_root in resolved.parents:
        raise ManifestImportError("asset_root 不能位于 source_root 内。")
    return resolved


def _safe_existing_source(root: Path, relative_path: str, *, label: str) -> Path:
    candidate = root
    try:
        for part in PurePosixPath(relative_path).parts:
            candidate = candidate / part
            file_stat = os.lstat(candidate)
            if stat.S_ISLNK(file_stat.st_mode):
                raise ManifestImportError(f"{label}不能经过符号链接。")
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
        file_stat = resolved.stat()
    except ManifestImportError:
        raise
    except (OSError, ValueError) as exc:
        raise ManifestImportError(f"{label}不存在、不可读或越过 source_root。") from exc
    if not stat.S_ISREG(file_stat.st_mode):
        raise ManifestImportError(f"{label}必须是普通文件。")
    return resolved


def _read_regular_file(path: Path, *, size_limit: int, label: str) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise ManifestImportError(f"{label}必须是普通文件。")
            if before.st_size > size_limit:
                raise ManifestImportError(f"{label}超过大小限制。")
            chunks: list[bytes] = []
            remaining = size_limit + 1
            while remaining:
                chunk = os.read(descriptor, min(1024 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            content = b"".join(chunks)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
    except ManifestImportError:
        raise
    except OSError as exc:
        raise ManifestImportError(f"{label}读取失败。") from exc
    if len(content) > size_limit:
        raise ManifestImportError(f"{label}超过大小限制。")
    identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if identity_before != identity_after or len(content) != before.st_size:
        raise ManifestImportError(f"{label}在预检期间发生变化。")
    return content


def _validate_zip_member_name(name: str) -> str:
    candidate = name[:-1] if name.endswith("/") else name
    if not candidate:
        raise ManifestImportError("PPTX 包含空成员名。")
    return _relative_posix_path(candidate, label="PPTX 成员路径", limit=1_000)


def _relationship_has_external_target(content: bytes) -> bool:
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise ManifestImportError("PPTX 关系文件损坏。") from exc
    for element in root.iter():
        attributes = {str(key).rsplit("}", 1)[-1].casefold(): str(value) for key, value in element.attrib.items()}
        if attributes.get("targetmode", "").casefold() == "external":
            return True
    return False


def _read_pptx_member(deck_path: Path, member_path: str, *, label: str) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor: int | None = None
    try:
        descriptor = os.open(deck_path, flags)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ManifestImportError(f"{label}中的 PPTX 必须是普通文件。")
        if before.st_size > MAX_TOTAL_ASSET_BYTES:
            raise ManifestImportError(f"{label}中的 PPTX 超过 512MB 限制。")
        with os.fdopen(descriptor, "rb", closefd=False) as file_object:
            with zipfile.ZipFile(file_object, mode="r", allowZip64=True) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_PPTX_MEMBERS:
                    raise ManifestImportError("PPTX 成员数量超过安全限制。")
                names: set[str] = set()
                total_uncompressed = 0
                selected: zipfile.ZipInfo | None = None
                relationship_infos: list[zipfile.ZipInfo] = []
                for info in infos:
                    normalized_name = _validate_zip_member_name(info.filename)
                    folded = normalized_name.casefold()
                    if folded in names:
                        raise ManifestImportError("PPTX 包含重复成员名。")
                    names.add(folded)
                    if info.flag_bits & 0x1:
                        raise ManifestImportError("PPTX 包含加密成员，拒绝读取。")
                    if info.file_size < 0 or info.compress_size < 0:
                        raise ManifestImportError("PPTX 成员大小无效。")
                    if info.file_size > MAX_ASSET_BYTES:
                        raise ManifestImportError("PPTX 单成员超过 128MB 限制。")
                    total_uncompressed += info.file_size
                    if total_uncompressed > MAX_PPTX_UNCOMPRESSED_BYTES:
                        raise ManifestImportError("PPTX 解压总量超过 512MB 限制。")
                    if info.file_size > 1024 * 1024:
                        if info.compress_size == 0 or info.file_size / info.compress_size > MAX_PPTX_COMPRESSION_RATIO:
                            raise ManifestImportError("PPTX 压缩比异常，疑似 zip bomb。")
                    suffix = PurePosixPath(normalized_name).suffix.casefold()
                    if suffix in COMMAND_EXTENSIONS or folded.startswith("ppt/embeddings/"):
                        raise ManifestImportError("PPTX 包含命令或嵌入对象，拒绝读取。")
                    if folded.endswith(".rels"):
                        if info.file_size > MAX_RELATIONSHIP_XML_BYTES:
                            raise ManifestImportError("PPTX 关系文件超过安全限制。")
                        relationship_infos.append(info)
                    if normalized_name == member_path:
                        selected = info
                for relationship_info in relationship_infos:
                    relationship_content = archive.read(relationship_info)
                    if _relationship_has_external_target(relationship_content):
                        raise ManifestImportError("PPTX 包含外部关系，拒绝读取。")
                if selected is None or selected.is_dir():
                    raise ManifestImportError(f"{label}指定的 PPTX 媒体不存在。")
                content = archive.read(selected)
        after = os.fstat(descriptor)
    except ManifestImportError:
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError) as exc:
        raise ManifestImportError(f"{label}中的 PPTX 损坏或不受支持。") from exc
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
    identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if identity_before != identity_after:
        raise ManifestImportError(f"{label}中的 PPTX 在预检期间发生变化。")
    if len(content) > MAX_ASSET_BYTES:
        raise ManifestImportError(f"{label}超过 128MB 限制。")
    return content


def _sqlite_readonly_connection(db_path: Path) -> sqlite3.Connection:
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
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _load_library_snapshot(db_path: Path) -> dict[str, Any]:
    try:
        with closing(_sqlite_readonly_connection(db_path)) as connection:
            quick_rows = [str(row[0]) for row in connection.execute("PRAGMA quick_check")]
            if quick_rows != ["ok"]:
                raise ManifestImportError("产品资料库数据库 quick_check 未通过。")
            foreign_key_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_key_rows:
                raise ManifestImportError("产品资料库数据库存在外键错误。")
            categories = [dict(row) for row in connection.execute(
                "SELECT id, name, aliases_json, is_active FROM product_categories ORDER BY id"
            )]
            products = [dict(row) for row in connection.execute(
                """
                SELECT id, keycode, barcode, name_zh, name_en, material, price,
                       lifecycle_status, category_id, category_source,
                       public_fields_json, is_active
                FROM products ORDER BY id
                """
            )]
            assets = [dict(row) for row in connection.execute(
                """
                SELECT id, product_id, asset_type, original_name, stored_relpath,
                       mimetype, size_bytes, sha256, import_batch_id
                FROM product_assets ORDER BY id
                """
            )]
            import_items = [dict(row) for row in connection.execute(
                """
                SELECT id, import_batch_id, manifest_id, source_item_id,
                       item_kind, product_id, asset_id, action, source_sha256
                FROM product_import_items ORDER BY id
                """
            )]
            batches = [dict(row) for row in connection.execute(
                "SELECT id, batch_kind, status, summary_json FROM product_import_batches ORDER BY id"
            )]
    except ManifestImportError:
        raise
    except sqlite3.Error as exc:
        raise ManifestImportError("产品资料库数据库结构不兼容或无法读取。") from exc
    return {
        "integrity": {"quick_check": "ok", "foreign_key_violations": 0},
        "categories": categories,
        "products": products,
        "assets": assets,
        "import_items": import_items,
        "batches": batches,
    }


def _decode_string_list(value: object) -> list[str]:
    try:
        payload = json.loads(str(value or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    return [str(item).strip() for item in payload if isinstance(item, str) and item.strip()]


def _category_lookup(snapshot: Mapping[str, Any]) -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_id: dict[int, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for raw in snapshot["categories"]:
        category = dict(raw)
        if not bool(category.get("is_active")):
            continue
        category_id = int(category["id"])
        by_id[category_id] = category
        names = [str(category.get("name") or ""), *_decode_string_list(category.get("aliases_json"))]
        for name in names:
            folded = name.strip().casefold()
            if folded:
                by_name[folded] = category
    return by_id, by_name


def _resolve_product_category(
    raw: Mapping[str, Any],
    *,
    by_id: Mapping[int, dict[str, Any]],
    by_name: Mapping[str, dict[str, Any]],
    label: str,
) -> dict[str, Any]:
    has_name = raw.get("category") not in (None, "")
    has_id = raw.get("category_id") not in (None, "")
    if has_name == has_id:
        raise ManifestImportError(f"{label}必须且只能指定 category 或 category_id 之一。")
    if has_id:
        value = raw.get("category_id")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ManifestImportError(f"{label}.category_id 必须是整数。")
        category = by_id.get(value)
    else:
        category_name = _required_text(raw.get("category"), label=f"{label}.category", limit=120)
        category = by_name.get(category_name.casefold())
    if category is None:
        raise ManifestImportError(f"{label}指定的品类不存在或已停用；导入器不会自动建品类。")
    return category


def _public_fields(value: object, *, label: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ManifestImportError(f"{label}必须是字符串数组。")
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        field = _required_text(item, label=f"{label}[{index}]", limit=80)
        folded = field.casefold()
        if folded in seen:
            raise ManifestImportError(f"{label}含重复字段。")
        seen.add(folded)
        result.append(field)
    return tuple(result)


def _destination_relpath(
    manifest_id: str,
    product_source_item_id: str,
    asset_source_item_id: str,
    asset_type: str,
    asset_sha256: str,
    suffix: str,
) -> str:
    product_token = hashlib.sha256(product_source_item_id.casefold().encode("utf-8")).hexdigest()[:16]
    asset_token = hashlib.sha256(asset_source_item_id.casefold().encode("utf-8")).hexdigest()[:16]
    return PurePosixPath(
        "manifest-import-v1",
        manifest_id[:24],
        product_token,
        f"{asset_type}-{asset_token}-{asset_sha256[:16]}{suffix}",
    ).as_posix()


def _safe_destination(asset_root: Path, stored_relpath: str) -> Path:
    normalized = _relative_posix_path(stored_relpath, label="附件存储路径")
    current = asset_root
    if current.exists() and current.is_symlink():
        raise ManifestImportError("asset_root 不能是符号链接。")
    for part in PurePosixPath(normalized).parts:
        current = current / part
        try:
            file_stat = os.lstat(current)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise ManifestImportError("附件存储路径无法安全检查。") from exc
        if stat.S_ISLNK(file_stat.st_mode):
            raise ManifestImportError("附件存储路径不能经过符号链接。")
    destination = asset_root.joinpath(*PurePosixPath(normalized).parts)
    try:
        destination.resolve(strict=False).relative_to(asset_root)
    except (OSError, ValueError) as exc:
        raise ManifestImportError("附件存储路径越过 asset_root。") from exc
    return destination


def _ensure_destination_parent(asset_root: Path, stored_relpath: str) -> Path:
    destination = _safe_destination(asset_root, stored_relpath)
    if not asset_root.exists():
        asset_root.mkdir(parents=True, exist_ok=False)
    if asset_root.is_symlink() or not asset_root.is_dir():
        raise ManifestImportError("asset_root 必须是安全目录。")
    current = asset_root
    for part in PurePosixPath(stored_relpath).parent.parts:
        current = current / part
        try:
            file_stat = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o750)
            except FileExistsError:
                file_stat = os.lstat(current)
            else:
                file_stat = os.lstat(current)
        except OSError as exc:
            raise ManifestImportError("附件目标目录无法安全创建。") from exc
        if stat.S_ISLNK(file_stat.st_mode) or not stat.S_ISDIR(file_stat.st_mode):
            raise ManifestImportError("附件目标目录不能经过符号链接或普通文件。")
    try:
        current.resolve(strict=True).relative_to(asset_root)
    except (OSError, ValueError) as exc:
        raise ManifestImportError("附件目标目录越过 asset_root。") from exc
    return destination


def _validate_raster_image(content: bytes, suffix: str, *, label: str) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as image:
                width, height = image.size
                image_format = str(image.format or "").upper()
                if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                    raise ManifestImportError(f"{label}图片像素尺寸超过安全限制。")
                if image_format not in IMAGE_FORMATS.get(suffix, set()):
                    raise ManifestImportError(f"{label}图片真实格式与文件后缀不一致。")
                image.verify()
    except ManifestImportError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, UnidentifiedImageError, OSError, ValueError) as exc:
        raise ManifestImportError(f"{label}不是可验证的安全栅格图片。") from exc


def _prepare_asset(
    raw: object,
    *,
    label: str,
    source_root: Path,
    asset_root: Path,
    manifest_id: str,
    product_source_item_id: str,
) -> _PreparedAsset:
    if not isinstance(raw, Mapping):
        raise ManifestImportError(f"{label}必须是对象。")
    _reject_unknown_keys(raw, _ASSET_KEYS, label)
    source_item_id = _required_text(raw.get("source_item_id"), label=f"{label}.source_item_id", limit=240)
    asset_type = _required_text(raw.get("asset_type", "image"), label=f"{label}.asset_type", limit=20).lower()
    if asset_type not in ASSET_EXTENSIONS:
        raise ManifestImportError(f"{label}.asset_type 无效。")
    expected_size = _nonnegative_int(raw.get("size_bytes"), label=f"{label}.size_bytes")
    if expected_size > MAX_ASSET_BYTES:
        raise ManifestImportError(f"{label}超过 128MB 限制。")
    expected_sha256 = _sha256_text(raw.get("sha256"), label=f"{label}.sha256")
    source = raw.get("source")
    if not isinstance(source, Mapping):
        raise ManifestImportError(f"{label}.source 必须是对象。")
    _reject_unknown_keys(source, _SOURCE_KEYS, f"{label}.source")
    kind = _required_text(source.get("kind"), label=f"{label}.source.kind", limit=30).lower()
    if "path" in source and "relative_path" in source:
        raise ManifestImportError(f"{label}.source 不能同时指定 path 和 relative_path。")
    source_path_value = source.get("path", source.get("relative_path"))
    source_relpath = _relative_posix_path(source_path_value, label=f"{label}.source.path")
    source_path = _safe_existing_source(source_root, source_relpath, label=f"{label}.source.path")
    if kind in {"loose", "loose_file"}:
        if "member" in source or "member_path" in source:
            raise ManifestImportError(f"{label}的 loose source 不能指定 PPTX 成员。")
        suffix = source_path.suffix.casefold()
        content = _read_regular_file(source_path, size_limit=MAX_ASSET_BYTES, label=label)
        default_name = source_path.name
    elif kind == "pptx_member":
        if source_path.suffix.casefold() != ".pptx":
            raise ManifestImportError(f"{label}的 PPTX 来源必须使用 .pptx 后缀。")
        if "member" in source and "member_path" in source:
            raise ManifestImportError(f"{label}.source 不能同时指定 member 和 member_path。")
        member_value = source.get("member", source.get("member_path"))
        member_path = _relative_posix_path(member_value, label=f"{label}.source.member", limit=1_000)
        if not member_path.casefold().startswith("ppt/media/"):
            raise ManifestImportError(f"{label}只允许读取 ppt/media 下的媒体成员。")
        suffix = PurePosixPath(member_path).suffix.casefold()
        if asset_type != "image":
            raise ManifestImportError(f"{label}的 PPTX 媒体只能作为 image 导入。")
        content = _read_pptx_member(source_path, member_path, label=label)
        default_name = PurePosixPath(member_path).name
    else:
        raise ManifestImportError(f"{label}.source.kind 只能是 loose 或 pptx_member。")
    if suffix not in ASSET_EXTENSIONS[asset_type]:
        raise ManifestImportError(f"{label}的文件后缀不在 {asset_type} 白名单中。")
    if len(content) != expected_size:
        raise ManifestImportError(f"{label}的 size_bytes 与源文件不一致。")
    actual_sha256 = hashlib.sha256(content).hexdigest()
    if actual_sha256 != expected_sha256:
        raise ManifestImportError(f"{label}的 SHA-256 与源文件不一致。")
    if asset_type == "image":
        _validate_raster_image(content, suffix, label=label)
    original_name = _optional_text(raw.get("original_name"), label=f"{label}.original_name", limit=255) or default_name
    if "/" in original_name or "\\" in original_name or original_name in {".", ".."}:
        raise ManifestImportError(f"{label}.original_name 必须是单一文件名。")
    stored_relpath = _destination_relpath(
        manifest_id,
        product_source_item_id,
        source_item_id,
        asset_type,
        actual_sha256,
        suffix,
    )
    _safe_destination(asset_root, stored_relpath)
    mimetype = IMAGE_MIMETYPES[suffix] if asset_type == "image" else (
        mimetypes.guess_type(f"asset{suffix}")[0] or "application/octet-stream"
    )
    return _PreparedAsset(
        source_item_id=source_item_id,
        asset_type=asset_type,
        original_name=original_name,
        size_bytes=len(content),
        sha256=actual_sha256,
        mimetype=mimetype,
        suffix=suffix,
        content=content,
        stored_relpath=stored_relpath,
    )


def _replay_matches(
    prepared_products: tuple[_PreparedProduct, ...],
    *,
    manifest_id: str,
    snapshot: Mapping[str, Any],
    asset_root: Path,
) -> bool:
    existing_items = [
        dict(item) for item in snapshot["import_items"] if str(item.get("manifest_id") or "") == manifest_id
    ]
    if not existing_items:
        return False
    batches_by_id = {int(item["id"]): dict(item) for item in snapshot["batches"]}
    rolled_back_items: list[dict[str, Any]] = []
    live_items: list[dict[str, Any]] = []
    products_by_id = {int(item["id"]): dict(item) for item in snapshot["products"]}
    assets_by_id = {int(item["id"]): dict(item) for item in snapshot["assets"]}
    for item in existing_items:
        batch = batches_by_id.get(int(item.get("import_batch_id") or 0))
        if batch is not None and str(batch.get("status") or "") == "rolled_back":
            if (
                int(item.get("product_id") or 0) in products_by_id
                or int(item.get("asset_id") or 0) in assets_by_id
            ):
                raise ManifestImportError("已回滚的 manifest 来源仍指向现存记录，拒绝自动重试。")
            rolled_back_items.append(item)
        else:
            live_items.append(item)
    if rolled_back_items and live_items:
        raise ManifestImportError("同一 manifest_id 同时存在已回滚和活动来源映射。")
    if rolled_back_items:
        return False
    expected_count = len(prepared_products) + sum(len(product.assets) for product in prepared_products)
    if len(live_items) != expected_count:
        raise ManifestImportError("同一 manifest_id 的既有来源映射不完整或内容冲突。")
    items_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in live_items:
        key = (str(item.get("item_kind") or ""), str(item.get("source_item_id") or "").casefold())
        if key in items_by_key:
            raise ManifestImportError("同一 manifest_id 的既有来源映射存在大小写重复。")
        items_by_key[key] = item
    for product in prepared_products:
        item = items_by_key.get(("product", product.source_item_id.casefold()))
        if item is None or str(item.get("source_sha256") or "").lower() != product.source_sha256:
            raise ManifestImportError("同一 manifest_id 的产品来源映射冲突。")
        if str(item.get("action") or "") != "created":
            raise ManifestImportError("同一 manifest_id 的产品来源动作冲突。")
        batch = batches_by_id.get(int(item.get("import_batch_id") or 0))
        if batch is None or str(batch.get("status") or "") != "completed":
            raise ManifestImportError("同一 manifest_id 的既有批次不是已完成状态。")
        product_batch_id = int(batch["id"])
        database_product = products_by_id.get(int(item.get("product_id") or 0))
        expected_public_fields = list(product.public_fields) if product.public_fields is not None else [
            "keycode", "name_zh", "name_en", "image", "material", "price"
        ]
        if database_product is None or not bool(database_product.get("is_active")):
            raise ManifestImportError("同一 manifest_id 的既有产品已不存在或已停用。")
        comparisons = {
            "keycode": product.keycode,
            "barcode": product.barcode,
            "name_zh": product.name_zh,
            "name_en": product.name_en,
            "material": product.material,
            "price": product.price,
            "lifecycle_status": product.lifecycle_status,
            "category_source": "ai",
        }
        if any(str(database_product.get(key) or "") != value for key, value in comparisons.items()):
            raise ManifestImportError("同一 manifest_id 的既有产品内容已变化。")
        if int(database_product.get("category_id") or 0) != product.category_id:
            raise ManifestImportError("同一 manifest_id 的既有产品品类已变化。")
        if _decode_string_list(database_product.get("public_fields_json")) != expected_public_fields:
            raise ManifestImportError("同一 manifest_id 的既有产品公开字段已变化。")
        for asset in product.assets:
            asset_item = items_by_key.get(("asset", asset.source_item_id.casefold()))
            if asset_item is None or str(asset_item.get("source_sha256") or "").lower() != asset.sha256:
                raise ManifestImportError("同一 manifest_id 的附件来源映射冲突。")
            if str(asset_item.get("action") or "") != "created":
                raise ManifestImportError("同一 manifest_id 的附件来源动作冲突。")
            asset_batch = batches_by_id.get(int(asset_item.get("import_batch_id") or 0))
            if (
                asset_batch is None
                or str(asset_batch.get("status") or "") != "completed"
                or int(asset_batch["id"]) != product_batch_id
            ):
                raise ManifestImportError("同一 manifest_id 的附件批次冲突。")
            if int(asset_item.get("product_id") or 0) != int(database_product["id"]):
                raise ManifestImportError("同一 manifest_id 的附件被映射到其他产品。")
            database_asset = assets_by_id.get(int(asset_item.get("asset_id") or 0))
            if database_asset is None:
                raise ManifestImportError("同一 manifest_id 的既有附件记录已不存在。")
            expected_asset = {
                "asset_type": asset.asset_type,
                "original_name": asset.original_name,
                "stored_relpath": asset.stored_relpath,
                "mimetype": asset.mimetype,
                "sha256": asset.sha256,
            }
            if any(str(database_asset.get(key) or "") != value for key, value in expected_asset.items()):
                raise ManifestImportError("同一 manifest_id 的既有附件内容冲突。")
            if int(database_asset.get("size_bytes") or 0) != asset.size_bytes:
                raise ManifestImportError("同一 manifest_id 的既有附件大小冲突。")
            if int(database_asset.get("import_batch_id") or 0) != product_batch_id:
                raise ManifestImportError("同一 manifest_id 的既有附件批次来源冲突。")
            stored_file = _safe_destination(asset_root, asset.stored_relpath)
            if stored_file.is_symlink() or not stored_file.is_file():
                raise ManifestImportError("同一 manifest_id 的既有附件文件缺失或不安全。")
            stored_content = _read_regular_file(stored_file, size_limit=MAX_ASSET_BYTES, label="既有附件")
            if len(stored_content) != asset.size_bytes or hashlib.sha256(stored_content).hexdigest() != asset.sha256:
                raise ManifestImportError("同一 manifest_id 的既有附件文件内容冲突。")
    return True


def _prepare_manifest(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str],
    source_root: str | os.PathLike[str],
    asset_root: str | os.PathLike[str],
    allow_existing_destinations: bool = False,
) -> _PreparedManifest:
    document, manifest_id = _validated_manifest_document(manifest)
    trusted_source_root = _source_root(source_root)
    trusted_asset_root = _asset_root(asset_root, source_root=trusted_source_root)
    snapshot = _load_library_snapshot(Path(db_path))
    categories_by_id, categories_by_name = _category_lookup(snapshot)
    raw_products = document.get("products")
    if not isinstance(raw_products, list):
        raise ManifestImportError("Manifest.products 必须是数组。")
    if not raw_products:
        raise ManifestImportError("Manifest.products 不能为空。")
    if len(raw_products) > MAX_PRODUCTS:
        raise ManifestImportError("Manifest 产品数量超过 10000 条限制。")
    product_source_ids: set[str] = set()
    keycodes: set[str] = set()
    asset_source_ids: set[str] = set()
    prepared_products: list[_PreparedProduct] = []
    total_asset_bytes = 0
    total_assets = 0
    for product_index, raw_product in enumerate(raw_products):
        label = f"products[{product_index}]"
        if not isinstance(raw_product, Mapping):
            raise ManifestImportError(f"{label}必须是对象。")
        _reject_unknown_keys(raw_product, _PRODUCT_KEYS, label)
        source_item_id = _required_text(raw_product.get("source_item_id"), label=f"{label}.source_item_id", limit=240)
        folded_source_item_id = source_item_id.casefold()
        if folded_source_item_id in product_source_ids:
            raise ManifestImportError("产品 source_item_id 大小写不敏感重复。")
        product_source_ids.add(folded_source_item_id)
        keycode = _required_text(raw_product.get("keycode"), label=f"{label}.keycode", limit=120)
        folded_keycode = keycode.casefold()
        if folded_keycode in keycodes:
            raise ManifestImportError("产品 keycode 大小写不敏感重复。")
        keycodes.add(folded_keycode)
        if "stage" in raw_product and "lifecycle_status" in raw_product:
            raise ManifestImportError(f"{label}不能同时指定 stage 和 lifecycle_status。")
        lifecycle_status = _optional_text(
            raw_product.get("stage", raw_product.get("lifecycle_status", "sampling")),
            label=f"{label}.stage",
            limit=20,
        ).lower() or "sampling"
        if lifecycle_status == "candidate":
            raise ManifestImportError(f"{label}.stage 不再支持 candidate，请使用候选素材池。")
        if lifecycle_status not in LIFECYCLE_STATUSES:
            raise ManifestImportError(f"{label}.stage 只能是 sampling/shipped。")
        category = _resolve_product_category(
            raw_product,
            by_id=categories_by_id,
            by_name=categories_by_name,
            label=label,
        )
        raw_assets = raw_product.get("assets", [])
        if not isinstance(raw_assets, list):
            raise ManifestImportError(f"{label}.assets 必须是数组。")
        asset_pairs: set[tuple[str, str]] = set()
        prepared_assets: list[_PreparedAsset] = []
        for asset_index, raw_asset in enumerate(raw_assets):
            asset = _prepare_asset(
                raw_asset,
                label=f"{label}.assets[{asset_index}]",
                source_root=trusted_source_root,
                asset_root=trusted_asset_root,
                manifest_id=manifest_id,
                product_source_item_id=source_item_id,
            )
            folded_asset_source_id = asset.source_item_id.casefold()
            if folded_asset_source_id in asset_source_ids:
                raise ManifestImportError("附件 source_item_id 大小写不敏感重复。")
            asset_source_ids.add(folded_asset_source_id)
            pair = (asset.asset_type, asset.sha256)
            if pair in asset_pairs:
                raise ManifestImportError("同一产品内相同 (asset_type, SHA-256) 的附件只能出现一次。")
            asset_pairs.add(pair)
            total_asset_bytes += asset.size_bytes
            total_assets += 1
            if total_assets > MAX_ASSETS:
                raise ManifestImportError("Manifest 附件数量超过 20000 条限制。")
            if total_asset_bytes > MAX_TOTAL_ASSET_BYTES:
                raise ManifestImportError("Manifest 附件总量超过 512MB 限制。")
            prepared_assets.append(asset)
        public_fields = _public_fields(raw_product.get("public_fields"), label=f"{label}.public_fields")
        product_source_sha256 = hashlib.sha256(_canonical_bytes(raw_product)).hexdigest()
        prepared_products.append(
            _PreparedProduct(
                source_item_id=source_item_id,
                source_sha256=product_source_sha256,
                keycode=keycode,
                barcode=_optional_text(raw_product.get("barcode"), label=f"{label}.barcode", limit=120),
                name_zh=_optional_text(raw_product.get("name_zh"), label=f"{label}.name_zh", limit=240),
                name_en=_optional_text(raw_product.get("name_en"), label=f"{label}.name_en", limit=240),
                material=_optional_text(raw_product.get("material"), label=f"{label}.material", limit=240),
                price=_optional_text(raw_product.get("price"), label=f"{label}.price", limit=120),
                lifecycle_status=lifecycle_status,
                category_id=int(category["id"]),
                category_name=str(category.get("name") or ""),
                public_fields=public_fields,
                assets=tuple(prepared_assets),
            )
        )
    prepared_tuple = tuple(prepared_products)
    replay = _replay_matches(
        prepared_tuple,
        manifest_id=manifest_id,
        snapshot=snapshot,
        asset_root=trusted_asset_root,
    )
    if not replay:
        existing_keycodes = {
            str(product.get("keycode") or "").casefold(): product for product in snapshot["products"]
        }
        conflicts = [product.keycode for product in prepared_tuple if product.keycode.casefold() in existing_keycodes]
        if conflicts:
            raise ManifestImportError(
                "keycode 与现有产品冲突（包括已停用产品），导入不会覆盖或复活："
                + ", ".join(sorted(conflicts, key=str.casefold))
            )
        for product in prepared_tuple:
            for asset in product.assets:
                destination = _safe_destination(trusted_asset_root, asset.stored_relpath)
                if not allow_existing_destinations and (destination.exists() or destination.is_symlink()):
                    raise ManifestImportError("确定性附件目标已存在，拒绝覆盖。")
    status = "idempotent_replay" if replay else "ready"
    writes_planned = 0 if replay else 1 + len(prepared_tuple) + total_assets
    report = {
        "asset_count": total_assets,
        "database_integrity": snapshot["integrity"],
        "manifest_id": manifest_id,
        "product_count": len(prepared_tuple),
        "replay": replay,
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "total_asset_bytes": total_asset_bytes,
        "writes_planned": writes_planned,
    }
    return _PreparedManifest(
        manifest_id=manifest_id,
        products=prepared_tuple,
        total_asset_bytes=total_asset_bytes,
        replay=replay,
        report=report,
        asset_root=trusted_asset_root,
    )


def preflight_product_material_manifest(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str],
    source_root: str | os.PathLike[str],
    asset_root: str | os.PathLike[str],
) -> dict[str, Any]:
    """Fully validate a v1 manifest without creating a batch or writing files."""

    prepared = _prepare_manifest(
        manifest,
        db_path=db_path,
        source_root=source_root,
        asset_root=asset_root,
    )
    return copy.deepcopy(prepared.report)


def _write_asset_atomic(asset_root: Path, asset: _PreparedAsset) -> Path:
    destination = _ensure_destination_parent(asset_root, asset.stored_relpath)
    if destination.exists() or destination.is_symlink():
        raise ManifestImportError("附件目标在执行期间出现，拒绝覆盖。")
    temporary_path: Path | None = None
    placeholder_created = False
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".manifest-import-", dir=destination.parent)
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as file_object:
            file_object.write(asset.content)
            file_object.flush()
            os.fsync(file_object.fileno())
        placeholder = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(placeholder)
        placeholder_created = True
        os.replace(temporary_path, destination)
        temporary_path = None
        directory_descriptor = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except Exception:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except OSError:
                pass
        if placeholder_created:
            try:
                destination.unlink()
            except OSError:
                pass
        raise
    written = _read_regular_file(destination, size_limit=MAX_ASSET_BYTES, label="写入后的附件")
    if len(written) != asset.size_bytes or hashlib.sha256(written).hexdigest() != asset.sha256:
        try:
            destination.unlink()
        except OSError:
            pass
        raise ManifestImportError("附件原子写入后的校验失败。")
    return destination


def _cleanup_import_files(
    asset_root: Path,
    relpaths: set[str],
    expected_assets: Mapping[str, _PreparedAsset],
) -> list[str]:
    errors: list[str] = []
    for relpath in sorted(relpaths):
        asset = expected_assets.get(relpath)
        if asset is None:
            errors.append(f"回滚返回未知附件路径：{relpath}")
            continue
        try:
            destination = _safe_destination(asset_root, relpath)
            if not destination.exists() and not destination.is_symlink():
                continue
            if destination.is_symlink() or not destination.is_file():
                raise ManifestImportError("回滚目标不是安全普通文件。")
            content = _read_regular_file(destination, size_limit=MAX_ASSET_BYTES, label="回滚附件")
            if len(content) != asset.size_bytes or hashlib.sha256(content).hexdigest() != asset.sha256:
                raise ManifestImportError("回滚附件内容与本批次不一致。")
            destination.unlink()
        except Exception as exc:
            errors.append(f"{relpath}: {exc}")
    return errors


@contextmanager
def _manifest_import_lock(asset_root: Path, manifest_id: str) -> Iterator[None]:
    relpath = PurePosixPath(".manifest-import-locks", f"{manifest_id}.lock").as_posix()
    lock_path = _ensure_destination_parent(asset_root, relpath)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ManifestImportError("Manifest 导入锁不是普通文件。")
        # Wait for the current owner instead of failing the second caller.  The
        # caller must re-run recovery and the complete preflight after it owns
        # the lock; if the first process completed, that becomes a no-write
        # replay, and if it crashed, the durable batch journal is recovered.
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _manifest_batches(snapshot: Mapping[str, Any], manifest_id: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw_batch in snapshot["batches"]:
        batch = dict(raw_batch)
        if str(batch.get("batch_kind") or "") != "product_material_manifest_v1":
            continue
        try:
            summary = json.loads(str(batch.get("summary_json") or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            summary = {}
        if isinstance(summary, dict) and str(summary.get("manifest_id") or "") == manifest_id:
            result.append(batch)
    return result


def _asset_file_unchanged(asset_root: Path, asset: Mapping[str, Any]) -> bool:
    try:
        relpath = str(asset.get("stored_relpath") or "")
        destination = _safe_destination(asset_root, relpath)
        if destination.is_symlink() or not destination.is_file():
            return False
        content = _read_regular_file(destination, size_limit=MAX_ASSET_BYTES, label="回滚附件")
        return (
            len(content) == int(asset.get("size_bytes") or 0)
            and hashlib.sha256(content).hexdigest() == str(asset.get("sha256") or "").lower()
        )
    except (ManifestImportError, OSError, TypeError, ValueError):
        return False


def _recover_interrupted_manifest_batches(
    db_path: Path,
    manifest_id: str,
    *,
    asset_root: Path,
) -> list[int]:
    snapshot = _load_library_snapshot(db_path)
    recovered: list[int] = []
    for batch in _manifest_batches(snapshot, manifest_id):
        status = str(batch.get("status") or "").strip().lower()
        if status in {"completed", "rolled_back"}:
            continue
        if status == "rollback_partial":
            raise ManifestImportError("同一 manifest_id 存在需要人工处理的部分回滚批次。")
        if status not in {"started", "processing", "failed"}:
            raise ManifestImportError(f"同一 manifest_id 存在不可自动恢复的批次状态：{status or 'unknown'}。")
        result = rollback_import_batch(
            db_path,
            int(batch["id"]),
            asset_unchanged=lambda asset: _asset_file_unchanged(asset_root, asset),
        )
        if str(result.get("status") or "") != "rolled_back":
            raise ManifestImportError("未完成批次无法安全全量回滚，已停止自动恢复。")
        recovered.append(int(batch["id"]))
    return recovered


def import_product_material_manifest(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str],
    source_root: str | os.PathLike[str],
    asset_root: str | os.PathLike[str],
    dry_run: bool = False,
    user_id: int | None = None,
    _lock_held: bool = False,
) -> dict[str, Any]:
    """Preflight and, unless dry/replayed, import one complete manifest.

    Every source byte is retained in the prepared in-memory plan before the
    first batch write, closing the ordinary source-file TOCTOU window.
    """

    if dry_run:
        prepared = _prepare_manifest(
            manifest,
            db_path=db_path,
            source_root=source_root,
            asset_root=asset_root,
        )
        return {**copy.deepcopy(prepared.report), "dry_run": True}
    if not _lock_held:
        document, manifest_id = _validated_manifest_document(manifest)
        trusted_source_root = _source_root(source_root)
        trusted_asset_root = _asset_root(asset_root, source_root=trusted_source_root)
        with _manifest_import_lock(trusted_asset_root, manifest_id):
            snapshot_before_recovery = _load_library_snapshot(Path(db_path))
            manifest_batches = _manifest_batches(snapshot_before_recovery, manifest_id)
            recovered_batch_ids = _recover_interrupted_manifest_batches(
                Path(db_path),
                manifest_id,
                asset_root=trusted_asset_root,
            )
            has_rolled_back_batch = any(
                str(batch.get("status") or "").strip().lower() == "rolled_back"
                for batch in manifest_batches
            )
            if not recovered_batch_ids and not has_rolled_back_batch:
                return import_product_material_manifest(
                    document,
                    db_path=db_path,
                    source_root=trusted_source_root,
                    asset_root=trusted_asset_root,
                    dry_run=False,
                    user_id=user_id,
                    _lock_held=True,
                )
            recovery_plan = _prepare_manifest(
                document,
                db_path=db_path,
                source_root=trusted_source_root,
                asset_root=trusted_asset_root,
                allow_existing_destinations=True,
            )
            if recovery_plan.replay:
                return {
                    **copy.deepcopy(recovery_plan.report),
                    "dry_run": False,
                    "recovered_batch_ids": recovered_batch_ids,
                }
            referenced_paths = {
                str(asset.get("stored_relpath") or "")
                for asset in _load_library_snapshot(Path(db_path))["assets"]
            }
            expected_assets = {
                asset.stored_relpath: asset
                for product in recovery_plan.products
                for asset in product.assets
            }
            orphan_paths = set(expected_assets) - referenced_paths
            cleanup_errors = _cleanup_import_files(
                recovery_plan.asset_root,
                orphan_paths,
                expected_assets,
            )
            if cleanup_errors:
                raise ManifestImportError(
                    "未完成批次的孤儿附件无法安全回收：" + "；".join(cleanup_errors)
                )
            result = import_product_material_manifest(
                document,
                db_path=db_path,
                source_root=trusted_source_root,
                asset_root=trusted_asset_root,
                dry_run=False,
                user_id=user_id,
                _lock_held=True,
            )
            result["recovered_batch_ids"] = recovered_batch_ids
            return result

    prepared = _prepare_manifest(
        manifest,
        db_path=db_path,
        source_root=source_root,
        asset_root=asset_root,
    )
    if prepared.replay:
        return {**copy.deepcopy(prepared.report), "dry_run": False}
    database_path = Path(db_path)
    batch: dict[str, Any] | None = None
    created_relpaths: set[str] = set()
    expected_assets = {
        asset.stored_relpath: asset for product in prepared.products for asset in product.assets
    }
    try:
        batch = create_import_batch(
            database_path,
            batch_token=f"manifest-v1-{prepared.manifest_id[:48]}-{secrets.token_hex(4)}",
            batch_kind="product_material_manifest_v1",
            source_workbook_name="manifest-v1.json",
            status="started",
            created_by_user_id=user_id,
            summary=prepared.report,
            log_text="Manifest v1 全量预检通过，开始内部迁移导入。",
        )
        batch_id = int(batch["id"])
        created_products: list[dict[str, Any]] = []
        created_assets: list[dict[str, Any]] = []
        for product in prepared.products:
            created_product = create_product_for_import(
                database_path,
                import_batch_id=batch_id,
                manifest_id=prepared.manifest_id,
                source_item_id=product.source_item_id,
                keycode=product.keycode,
                barcode=product.barcode,
                name_zh=product.name_zh,
                name_en=product.name_en,
                material=product.material,
                price=product.price,
                lifecycle_status=product.lifecycle_status,
                category_id=product.category_id,
                category_source="ai",
                public_fields=list(product.public_fields) if product.public_fields is not None else None,
                source_sha256=product.source_sha256,
                user_id=user_id,
            )
            created_products.append(created_product)
            product_id = int(created_product["id"])
            for asset in product.assets:
                _write_asset_atomic(prepared.asset_root, asset)
                created_relpaths.add(asset.stored_relpath)
                created_asset = add_asset_for_import(
                    database_path,
                    import_batch_id=batch_id,
                    manifest_id=prepared.manifest_id,
                    source_item_id=asset.source_item_id,
                    product_id=product_id,
                    asset_type=asset.asset_type,
                    original_name=asset.original_name,
                    stored_relpath=asset.stored_relpath,
                    sha256=asset.sha256,
                    mimetype=asset.mimetype,
                    size_bytes=asset.size_bytes,
                    uploaded_by_user_id=user_id,
                )
                if bool(created_asset.get("reused")):
                    raise ManifestImportError("新产品导入意外复用了既有附件，拒绝继续。")
                created_assets.append(created_asset)
        completed_summary = {
            **prepared.report,
            "status": "completed",
            "writes_completed": 1 + len(created_products) + len(created_assets),
        }
        update_import_batch(
            database_path,
            batch_id,
            status="completed",
            summary=completed_summary,
            log_text="Manifest v1 内部迁移导入完成。",
        )
        integrity = _load_library_snapshot(database_path)["integrity"]
        return {
            **completed_summary,
            "batch_id": batch_id,
            "database_integrity": integrity,
            "dry_run": False,
            "product_ids": [int(product["id"]) for product in created_products],
            "asset_ids": [int(asset["id"]) for asset in created_assets],
        }
    except BaseException as original_error:
        cleanup_relpaths: set[str] = set()
        rollback_error: BaseException | None = None
        rollback_result: dict[str, Any] | None = None
        if batch is not None and batch.get("id") is not None:
            try:
                rollback_result = rollback_import_batch(
                    database_path,
                    int(batch["id"]),
                    asset_unchanged=lambda asset: _asset_file_unchanged(
                        prepared.asset_root,
                        asset,
                    ),
                )
                cleanup_relpaths.update(
                    str(path)
                    for path in rollback_result.get("asset_relpaths", [])
                    if str(path)
                )
            except BaseException as exc:
                rollback_error = exc
        if rollback_result is not None and rollback_result.get("status") == "rolled_back":
            cleanup_relpaths.update(created_relpaths)
        elif rollback_result is not None:
            try:
                referenced = {
                    str(asset.get("stored_relpath") or "")
                    for asset in _load_library_snapshot(database_path)["assets"]
                }
                cleanup_relpaths.update(created_relpaths - referenced)
            except BaseException as exc:
                rollback_error = rollback_error or exc
        cleanup_errors = _cleanup_import_files(prepared.asset_root, cleanup_relpaths, expected_assets)
        if rollback_error is None and rollback_result is not None and rollback_result.get("status") == "rolled_back":
            try:
                _load_library_snapshot(database_path)
            except BaseException as exc:
                rollback_error = exc
        if rollback_error is not None or cleanup_errors or (
            rollback_result is not None and rollback_result.get("status") != "rolled_back"
        ):
            details: list[str] = []
            if rollback_error is not None:
                details.append(f"数据库回滚失败：{rollback_error}")
            if rollback_result is not None and rollback_result.get("status") != "rolled_back":
                details.append(f"数据库回滚状态：{rollback_result.get('status')}")
            details.extend(cleanup_errors)
            raise ManifestImportError(
                f"导入失败且补偿回滚不完整：{original_error}；" + "；".join(details)
            ) from original_error
        if isinstance(original_error, (KeyboardInterrupt, SystemExit)):
            raise
        raise ManifestImportError(f"导入失败，已回滚数据库和本批次附件：{original_error}") from original_error


__all__ = [
    "ManifestImportError",
    "SCHEMA_VERSION",
    "compute_manifest_id",
    "import_product_material_manifest",
    "preflight_product_material_manifest",
]
