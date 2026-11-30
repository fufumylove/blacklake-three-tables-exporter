"""Local-only candidate product split previews.

This module deliberately stops before candidate import.  It reads a fixed,
verified candidate import batch from a SQLite *snapshot* (or a gated JSON test
snapshot), renders source-document pages through the existing trend-document
safety boundary, and emits deterministic crop proposals.  Every proposal
requires human review: source-object boxes and whitespace cuts are structural
hints, not a semantic product detector.

SQLite is opened with ``mode=ro``, ``immutable=1`` and ``query_only``; this
module does not import ``candidate_store`` or run schema creation.  Its only
writes are beneath a new, explicitly supplied output directory that must live
outside the repository, portal runtime, and production runtime roots.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import unicodedata
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from portal_tools.product_matcher.documents import (
    SUPPORTED_EXTENSIONS,
    PreparedTrendDocument,
    prepare_trend_document,
)


PREVIEW_SCHEMA_VERSION = 1
SPLITTER_VERSION = "whitespace-xycut-v1"
STRUCTURE_AUDIT_VERSION = "source-structure-audit-v1"
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
MAX_STRUCTURE_AUDIT_BYTES = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_SNAPSHOT_NODES = 100_000
MAX_SNAPSHOT_DEPTH = 16
DEFAULT_MAX_FILE_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_PAGES = 80
DEFAULT_MAX_PROPOSALS_PER_PAGE = 64
_REPO_ROOT = Path(__file__).resolve().parents[2]
_PRODUCTION_RUNTIME_ROOT = Path("/var/lib/local-tools-portal")
_DATABASE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
_SNAPSHOT_SUFFIXES = frozenset(
    {".db", ".sqlite", ".sqlite3", ".json", ".jsonl"}
)
EXPECTED_PARENT_IMPORT_BATCH_ID = "ef5b7b0a-d5e7-4c9b-bf2b-5a0c3a8a2194"
EXPECTED_PARENT_MANIFEST_HASH = (
    "b639fa84ef57d8be49ec518b7602ec74d21d863e755c98dbb716ebbc0b5ac5ff"
)
PARENT_GATE_VERSION = "candidate-parent-set-v1"
EXPECTED_PARENT_SET_SHA256 = (
    "4c495e0b4dbf947f7c73e33fd739103e29e53ca7082306c0fd847641d52b7cfd"
)
EXPECTED_PARENT_ROW_COUNT = 124
_PAGE_SOURCE_RE = re.compile(
    r"^(?P<document>.+\.(?:pdf|pptx?|docx?|xlsx?))\s*"
    r"(?:[-_\u2013\u2014]\s*)?\u7b2c\s*(?P<page>[1-9][0-9]*)\s*\u9875"
    r"(?:\.[A-Za-z0-9]+)?$",
    re.IGNORECASE,
)
_S27_NONPRODUCT_TABLE_MEDIA = frozenset(
    {
        "image33.png",
        "image36.png",
        "image42.png",
        "image43.png",
        "image50.png",
        "image55.png",
        "image56.png",
    }
)


class CandidateSplitPreviewError(RuntimeError):
    """A preview input or output boundary was unsafe or invalid."""


@dataclass(frozen=True)
class SnapshotReference:
    candidate_id: str
    original_name: str
    document_name: str
    page_number: int


@dataclass(frozen=True)
class ParentGate:
    parent_import_batch_id: str
    parent_manifest_hash: str
    parent_set_sha256: str
    parent_row_count: int


@dataclass(frozen=True)
class CandidateSnapshot:
    original_name: str
    sha256: str
    size_bytes: int
    snapshot_kind: str
    references: tuple[SnapshotReference, ...]
    parent_gate: ParentGate


@dataclass(frozen=True)
class StructureAuditPage:
    source_name: str
    page_number: int
    assessment: str
    assessment_reason: str
    regions: tuple[tuple[float, float, float, float, str], ...]


@dataclass(frozen=True)
class StructureAudit:
    original_name: str
    sha256: str
    pages_by_source: Mapping[str, tuple[StructureAuditPage, ...]]


@dataclass(frozen=True)
class PreparedPreviewPages:
    page_paths: tuple[Path, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class CropRegion:
    left: int
    top: int
    right: int
    bottom: int
    confidence: float
    split_score: float
    fallback: bool = False
    confidence_basis: str = "layout_whitespace_gutters_only"
    structure_ref: str = ""
    source_structure_assessment: str = ""
    assessment_reason: str = ""

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


PagePreparer = Callable[[Path, Path, int, int], PreparedPreviewPages]


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_regular_file(
    value: str | os.PathLike[str],
    *,
    label: str,
    max_bytes: int,
    suffixes: frozenset[str] | set[str] | None = None,
) -> Path:
    raw = Path(value).expanduser()
    try:
        metadata = os.lstat(raw)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise CandidateSplitPreviewError(f"{label}\u5fc5\u987b\u662f\u975e\u7b26\u53f7\u94fe\u63a5\u666e\u901a\u6587\u4ef6\u3002")
        resolved = raw.resolve(strict=True)
        current = resolved.stat()
    except CandidateSplitPreviewError:
        raise
    except OSError as exc:
        raise CandidateSplitPreviewError(f"{label}\u4e0d\u5b58\u5728\u6216\u65e0\u6cd5\u8bfb\u53d6\u3002") from exc
    if not stat.S_ISREG(current.st_mode):
        raise CandidateSplitPreviewError(f"{label}\u5fc5\u987b\u662f\u666e\u901a\u6587\u4ef6\u3002")
    size = int(current.st_size)
    if size < 1:
        raise CandidateSplitPreviewError(f"{label}\u4e0d\u80fd\u662f\u7a7a\u6587\u4ef6\u3002")
    if size > max(int(max_bytes), 1):
        raise CandidateSplitPreviewError(f"{label}\u8d85\u8fc7\u5b89\u5168\u5927\u5c0f\u4e0a\u9650\u3002")
    if suffixes is not None and resolved.suffix.casefold() not in suffixes:
        raise CandidateSplitPreviewError(f"{label}\u6587\u4ef6\u7c7b\u578b\u4e0d\u652f\u6301\u3002")
    return resolved


def _normalized_name(value: object) -> str:
    name = Path(unicodedata.normalize("NFKC", str(value or "")).replace("\\", "/")).name
    return " ".join(name.casefold().split())


def _source_page_from_name(value: object) -> tuple[str, int] | None:
    name = Path(str(value or "").replace("\\", "/")).name.strip()
    match = _PAGE_SOURCE_RE.match(unicodedata.normalize("NFKC", name))
    if match is None:
        return None
    return match.group("document").strip(), int(match.group("page"))


def _candidate_mappings(
    value: object,
    *,
    depth: int = 0,
    budget: list[int] | None = None,
) -> Iterator[Mapping[str, object]]:
    if budget is None:
        budget = [MAX_SNAPSHOT_NODES]
    if depth > MAX_SNAPSHOT_DEPTH:
        raise CandidateSplitPreviewError("\u5019\u9009\u5feb\u7167\u5d4c\u5957\u8fc7\u6df1\u3002")
    budget[0] -= 1
    if budget[0] < 0:
        raise CandidateSplitPreviewError("\u5019\u9009\u5feb\u7167\u8282\u70b9\u6570\u8d85\u8fc7\u5b89\u5168\u4e0a\u9650\u3002")
    if isinstance(value, Mapping):
        candidate_like = "candidate_id" in value or (
            "id" in value
            and any(
                key in value
                for key in ("sources", "assets", "grouping_kind", "content_hash")
            )
        )
        if candidate_like:
            yield value
        for child in value.values():
            yield from _candidate_mappings(child, depth=depth + 1, budget=budget)
    elif isinstance(value, list):
        for child in value:
            yield from _candidate_mappings(child, depth=depth + 1, budget=budget)


def _candidate_names(candidate: Mapping[str, object]) -> list[str]:
    names: list[str] = []

    def add_from(value: object) -> None:
        if isinstance(value, Mapping):
            for key in (
                "original_name",
                "source_name",
                "filename",
                "display_name",
                "document_name",
            ):
                raw = value.get(key)
                if isinstance(raw, str) and raw.strip():
                    names.append(raw.strip())
        elif isinstance(value, str) and value.strip():
            names.append(value.strip())

    add_from(candidate)
    for key in ("sources", "assets"):
        children = candidate.get(key)
        if isinstance(children, list):
            for child in children:
                add_from(child)
    return list(dict.fromkeys(names))


def _snapshot_references(document: object) -> tuple[SnapshotReference, ...]:
    references: list[SnapshotReference] = []
    seen: set[tuple[str, str, int, str]] = set()
    for candidate in _candidate_mappings(document):
        candidate_id = str(candidate.get("candidate_id", candidate.get("id", "")) or "").strip()
        if not candidate_id:
            continue
        for original_name in _candidate_names(candidate):
            parsed = _source_page_from_name(original_name)
            if parsed is None:
                continue
            document_name, page_number = parsed
            key = (
                candidate_id,
                _normalized_name(document_name),
                page_number,
                original_name,
            )
            if key in seen:
                continue
            seen.add(key)
            references.append(
                SnapshotReference(
                    candidate_id=candidate_id,
                    original_name=Path(original_name.replace("\\", "/")).name,
                    document_name=Path(document_name.replace("\\", "/")).name,
                    page_number=page_number,
                )
            )
    return tuple(
        sorted(
            references,
            key=lambda item: (
                _normalized_name(item.document_name),
                item.page_number,
                item.candidate_id,
                item.original_name,
            ),
        )
    )


def _sha256_text(value: object, *, label: str) -> str:
    digest = str(value or "").strip().lower()
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise CandidateSplitPreviewError(f"{label}必须是 64 位小写十六进制 SHA-256。")
    return digest


def _parent_row_payload(row: Mapping[str, object]) -> dict[str, object]:
    """Normalize one v1 parent row without timestamp or mutable status fields."""

    integer_fields = ("asset_id", "source_id", "width", "height", "size_bytes")
    payload: dict[str, object] = {
        "candidate_id": str(row.get("candidate_id") or ""),
        "content_hash": _sha256_text(row.get("content_hash"), label="content_hash"),
        "asset_id": row.get("asset_id"),
        "blob_sha256": _sha256_text(row.get("blob_sha256"), label="blob_sha256"),
        "source_id": row.get("source_id"),
        "source_ref": str(row.get("source_ref") or ""),
        "original_name": str(row.get("original_name") or ""),
        "metadata.sha256": _sha256_text(
            row.get("metadata.sha256"), label="metadata.sha256"
        ),
        "width": row.get("width"),
        "height": row.get("height"),
        "size_bytes": row.get("size_bytes"),
    }
    if not payload["candidate_id"]:
        raise CandidateSplitPreviewError("父候选集合包含空 candidate_id。")
    if not payload["source_ref"] or not payload["original_name"]:
        raise CandidateSplitPreviewError("父候选集合包含空来源字段。")
    for field in integer_fields:
        value = payload[field]
        if isinstance(value, bool):
            raise CandidateSplitPreviewError(f"父候选集合 {field} 字段无效。")
        try:
            normalized = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise CandidateSplitPreviewError(f"父候选集合 {field} 字段无效。") from exc
        minimum = 0 if field in {"width", "height", "size_bytes"} else 1
        if normalized < minimum or normalized != value:
            raise CandidateSplitPreviewError(f"父候选集合 {field} 字段无效。")
        payload[field] = normalized
    if payload["blob_sha256"] != payload["metadata.sha256"]:
        raise CandidateSplitPreviewError("父候选集合 blob 与来源 metadata.sha256 不一致。")
    return payload


def compute_parent_set_sha256(rows: Sequence[Mapping[str, object]]) -> str:
    """Hash the reproducible ``candidate-parent-set-v1`` canonical array."""

    normalized = [_parent_row_payload(row) for row in rows]
    ordered = sorted(normalized, key=lambda row: str(row["candidate_id"]))
    if len({str(row["candidate_id"]) for row in ordered}) != len(ordered):
        raise CandidateSplitPreviewError("父候选集合 candidate_id 不是一对一映射。")
    return hashlib.sha256(_canonical_bytes(ordered)).hexdigest()


def _expected_parent_gate() -> ParentGate:
    return ParentGate(
        parent_import_batch_id=EXPECTED_PARENT_IMPORT_BATCH_ID,
        parent_manifest_hash=EXPECTED_PARENT_MANIFEST_HASH,
        parent_set_sha256=EXPECTED_PARENT_SET_SHA256,
        parent_row_count=EXPECTED_PARENT_ROW_COUNT,
    )


def _assert_parent_gate(actual: ParentGate) -> None:
    expected = _expected_parent_gate()
    if actual != expected:
        raise CandidateSplitPreviewError(
            "候选快照父门禁不匹配；batch、manifest、124 行集合必须全部精确一致。"
        )


def _sqlite_candidate_snapshot(snapshot_path: Path, content: bytes) -> CandidateSnapshot:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(snapshot_path) + suffix)
        try:
            if sidecar.exists() and sidecar.stat().st_size:
                raise CandidateSplitPreviewError(
                    "SQLite 候选快照仍有 WAL/journal，必须先使用已封口的只读副本。"
                )
        except OSError as exc:
            raise CandidateSplitPreviewError("无法验证 SQLite 快照旁路文件。") from exc
    uri = f"{snapshot_path.as_uri()}?mode=ro&immutable=1"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA trusted_schema = OFF")
        table_names = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        required = {
            "candidate_import_batches",
            "candidate_items",
            "candidate_blobs",
            "candidate_item_assets",
            "candidate_sources",
        }
        if not required.issubset(table_names):
            raise CandidateSplitPreviewError("SQLite 候选快照 schema 不完整。")
        batch = connection.execute(
            """
            SELECT id, manifest_hash, status
            FROM candidate_import_batches WHERE id = ?
            """,
            (EXPECTED_PARENT_IMPORT_BATCH_ID,),
        ).fetchone()
        if batch is None:
            raise CandidateSplitPreviewError("SQLite 候选快照缺少固定父导入批次。")
        parent_batch_id = str(batch["id"] or "")
        parent_manifest_hash = _sha256_text(
            batch["manifest_hash"], label="parent manifest_hash"
        )
        if str(batch["status"] or "") != "completed":
            raise CandidateSplitPreviewError("固定父导入批次不是 completed。")
        database_rows = connection.execute(
            """
            SELECT ci.id AS candidate_id,
                   ci.content_hash AS content_hash,
                   a.id AS asset_id,
                   a.blob_sha256 AS blob_sha256,
                   s.id AS source_id,
                   s.source_ref AS source_ref,
                   s.original_name AS original_name,
                   s.metadata_json AS metadata_json,
                   b.width AS width,
                   b.height AS height,
                   b.size_bytes AS size_bytes
            FROM candidate_sources AS s
            JOIN candidate_items AS ci ON ci.id = s.candidate_id
            JOIN candidate_item_assets AS a ON a.candidate_id = ci.id
            JOIN candidate_blobs AS b ON b.sha256 = a.blob_sha256
            WHERE s.import_batch_id = ?
            ORDER BY ci.id
            """,
            (EXPECTED_PARENT_IMPORT_BATCH_ID,),
        ).fetchall()
    except CandidateSplitPreviewError:
        raise
    except sqlite3.Error as exc:
        raise CandidateSplitPreviewError("SQLite 候选快照无法只读校验。") from exc
    finally:
        if "connection" in locals():
            connection.close()

    parent_rows: list[dict[str, object]] = []
    references: list[SnapshotReference] = []
    asset_ids: set[int] = set()
    source_ids: set[int] = set()
    for row in database_rows:
        try:
            metadata = json.loads(str(row["metadata_json"] or "{}"))
        except json.JSONDecodeError as exc:
            raise CandidateSplitPreviewError("候选来源 metadata_json 无效。") from exc
        if not isinstance(metadata, Mapping):
            raise CandidateSplitPreviewError("候选来源 metadata_json 必须是对象。")
        normalized = _parent_row_payload(
            {
                "candidate_id": row["candidate_id"],
                "content_hash": row["content_hash"],
                "asset_id": row["asset_id"],
                "blob_sha256": row["blob_sha256"],
                "source_id": row["source_id"],
                "source_ref": row["source_ref"],
                "original_name": row["original_name"],
                "metadata.sha256": metadata.get("sha256"),
                "width": row["width"],
                "height": row["height"],
                "size_bytes": row["size_bytes"],
            }
        )
        asset_id = int(normalized["asset_id"])
        source_id = int(normalized["source_id"])
        if asset_id in asset_ids or source_id in source_ids:
            raise CandidateSplitPreviewError("父候选集合 asset/source 不是一对一映射。")
        asset_ids.add(asset_id)
        source_ids.add(source_id)
        parent_rows.append(normalized)
        parsed = _source_page_from_name(normalized["original_name"])
        if parsed is not None:
            document_name, page_number = parsed
            references.append(
                SnapshotReference(
                    candidate_id=str(normalized["candidate_id"]),
                    original_name=str(normalized["original_name"]),
                    document_name=document_name,
                    page_number=page_number,
                )
            )
    parent_gate = ParentGate(
        parent_import_batch_id=parent_batch_id,
        parent_manifest_hash=parent_manifest_hash,
        parent_set_sha256=compute_parent_set_sha256(parent_rows),
        parent_row_count=len(parent_rows),
    )
    _assert_parent_gate(parent_gate)
    return CandidateSnapshot(
        original_name=snapshot_path.name,
        sha256=_sha256_bytes(content),
        size_bytes=len(content),
        snapshot_kind="candidate_sqlite_readonly",
        references=tuple(
            sorted(
                references,
                key=lambda item: (
                    _normalized_name(item.document_name),
                    item.page_number,
                    item.candidate_id,
                ),
            )
        ),
        parent_gate=parent_gate,
    )


def _json_parent_gate(document: object) -> ParentGate:
    candidates: list[Mapping[str, object]] = []
    if isinstance(document, Mapping):
        raw = document.get("parent_gate", document)
        if isinstance(raw, Mapping):
            candidates.append(raw)
    elif isinstance(document, list):
        for row in document:
            if not isinstance(row, Mapping):
                continue
            raw = row.get("parent_gate", row)
            if isinstance(raw, Mapping) and "parent_import_batch_id" in raw:
                candidates.append(raw)
    if len(candidates) != 1:
        raise CandidateSplitPreviewError("JSON 候选快照必须包含唯一 parent_gate。")
    gate = candidates[0]
    if str(gate.get("gate_version") or "") != PARENT_GATE_VERSION:
        raise CandidateSplitPreviewError("JSON 候选快照 parent_gate 版本无效。")
    try:
        row_count = int(gate.get("parent_row_count"))  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise CandidateSplitPreviewError("JSON 候选快照 parent_row_count 无效。") from exc
    result = ParentGate(
        parent_import_batch_id=str(gate.get("parent_import_batch_id") or ""),
        parent_manifest_hash=_sha256_text(
            gate.get("parent_manifest_hash"), label="parent_manifest_hash"
        ),
        parent_set_sha256=_sha256_text(
            gate.get("parent_set_sha256"), label="parent_set_sha256"
        ),
        parent_row_count=row_count,
    )
    _assert_parent_gate(result)
    return result


def load_candidate_snapshot(path: str | os.PathLike[str]) -> CandidateSnapshot:
    snapshot_path = _safe_regular_file(
        path,
        label="\u5019\u9009\u5feb\u7167",
        max_bytes=MAX_SNAPSHOT_BYTES,
        suffixes=_SNAPSHOT_SUFFIXES,
    )
    content = snapshot_path.read_bytes()
    suffix = snapshot_path.suffix.casefold()
    if suffix in _DATABASE_SUFFIXES:
        return _sqlite_candidate_snapshot(snapshot_path, content)
    references: tuple[SnapshotReference, ...] = ()
    if suffix == ".json":
        try:
            document = json.loads(content.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise CandidateSplitPreviewError("\u5019\u9009 JSON \u5feb\u7167\u65e0\u6548\u3002") from exc
        references = _snapshot_references(document)
        snapshot_kind = "candidate_json"
    elif suffix == ".jsonl":
        rows: list[object] = []
        try:
            for line_number, line in enumerate(content.decode("utf-8").splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise CandidateSplitPreviewError(
                        f"\u5019\u9009 JSONL \u5feb\u7167\u7b2c {line_number} \u884c\u65e0\u6548\u3002"
                    ) from exc
        except UnicodeError as exc:
            raise CandidateSplitPreviewError("\u5019\u9009 JSONL \u5feb\u7167\u4e0d\u662f UTF-8\u3002") from exc
        references = _snapshot_references(rows)
        snapshot_kind = "candidate_jsonl"
    else:  # pragma: no cover - suffix boundary above is exhaustive.
        raise CandidateSplitPreviewError("候选快照类型不支持。")
    parent_gate = _json_parent_gate(document if suffix == ".json" else rows)
    return CandidateSnapshot(
        original_name=snapshot_path.name,
        sha256=_sha256_bytes(content),
        size_bytes=len(content),
        snapshot_kind=snapshot_kind,
        references=references,
        parent_gate=parent_gate,
    )


def _default_page_preparer(
    source: Path,
    work_dir: Path,
    max_file_bytes: int,
    max_pages: int,
) -> PreparedPreviewPages:
    prepared: PreparedTrendDocument = prepare_trend_document(
        source,
        work_dir,
        max_bytes=max_file_bytes,
        max_pages=max_pages,
    )
    return PreparedPreviewPages(
        page_paths=tuple(prepared.page_paths),
        warnings=tuple(prepared.warnings),
    )


def _normalized_bbox(value: object, *, label: str) -> tuple[float, float, float, float]:
    if not isinstance(value, list) or len(value) != 4:
        raise CandidateSplitPreviewError(f"{label} bbox_normalized 无效。")
    result: list[float] = []
    for item in value:
        if isinstance(item, bool):
            raise CandidateSplitPreviewError(f"{label} bbox_normalized 无效。")
        try:
            number = float(item)
        except (TypeError, ValueError) as exc:
            raise CandidateSplitPreviewError(f"{label} bbox_normalized 无效。") from exc
        if not math.isfinite(number) or number < -0.05 or number > 1.05:
            raise CandidateSplitPreviewError(f"{label} bbox_normalized 超出安全范围。")
        result.append(min(1.0, max(0.0, number)))
    left, top, right, bottom = result
    if right - left < 0.001 or bottom - top < 0.001:
        raise CandidateSplitPreviewError(f"{label} bbox_normalized 面积无效。")
    return left, top, right, bottom


def load_structure_audit(
    path: str | os.PathLike[str],
    *,
    source_files: Sequence[Path],
) -> StructureAudit:
    """Load the optional local structural audit and bind it to source hashes."""

    audit_path = _safe_regular_file(
        path,
        label="源结构审计",
        max_bytes=MAX_STRUCTURE_AUDIT_BYTES,
        suffixes={".json"},
    )
    content = audit_path.read_bytes()
    try:
        document = json.loads(content.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateSplitPreviewError("源结构审计 JSON 无效。") from exc
    if not isinstance(document, Mapping):
        raise CandidateSplitPreviewError("源结构审计根节点必须是对象。")
    scope = document.get("audit_scope")
    if not isinstance(scope, Mapping):
        raise CandidateSplitPreviewError("源结构审计缺少 audit_scope。")
    if str(scope.get("candidate_import_batch_id") or "") != EXPECTED_PARENT_IMPORT_BATCH_ID:
        raise CandidateSplitPreviewError("源结构审计未绑定固定父导入批次。")
    raw_documents = document.get("documents")
    if not isinstance(raw_documents, list):
        raise CandidateSplitPreviewError("源结构审计 documents 无效。")
    by_name: dict[str, Mapping[str, object]] = {}
    for raw_document in raw_documents:
        if not isinstance(raw_document, Mapping):
            raise CandidateSplitPreviewError("源结构审计 document 条目无效。")
        name = _normalized_name(raw_document.get("file_name"))
        if not name or name in by_name:
            raise CandidateSplitPreviewError("源结构审计文档名为空或重复。")
        by_name[name] = raw_document
    if set(by_name) != {_normalized_name(source.name) for source in source_files}:
        raise CandidateSplitPreviewError("源结构审计与本次五份源文档集合不一致。")

    pages_by_source: dict[str, tuple[StructureAuditPage, ...]] = {}
    allowed_assessments = {
        "reliable_source_split",
        "conditional_source_split",
        "already_single_product_family",
        "not_reliable",
    }
    for source in source_files:
        marker = _normalized_name(source.name)
        raw_document = by_name[marker]
        audited_source_hash = _sha256_text(
            raw_document.get("source_file_sha256"), label="audit source_file_sha256"
        )
        if audited_source_hash != _file_sha256(source):
            raise CandidateSplitPreviewError(f"源结构审计与 {source.name} 内容哈希不一致。")
        file_type = str(raw_document.get("file_type") or "").casefold()
        row_key = "slides" if file_type == "pptx" else "pages"
        number_key = "slide_number" if file_type == "pptx" else "page_number"
        rows = raw_document.get(row_key)
        if not isinstance(rows, list) or not rows:
            raise CandidateSplitPreviewError(f"源结构审计缺少 {source.name} 页数据。")
        table_media = (
            _S27_NONPRODUCT_TABLE_MEDIA
            if marker == _normalized_name("S27 Lunch & Drink Proposal.pptx")
            else frozenset()
        )
        parsed_pages: list[StructureAuditPage] = []
        seen_page_numbers: set[int] = set()
        for raw_page in rows:
            if not isinstance(raw_page, Mapping):
                raise CandidateSplitPreviewError("源结构审计页条目无效。")
            try:
                page_number = int(raw_page.get(number_key))  # type: ignore[arg-type]
            except (TypeError, ValueError) as exc:
                raise CandidateSplitPreviewError("源结构审计页码无效。") from exc
            if page_number < 1 or page_number in seen_page_numbers:
                raise CandidateSplitPreviewError("源结构审计页码重复或无效。")
            seen_page_numbers.add(page_number)
            assessment = str(raw_page.get("source_split_assessment") or "")
            if assessment not in allowed_assessments:
                raise CandidateSplitPreviewError("源结构审计 assessment 无效。")
            assessment_reason = str(raw_page.get("assessment_reason") or "").strip()
            if not assessment_reason:
                raise CandidateSplitPreviewError("源结构审计 assessment_reason 为空。")
            regions: list[tuple[float, float, float, float, str]] = []
            if assessment in {"reliable_source_split", "conditional_source_split"}:
                if file_type == "pptx":
                    objects = raw_page.get("shapes")
                    if not isinstance(objects, list):
                        raise CandidateSplitPreviewError("PPTX 结构审计 shapes 无效。")
                    for object_index, item in enumerate(objects, 1):
                        if not isinstance(item, Mapping) or item.get("shape_type") != "pic":
                            continue
                        if str(item.get("media_basename") or "") in table_media:
                            continue
                        media = item.get("media")
                        if not isinstance(media, Mapping):
                            continue
                        digest = _sha256_text(
                            media.get("sha256"), label="PPTX audit media sha256"
                        )
                        bbox = _normalized_bbox(
                            item.get("bbox_normalized"),
                            label=f"{source.name} slide {page_number} shape {object_index}",
                        )
                        regions.append((*bbox, f"pptx-media:{digest}"))
                else:
                    objects = raw_page.get("images")
                    if not isinstance(objects, list):
                        raise CandidateSplitPreviewError("PDF 结构审计 images 无效。")
                    for object_index, item in enumerate(objects, 1):
                        if not isinstance(item, Mapping):
                            raise CandidateSplitPreviewError("PDF 结构审计 image 条目无效。")
                        digest = _sha256_text(
                            item.get("stream_sha256"), label="PDF audit stream_sha256"
                        )
                        bbox = _normalized_bbox(
                            item.get("bbox_normalized"),
                            label=f"{source.name} page {page_number} image {object_index}",
                        )
                        regions.append((*bbox, f"pdf-stream:{digest}"))
            deduplicated: list[tuple[float, float, float, float, str]] = []
            seen_regions: set[tuple[float, float, float, float, str]] = set()
            for region in regions:
                key = (
                    round(region[0], 6),
                    round(region[1], 6),
                    round(region[2], 6),
                    round(region[3], 6),
                    region[4],
                )
                if key in seen_regions:
                    continue
                seen_regions.add(key)
                deduplicated.append(region)
            parsed_pages.append(
                StructureAuditPage(
                    source_name=source.name,
                    page_number=page_number,
                    assessment=assessment,
                    assessment_reason=assessment_reason,
                    regions=tuple(deduplicated),
                )
            )
        pages_by_source[marker] = tuple(
            sorted(parsed_pages, key=lambda item: item.page_number)
        )
    return StructureAudit(
        original_name=audit_path.name,
        sha256=_sha256_bytes(content),
        pages_by_source=pages_by_source,
    )


def _regions_from_structure_audit(
    page: Image.Image,
    audit_page: StructureAuditPage,
    *,
    max_regions: int,
) -> list[CropRegion]:
    if audit_page.assessment == "already_single_product_family":
        return [
            CropRegion(
                0,
                0,
                page.width,
                page.height,
                0.72,
                1.0,
                False,
                "manually_reviewed_single_product_family_page",
                "page-family",
                audit_page.assessment,
                audit_page.assessment_reason,
            )
        ]
    if audit_page.assessment in {"reliable_source_split", "conditional_source_split"}:
        base_confidence = (
            0.78 if audit_page.assessment == "reliable_source_split" else 0.55
        )
        regions: list[CropRegion] = []
        for left, top, right, bottom, structure_ref in audit_page.regions[:max_regions]:
            left_px = max(0, min(page.width - 1, int(math.floor(left * page.width))))
            top_px = max(0, min(page.height - 1, int(math.floor(top * page.height))))
            right_px = max(left_px + 1, min(page.width, int(math.ceil(right * page.width))))
            bottom_px = max(top_px + 1, min(page.height, int(math.ceil(bottom * page.height))))
            regions.append(
                CropRegion(
                    left_px,
                    top_px,
                    right_px,
                    bottom_px,
                    base_confidence,
                    1.0,
                    False,
                    "source_object_bbox_not_semantic_product_boundary",
                    structure_ref,
                    audit_page.assessment,
                    audit_page.assessment_reason,
                )
            )
        if regions:
            return regions
    fallback = propose_product_regions(page, max_regions=max_regions)
    return [
        CropRegion(
            region.left,
            region.top,
            region.right,
            region.bottom,
            min(region.confidence, 0.35),
            region.split_score,
            True,
            "layout_fallback_source_structure_not_reliable",
            "",
            audit_page.assessment,
            audit_page.assessment_reason,
        )
        for region in fallback
    ]


def _image_rgb(path: Path, *, root: Path | None = None) -> Image.Image:
    try:
        resolved = path.resolve(strict=True)
        metadata = os.lstat(path)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise CandidateSplitPreviewError("\u6e32\u67d3\u9875\u4e0d\u662f\u5b89\u5168\u666e\u901a\u56fe\u7247\u3002")
        if root is not None:
            resolved.relative_to(root.resolve(strict=True))
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(resolved) as image:
                width, height = image.size
                if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                    raise CandidateSplitPreviewError("\u6e32\u67d3\u9875\u50cf\u7d20\u8d85\u8fc7\u5b89\u5168\u4e0a\u9650\u3002")
                image.seek(0)
                return ImageOps.exif_transpose(image).convert("RGB")
    except CandidateSplitPreviewError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, UnidentifiedImageError, OSError, ValueError) as exc:
        raise CandidateSplitPreviewError("\u6e32\u67d3\u9875\u4e0d\u662f\u53ef\u9a8c\u8bc1\u7684\u5b89\u5168\u56fe\u7247\u3002") from exc


def _runs(values: np.ndarray) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    start: int | None = None
    for index, value in enumerate(values.tolist()):
        if bool(value) and start is None:
            start = index
        elif not bool(value) and start is not None:
            result.append((start, index))
            start = None
    if start is not None:
        result.append((start, len(values)))
    return result


def _best_gutter(
    mask: np.ndarray,
    rect: tuple[int, int, int, int],
    *,
    axis: int,
) -> tuple[int, int, float] | None:
    left, top, right, bottom = rect
    sub = mask[top:bottom, left:right]
    if sub.size == 0:
        return None
    axis_length = sub.shape[1] if axis == 0 else sub.shape[0]
    orthogonal = sub.shape[0] if axis == 0 else sub.shape[1]
    if axis_length < 160 or orthogonal < 80:
        return None
    occupancy = sub.mean(axis=0 if axis == 0 else 1)
    blank = occupancy <= 0.006
    min_gap = max(8, int(axis_length * 0.018))
    edge = max(12, int(axis_length * 0.07))
    total_foreground = int(sub.sum())
    if total_foreground < 200:
        return None
    best: tuple[int, int, float] | None = None
    for start, end in _runs(blank):
        if end - start < min_gap or start < edge or end > axis_length - edge:
            continue
        if axis == 0:
            before = int(sub[:, :start].sum())
            after = int(sub[:, end:].sum())
            before_extent = start
            after_extent = axis_length - end
        else:
            before = int(sub[:start, :].sum())
            after = int(sub[end:, :].sum())
            before_extent = start
            after_extent = axis_length - end
        if min(before, after) < max(100, int(total_foreground * 0.04)):
            continue
        if min(before_extent, after_extent) < max(70, int(axis_length * 0.14)):
            continue
        balance = min(before, after) / max(before, after)
        score = min(1.0, (end - start) / max(axis_length * 0.08, 1.0))
        score = 0.65 * score + 0.35 * balance
        absolute_start = (left if axis == 0 else top) + start
        absolute_end = (left if axis == 0 else top) + end
        candidate = (absolute_start, absolute_end, float(score))
        if best is None or candidate[2] > best[2]:
            best = candidate
    return best


def _tight_bbox(
    mask: np.ndarray,
    rect: tuple[int, int, int, int],
) -> tuple[int, int, int, int] | None:
    left, top, right, bottom = rect
    sub = mask[top:bottom, left:right]
    ys, xs = np.where(sub)
    if len(xs) < 25 or len(ys) < 25:
        return None
    result = (
        left + int(xs.min()),
        top + int(ys.min()),
        left + int(xs.max()) + 1,
        top + int(ys.max()) + 1,
    )
    pad_x = max(4, int((result[2] - result[0]) * 0.025))
    pad_y = max(4, int((result[3] - result[1]) * 0.025))
    return (
        max(0, result[0] - pad_x),
        max(0, result[1] - pad_y),
        min(mask.shape[1], result[2] + pad_x),
        min(mask.shape[0], result[3] + pad_y),
    )


def propose_product_regions(
    image: Image.Image,
    *,
    max_regions: int = DEFAULT_MAX_PROPOSALS_PER_PAGE,
) -> list[CropRegion]:
    """Return deterministic layout proposals; every result still needs review."""

    if isinstance(max_regions, bool) or not 1 <= int(max_regions) <= 256:
        raise CandidateSplitPreviewError("\u5355\u9875\u88c1\u526a\u63d0\u6848\u4e0a\u9650\u5fc5\u987b\u5728 1 \u5230 256 \u4e4b\u95f4\u3002")
    source = image.convert("RGB")
    width, height = source.size
    if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
        raise CandidateSplitPreviewError("\u5019\u9009\u9875\u56fe\u7247\u5c3a\u5bf8\u65e0\u6548\u6216\u8fc7\u5927\u3002")
    analysis = source.copy()
    scale = min(1.0, 1600.0 / max(width, height))
    if scale < 1.0:
        analysis.thumbnail((max(1, int(width * scale)), max(1, int(height * scale))))
    array = np.asarray(analysis, dtype=np.int16)
    border = np.concatenate(
        [
            array[: max(1, array.shape[0] // 100), :, :].reshape(-1, 3),
            array[-max(1, array.shape[0] // 100) :, :, :].reshape(-1, 3),
            array[:, : max(1, array.shape[1] // 100), :].reshape(-1, 3),
            array[:, -max(1, array.shape[1] // 100) :, :].reshape(-1, 3),
        ],
        axis=0,
    )
    background = np.median(border, axis=0)
    distance = np.max(np.abs(array - background), axis=2)
    mask = distance >= 18
    # Keep dark text visible even when the sampled page border is not pure white.
    luminance = array.mean(axis=2)
    mask |= luminance < min(220.0, float(np.mean(background)) - 24.0)
    root = _tight_bbox(mask, (0, 0, mask.shape[1], mask.shape[0]))
    if root is None:
        return [CropRegion(0, 0, width, height, 0.05, 0.0, True)]

    leaves: list[tuple[tuple[int, int, int, int], list[float]]] = []

    def split(rect: tuple[int, int, int, int], scores: list[float], depth: int) -> None:
        if len(leaves) >= int(max_regions) or depth >= 8:
            leaves.append((rect, scores))
            return
        vertical = _best_gutter(mask, rect, axis=0)
        horizontal = _best_gutter(mask, rect, axis=1)
        choices = [
            ("vertical", vertical),
            ("horizontal", horizontal),
        ]
        choices = [choice for choice in choices if choice[1] is not None]
        if not choices or len(leaves) + 2 > int(max_regions):
            leaves.append((rect, scores))
            return
        direction, gutter = max(choices, key=lambda item: item[1][2])  # type: ignore[index]
        assert gutter is not None
        start, end, score = gutter
        left, top, right, bottom = rect
        if direction == "vertical":
            first = (left, top, start, bottom)
            second = (end, top, right, bottom)
        else:
            first = (left, top, right, start)
            second = (left, end, right, bottom)
        split(first, [*scores, score], depth + 1)
        split(second, [*scores, score], depth + 1)

    split(root, [], 0)
    tight: list[tuple[tuple[int, int, int, int], list[float]]] = []
    for rect, scores in leaves:
        item = _tight_bbox(mask, rect)
        if item is None:
            continue
        if item[2] - item[0] < 35 or item[3] - item[1] < 35:
            continue
        tight.append((item, scores))
    if not tight:
        tight = [(root, [])]

    inverse = 1.0 / scale
    result: list[CropRegion] = []
    for rect, scores in sorted(tight, key=lambda item: (item[0][1], item[0][0])):
        left = max(0, int(round(rect[0] * inverse)))
        top = max(0, int(round(rect[1] * inverse)))
        right = min(width, int(round(rect[2] * inverse)))
        bottom = min(height, int(round(rect[3] * inverse)))
        if right <= left or bottom <= top:
            continue
        split_score = sum(scores) / len(scores) if scores else 0.0
        fallback = len(tight) == 1
        confidence = 0.28 if fallback else min(0.82, 0.48 + 0.32 * split_score)
        result.append(
            CropRegion(
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                confidence=round(float(confidence), 3),
                split_score=round(float(split_score), 3),
                fallback=fallback,
            )
        )
    return result or [CropRegion(0, 0, width, height, 0.05, 0.0, True)]


def _safe_relpath(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise CandidateSplitPreviewError("\u9884\u89c8\u8f93\u51fa\u76f8\u5bf9\u8def\u5f84\u65e0\u6548\u3002")
    return path.as_posix()


def _write_png(image: Image.Image, root: Path, relative: str) -> tuple[str, str]:
    safe_relative = _safe_relpath(relative)
    destination = root.joinpath(*PurePosixPath(safe_relative).parts)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    image.save(destination, format="PNG", optimize=False)
    return safe_relative, _file_sha256(destination)


def _snapshot_matches(
    snapshot: CandidateSnapshot,
    *,
    source_name: str,
    page_number: int,
) -> list[SnapshotReference]:
    marker = _normalized_name(source_name)
    return [
        item
        for item in snapshot.references
        if _normalized_name(item.document_name) == marker
        and item.page_number == page_number
    ]


def _forbidden_output_roots(extra: Sequence[Path] = ()) -> tuple[Path, ...]:
    roots = [_REPO_ROOT, _REPO_ROOT / ".runtime", _PRODUCTION_RUNTIME_ROOT, *extra]
    result: list[Path] = []
    for root in roots:
        try:
            resolved = root.expanduser().resolve(strict=False)
        except OSError:
            continue
        if resolved not in result:
            result.append(resolved)
    return tuple(result)


def validate_output_directory(
    output_dir: str | os.PathLike[str],
    *,
    forbidden_roots: Sequence[Path] = (),
) -> Path:
    raw = Path(output_dir).expanduser()
    if raw.name in {"", ".", ".."}:
        raise CandidateSplitPreviewError("\u5fc5\u987b\u663e\u5f0f\u6307\u5b9a\u65b0\u7684\u9884\u89c8\u8f93\u51fa\u76ee\u5f55\u3002")
    if raw.exists() or raw.is_symlink():
        raise CandidateSplitPreviewError("\u9884\u89c8\u8f93\u51fa\u76ee\u5f55\u5df2\u5b58\u5728\uff1b\u4e3a\u907f\u514d\u8986\u76d6\u672c\u6b21\u5df2\u4e2d\u6b62\u3002")
    try:
        parent = raw.parent.resolve(strict=True)
        parent_metadata = os.lstat(parent)
    except OSError as exc:
        raise CandidateSplitPreviewError("\u9884\u89c8\u8f93\u51fa\u76ee\u5f55\u7684\u7236\u76ee\u5f55\u4e0d\u5b58\u5728\u6216\u4e0d\u5b89\u5168\u3002") from exc
    if not stat.S_ISDIR(parent_metadata.st_mode):
        raise CandidateSplitPreviewError("\u9884\u89c8\u8f93\u51fa\u7236\u8def\u5f84\u5fc5\u987b\u662f\u76ee\u5f55\u3002")
    target = parent / raw.name
    for forbidden in _forbidden_output_roots(forbidden_roots):
        if target == forbidden or forbidden in target.parents:
            raise CandidateSplitPreviewError(
                "\u9884\u89c8\u8f93\u51fa\u4e0d\u80fd\u4f4d\u4e8e\u4ee3\u7801\u5e93\u6216 portal runtime \u5185\u3002"
            )
    return target


def _proposal_reasons(
    region: CropRegion,
    matches: Sequence[SnapshotReference],
) -> list[str]:
    reasons = [
        "automated_layout_proposal",
        "semantic_product_boundary_not_verified",
    ]
    if region.fallback:
        reasons.append("single_region_fallback")
    if region.confidence < 0.7:
        reasons.append("low_layout_confidence")
    if not matches:
        reasons.append("snapshot_lineage_not_found")
    elif len(matches) > 1:
        reasons.append("ambiguous_snapshot_lineage")
    return reasons


def _overlay(image: Image.Image, regions: Sequence[CropRegion]) -> Image.Image:
    result = image.copy().convert("RGB")
    draw = ImageDraw.Draw(result)
    stroke = max(2, int(max(result.size) / 500))
    for index, region in enumerate(regions, 1):
        color = (220, 38, 38) if region.confidence < 0.7 else (5, 150, 105)
        draw.rectangle(
            (region.left, region.top, region.right - 1, region.bottom - 1),
            outline=color,
            width=stroke,
        )
        label = f"{index}  {region.confidence:.2f}"
        text_box = draw.textbbox((region.left, region.top), label)
        label_height = text_box[3] - text_box[1] + 6
        label_width = text_box[2] - text_box[0] + 8
        label_top = max(0, region.top - label_height)
        draw.rectangle(
            (region.left, label_top, region.left + label_width, label_top + label_height),
            fill=color,
        )
        draw.text((region.left + 4, label_top + 3), label, fill=(255, 255, 255))
    return result


def _write_html(root: Path, manifest: Mapping[str, object]) -> None:
    sections: list[str] = []
    for source in manifest.get("sources", []):
        if not isinstance(source, Mapping):
            continue
        source_name = html.escape(str(source.get("original_name") or ""))
        pages: list[str] = []
        for page in source.get("pages", []):
            if not isinstance(page, Mapping):
                continue
            overlay = html.escape(str(page.get("overlay_relpath") or ""), quote=True)
            cards: list[str] = []
            for proposal in page.get("proposals", []):
                if not isinstance(proposal, Mapping):
                    continue
                crop = html.escape(str(proposal.get("crop_relpath") or ""), quote=True)
                proposal_id = html.escape(str(proposal.get("proposal_id") or ""))
                confidence = float(proposal.get("confidence") or 0.0)
                reasons = ", ".join(
                    html.escape(str(item)) for item in proposal.get("review_reasons", [])
                )
                cards.append(
                    "<article><img loading='lazy' src='{}' alt='{}'>"
                    "<p><strong>{:.2f}</strong> review_required</p><small>{}</small></article>".format(
                        crop, proposal_id, confidence, reasons
                    )
                )
            pages.append(
                "<section><h3>Page {}</h3><a href='{}'><img class='overlay' src='{}' "
                "alt='page overlay'></a><div class='grid'>{}</div></section>".format(
                    int(page.get("page_number") or 0), overlay, overlay, "".join(cards)
                )
            )
        sections.append(f"<section><h2>{source_name}</h2>{''.join(pages)}</section>")
    body = "".join(sections)
    document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Candidate split preview</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:24px;background:#f6f7f9;color:#18212f}}
main{{max-width:1400px;margin:auto}}.notice{{padding:14px;background:#fff4d6;border:1px solid #e9c46a;border-radius:10px}}
.overlay{{max-width:min(100%,1000px);height:auto;border:1px solid #ccd2da}}.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px}}
article{{background:white;border:1px solid #d9dee5;border-radius:10px;padding:10px}}article img{{width:100%;height:180px;object-fit:contain;background:#fafafa}}
small{{word-break:break-word;color:#596579}}section{{margin:28px 0}}
</style></head><body><main><h1>Candidate split preview</h1>
<p class="notice">\u6240\u6709\u88c1\u526a\u4ec5\u662f\u7248\u5f0f\u63d0\u6848\uff0creview_required=true\uff1b\u672a\u8bfb\u5199\u5019\u9009\u6570\u636e\u5e93\uff0c\u4e0d\u5f97\u81ea\u52a8\u5bfc\u5165\u3002</p>{body}</main></body></html>"""
    (root / "index.html").write_text(document, encoding="utf-8")


def build_candidate_split_preview(
    *,
    snapshot_path: str | os.PathLike[str],
    source_paths: Sequence[str | os.PathLike[str]],
    output_dir: str | os.PathLike[str],
    expected_source_count: int = 5,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_proposals_per_page: int = DEFAULT_MAX_PROPOSALS_PER_PAGE,
    page_preparer: PagePreparer = _default_page_preparer,
    forbidden_output_roots: Sequence[Path] = (),
) -> dict[str, Any]:
    """Build a new preview directory without opening a product database."""

    if isinstance(expected_source_count, bool) or int(expected_source_count) < 1:
        raise CandidateSplitPreviewError("\u6e90\u6587\u6863\u6570\u91cf\u9884\u671f\u503c\u65e0\u6548\u3002")
    sources_input = list(source_paths)
    if len(sources_input) != int(expected_source_count):
        raise CandidateSplitPreviewError(
            f"\u672c\u6b21 split preview \u9700\u8981 {int(expected_source_count)} \u4efd\u6e90\u6587\u6863\uff0c\u5b9e\u9645\u6536\u5230 {len(sources_input)} \u4efd\u3002"
        )
    if not callable(page_preparer):
        raise CandidateSplitPreviewError("\u9875\u9762\u51c6\u5907\u5668\u4e0d\u53ef\u8c03\u7528\u3002")
    snapshot = load_candidate_snapshot(snapshot_path)
    source_files = [
        _safe_regular_file(
            path,
            label=f"\u7b2c {index} \u4efd\u6e90\u6587\u6863",
            max_bytes=max_file_bytes,
            suffixes=SUPPORTED_EXTENSIONS,
        )
        for index, path in enumerate(sources_input, 1)
    ]
    source_hashes = [_file_sha256(path) for path in source_files]
    if len(set(source_hashes)) != len(source_hashes):
        raise CandidateSplitPreviewError("\u4e94\u4efd\u6e90\u6587\u6863\u5305\u542b\u5185\u5bb9\u5b8c\u5168\u91cd\u590d\u7684\u6587\u4ef6\u3002")
    normalized_names = [_normalized_name(path.name) for path in source_files]
    if len(set(normalized_names)) != len(normalized_names):
        raise CandidateSplitPreviewError("\u4e94\u4efd\u6e90\u6587\u6863\u5305\u542b\u5927\u5c0f\u5199\u4e0d\u654f\u611f\u91cd\u540d\u3002")
    output = validate_output_directory(
        output_dir, forbidden_roots=forbidden_output_roots
    )
    stage = Path(tempfile.mkdtemp(prefix=".candidate-split-preview-", dir=output.parent))
    os.chmod(stage, 0o700)
    published = False
    try:
        source_entries: list[dict[str, Any]] = []
        total_pages = 0
        total_proposals = 0
        for source_index, (source, source_sha256) in enumerate(
            zip(source_files, source_hashes), 1
        ):
            source_id = f"source-{source_index:02d}-{source_sha256[:12]}"
            work_dir = stage / ".work" / source_id
            prepared = page_preparer(
                source,
                work_dir,
                int(max_file_bytes),
                int(max_pages),
            )
            if not isinstance(prepared, PreparedPreviewPages):
                raise CandidateSplitPreviewError("\u9875\u9762\u51c6\u5907\u5668\u8fd4\u56de\u4e86\u65e0\u6548\u7ed3\u679c\u3002")
            if not prepared.page_paths:
                raise CandidateSplitPreviewError(f"{source.name} \u6ca1\u6709\u53ef\u9884\u89c8\u9875\u3002")
            if len(prepared.page_paths) > int(max_pages):
                raise CandidateSplitPreviewError(f"{source.name} \u8d85\u8fc7\u9875\u6570\u4e0a\u9650\u3002")
            pages: list[dict[str, Any]] = []
            for page_number, page_path in enumerate(prepared.page_paths, 1):
                page = _image_rgb(Path(page_path), root=work_dir)
                page_relpath, page_sha256 = _write_png(
                    page,
                    stage,
                    f"pages/{source_id}/page-{page_number:04d}.png",
                )
                regions = propose_product_regions(
                    page, max_regions=max_proposals_per_page
                )
                matches = _snapshot_matches(
                    snapshot,
                    source_name=source.name,
                    page_number=page_number,
                )
                proposals: list[dict[str, Any]] = []
                for proposal_number, region in enumerate(regions, 1):
                    identity = {
                        "splitter_version": SPLITTER_VERSION,
                        "source_document_sha256": source_sha256,
                        "page_number": page_number,
                        "rendered_page_sha256": page_sha256,
                        "bbox": [region.left, region.top, region.right, region.bottom],
                    }
                    proposal_id = "proposal-" + hashlib.sha256(
                        _canonical_bytes(identity)
                    ).hexdigest()[:24]
                    crop = page.crop(
                        (region.left, region.top, region.right, region.bottom)
                    )
                    crop_relpath, crop_sha256 = _write_png(
                        crop,
                        stage,
                        (
                            f"crops/{source_id}/page-{page_number:04d}/"
                            f"{proposal_number:03d}-{proposal_id}.png"
                        ),
                    )
                    normalized_bbox = [
                        round(region.left / page.width, 6),
                        round(region.top / page.height, 6),
                        round(region.right / page.width, 6),
                        round(region.bottom / page.height, 6),
                    ]
                    proposals.append(
                        {
                            "proposal_id": proposal_id,
                            "proposal_number": proposal_number,
                            "crop_relpath": crop_relpath,
                            "crop_sha256": crop_sha256,
                            "crop_size": {"width": crop.width, "height": crop.height},
                            "bbox_pixels": {
                                "left": region.left,
                                "top": region.top,
                                "right": region.right,
                                "bottom": region.bottom,
                            },
                            "bbox_normalized": normalized_bbox,
                            "confidence": region.confidence,
                            "confidence_basis": "layout_whitespace_gutters_only",
                            "split_score": region.split_score,
                            "review_required": True,
                            "review_reasons": _proposal_reasons(region, matches),
                            "accepted": None,
                            "parent_lineage": {
                                "source_document_id": source_id,
                                "source_document_name": source.name,
                                "source_document_sha256": source_sha256,
                                "source_page_number": page_number,
                                "rendered_page_relpath": page_relpath,
                                "rendered_page_sha256": page_sha256,
                                "snapshot_match_status": (
                                    "unmatched"
                                    if not matches
                                    else "matched"
                                    if len(matches) == 1
                                    else "ambiguous"
                                ),
                                "snapshot_candidates": [
                                    {
                                        "candidate_id": item.candidate_id,
                                        "original_name": item.original_name,
                                    }
                                    for item in matches
                                ],
                            },
                        }
                    )
                overlay_relpath, overlay_sha256 = _write_png(
                    _overlay(page, regions),
                    stage,
                    f"overlays/{source_id}/page-{page_number:04d}.png",
                )
                pages.append(
                    {
                        "page_number": page_number,
                        "rendered_page_relpath": page_relpath,
                        "rendered_page_sha256": page_sha256,
                        "page_size": {"width": page.width, "height": page.height},
                        "overlay_relpath": overlay_relpath,
                        "overlay_sha256": overlay_sha256,
                        "proposal_count": len(proposals),
                        "review_required": True,
                        "proposals": proposals,
                    }
                )
                total_pages += 1
                total_proposals += len(proposals)
            source_entries.append(
                {
                    "source_document_id": source_id,
                    "source_order": source_index,
                    "original_name": source.name,
                    "sha256": source_sha256,
                    "size_bytes": source.stat().st_size,
                    "page_count": len(pages),
                    "warnings": list(prepared.warnings),
                    "pages": pages,
                }
            )
        shutil.rmtree(stage / ".work", ignore_errors=True)
        manifest: dict[str, Any] = {
            "schema_version": PREVIEW_SCHEMA_VERSION,
            "manifest_kind": "candidate_product_split_preview",
            "splitter_version": SPLITTER_VERSION,
            "write_scope": "preview_only_no_database",
            "import_ready": False,
            "review_required": True,
            "review_gate": {
                "all_proposals_require_human_acceptance": True,
                "automatic_candidate_import_allowed": False,
                "semantic_product_grouping_verified": False,
            },
            "candidate_snapshot": {
                "original_name": snapshot.original_name,
                "sha256": snapshot.sha256,
                "size_bytes": snapshot.size_bytes,
                "snapshot_kind": snapshot.snapshot_kind,
                "candidate_reference_count": len(snapshot.references),
            },
            "summary": {
                "source_document_count": len(source_entries),
                "page_count": total_pages,
                "proposal_count": total_proposals,
                "accepted_proposal_count": 0,
                "review_required_count": total_proposals,
            },
            "sources": source_entries,
        }
        manifest["manifest_id"] = hashlib.sha256(_canonical_bytes(manifest)).hexdigest()
        (stage / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _write_html(stage, manifest)
        os.rename(stage, output)
        published = True
        return manifest
    finally:
        if not published and stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


__all__ = [
    "CandidateSnapshot",
    "CandidateSplitPreviewError",
    "CropRegion",
    "PreparedPreviewPages",
    "SnapshotReference",
    "build_candidate_split_preview",
    "load_candidate_snapshot",
    "propose_product_regions",
    "validate_output_directory",
]
