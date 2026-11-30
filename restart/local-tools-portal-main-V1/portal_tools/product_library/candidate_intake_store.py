from __future__ import annotations

"""Persistence for the candidate-image intake inbox.

The intake inbox is deliberately separate from the classified candidate pool.
This module only owns ``candidate_intake_*`` tables.  It does not read or write
formal products, classified candidates, search profiles, or matcher state.
"""

import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Sequence


MAX_CANDIDATE_INTAKE_NOTE_LENGTH = 2_000
MAX_CANDIDATE_INTAKE_IMAGE_PIXELS = 40_000_000
MAX_CANDIDATE_INTAKE_FILES = 100
MAX_CANDIDATE_INTAKE_BLOB_BYTES = 20 * 1024 * 1024
MAX_CANDIDATE_INTAKE_TOTAL_BYTES = 100 * 1024 * 1024
CANDIDATE_INTAKE_STATUSES = frozenset({"pending", "classified"})
_SAFE_IMAGE_SUFFIXES = frozenset(
    {".jpg", ".png", ".webp", ".gif", ".bmp", ".tiff"}
)
_MIMETYPE_BY_SUFFIX = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
}
_SAFE_IMAGE_MIMETYPES = frozenset(_MIMETYPE_BY_SUFFIX.values())


class CandidateIntakeStoreError(RuntimeError):
    """Base error for candidate-intake persistence."""


class CandidateIntakeConflictError(CandidateIntakeStoreError):
    """An idempotency token or transition conflicts with durable state."""


class CandidateIntakeNotFoundError(CandidateIntakeStoreError):
    """A requested intake batch or item does not exist."""


class CandidateIntakeIntegrityError(CandidateIntakeStoreError):
    """Durable intake metadata or a referenced blob cannot be trusted."""


def _db_path(value: str | os.PathLike[str]) -> Path:
    path = Path(value)
    try:
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            metadata = None
        if metadata is not None and (
            stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode)
        ):
            raise CandidateIntakeIntegrityError(
                "产品资料库数据库必须是普通文件，且不能是符号链接。"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        parent = path.parent.resolve(strict=True)
    except CandidateIntakeStoreError:
        raise
    except OSError as exc:
        raise CandidateIntakeIntegrityError("产品资料库数据库目录不可用。") from exc
    return parent / path.name


@contextmanager
def _connect(db_path: str | os.PathLike[str]) -> Iterator[sqlite3.Connection]:
    path = _db_path(db_path)
    try:
        connection = sqlite3.connect(str(path), timeout=30)
    except sqlite3.Error as exc:
        raise CandidateIntakeStoreError("无法连接产品资料库数据库。") from exc
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
    except sqlite3.Error as exc:
        connection.close()
        raise CandidateIntakeStoreError("无法初始化产品资料库数据库连接。") from exc
    try:
        yield connection
    finally:
        connection.close()


def _uuid_text(value: object, *, label: str, generate: bool = False) -> str:
    if generate and value in (None, ""):
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CandidateIntakeStoreError(f"{label}必须是 UUID。") from exc


def _sha256_text(value: object, *, label: str) -> str:
    digest = str(value or "").strip().lower()
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise CandidateIntakeStoreError(f"{label}必须是 64 位小写十六进制 SHA-256。")
    return digest


def _optional_user_id(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise CandidateIntakeStoreError("用户 ID 必须是正整数。")
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise CandidateIntakeStoreError("用户 ID 必须是正整数。") from exc
    if normalized < 1:
        raise CandidateIntakeStoreError("用户 ID 必须是正整数。")
    return normalized


def _note_text(value: object) -> str:
    note = str(value or "")
    if len(note) > MAX_CANDIDATE_INTAKE_NOTE_LENGTH:
        raise CandidateIntakeStoreError(
            f"批次备注不能超过 {MAX_CANDIDATE_INTAKE_NOTE_LENGTH} 个字符。"
        )
    if "\x00" in note:
        raise CandidateIntakeStoreError("批次备注不能包含空字符。")
    return note


def _nonnegative_int(value: object, *, label: str) -> int:
    if isinstance(value, bool):
        raise CandidateIntakeStoreError(f"{label}必须是非负整数。")
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise CandidateIntakeStoreError(f"{label}必须是非负整数。") from exc
    if normalized < 0:
        raise CandidateIntakeStoreError(f"{label}必须是非负整数。")
    return normalized


def _positive_int(value: object, *, label: str) -> int:
    normalized = _nonnegative_int(value, label=label)
    if normalized < 1:
        raise CandidateIntakeStoreError(f"{label}必须是正整数。")
    return normalized


def _safe_original_name(value: object) -> str:
    name = str(value or "").strip()
    if (
        not name
        or len(name) > 255
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or any(ord(character) < 32 or ord(character) == 127 for character in name)
    ):
        raise CandidateIntakeStoreError("待整理图片原始文件名不安全。")
    return name


def _safe_stored_relpath(value: object, *, sha256: str, suffix: str) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    path = PurePosixPath(raw)
    expected = f"blobs/{sha256[:2]}/{sha256}{suffix}"
    if (
        not raw
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.as_posix() != expected
    ):
        raise CandidateIntakeStoreError("待整理图片 blob 路径不符合内容寻址规则。")
    return expected


def _json_string_list(value: object, *, label: str) -> list[str]:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CandidateIntakeIntegrityError(f"{label}不是有效 JSON。") from exc
    else:
        decoded = value
    if not isinstance(decoded, (list, tuple)):
        raise CandidateIntakeIntegrityError(f"{label}必须是数组。")
    result: list[str] = []
    seen: set[str] = set()
    for item in decoded:
        normalized = _uuid_text(item, label=label)
        if normalized in seen:
            raise CandidateIntakeIntegrityError(f"{label}包含重复 ID。")
        seen.add(normalized)
        result.append(normalized)
    return result


def _json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def ensure_candidate_intake_store(db_path: str | os.PathLike[str]) -> Path:
    """Create only the three additive candidate-intake tables."""

    path = _db_path(db_path)
    with _connect(path) as connection:
        try:
            with connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS candidate_intake_batches (
                        id TEXT PRIMARY KEY,
                        operation_token TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        payload_hash TEXT NOT NULL COLLATE NOCASE,
                        note TEXT NOT NULL DEFAULT '' CHECK(length(note) <= 2000),
                        status TEXT NOT NULL DEFAULT 'pending'
                            CHECK(status IN ('pending', 'classified')),
                        created_by_user_id INTEGER,
                        classified_by_user_id INTEGER,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        classified_at REAL NOT NULL DEFAULT 0,
                        candidate_ids_json TEXT NOT NULL DEFAULT '[]'
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS candidate_intake_blobs (
                        sha256 TEXT PRIMARY KEY COLLATE NOCASE,
                        stored_relpath TEXT NOT NULL UNIQUE,
                        suffix TEXT NOT NULL,
                        mimetype TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
                        width INTEGER NOT NULL CHECK(width > 0),
                        height INTEGER NOT NULL CHECK(height > 0),
                        created_at REAL NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS candidate_intake_items (
                        id TEXT PRIMARY KEY,
                        batch_id TEXT NOT NULL
                            REFERENCES candidate_intake_batches(id) ON DELETE CASCADE,
                        blob_sha256 TEXT NOT NULL
                            REFERENCES candidate_intake_blobs(sha256) ON DELETE RESTRICT,
                        original_name TEXT NOT NULL,
                        sort_order INTEGER NOT NULL CHECK(sort_order >= 0),
                        created_at REAL NOT NULL,
                        UNIQUE(batch_id, blob_sha256),
                        UNIQUE(batch_id, sort_order)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_candidate_intake_batches_status_created
                    ON candidate_intake_batches(status, created_at DESC, id)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_candidate_intake_items_batch_order
                    ON candidate_intake_items(batch_id, sort_order, id)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_candidate_intake_items_blob
                    ON candidate_intake_items(blob_sha256)
                    """
                )
        except sqlite3.Error as exc:
            raise CandidateIntakeStoreError("初始化待整理上传区数据库失败。") from exc
    return path


def _item_from_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["item_id"] = str(item["id"])
    item["sha256"] = str(item["blob_sha256"])
    item["original_filename"] = str(item["original_name"])
    item["sort_order"] = int(item["sort_order"])
    item["size_bytes"] = int(item["size_bytes"])
    item["width"] = int(item["width"])
    item["height"] = int(item["height"])
    item["created_at"] = float(item["created_at"])
    return item


def _batch_from_row(
    connection: sqlite3.Connection, row: sqlite3.Row
) -> dict[str, Any]:
    batch = dict(row)
    batch["candidate_ids"] = _json_string_list(
        batch.pop("candidate_ids_json", "[]"), label="candidate_ids_json"
    )
    for key in ("created_at", "updated_at", "classified_at"):
        batch[key] = float(batch[key])
    for key in ("created_by_user_id", "classified_by_user_id"):
        batch[key] = int(batch[key]) if batch.get(key) is not None else None
    rows = connection.execute(
        """
        SELECT i.id, i.batch_id, i.blob_sha256, i.original_name, i.sort_order,
               i.created_at, b.stored_relpath, b.suffix, b.mimetype,
               b.size_bytes, b.width, b.height
        FROM candidate_intake_items i
        JOIN candidate_intake_blobs b ON b.sha256 = i.blob_sha256
        WHERE i.batch_id = ?
        ORDER BY i.sort_order, i.id
        """,
        (batch["id"],),
    ).fetchall()
    batch["items"] = [_item_from_row(item) for item in rows]
    batch["item_count"] = len(batch["items"])
    return batch


def _get_batch_row(
    connection: sqlite3.Connection, *, batch_id: str | None = None, operation_token: str | None = None
) -> sqlite3.Row | None:
    if batch_id is not None:
        return connection.execute(
            "SELECT * FROM candidate_intake_batches WHERE id = ?", (batch_id,)
        ).fetchone()
    return connection.execute(
        "SELECT * FROM candidate_intake_batches WHERE operation_token = ?",
        (operation_token,),
    ).fetchone()


def get_candidate_intake_batch(
    db_path: str | os.PathLike[str], batch_id: object
) -> dict[str, Any] | None:
    normalized_id = _uuid_text(batch_id, label="待整理批次 ID")
    with _connect(db_path) as connection:
        row = _get_batch_row(connection, batch_id=normalized_id)
        return _batch_from_row(connection, row) if row is not None else None


def get_candidate_intake_batch_by_operation_token(
    db_path: str | os.PathLike[str], operation_token: object
) -> dict[str, Any] | None:
    normalized_token = _uuid_text(operation_token, label="operation_token")
    with _connect(db_path) as connection:
        row = _get_batch_row(connection, operation_token=normalized_token)
        return _batch_from_row(connection, row) if row is not None else None


def get_candidate_intake_item(
    db_path: str | os.PathLike[str], item_id: object
) -> dict[str, Any] | None:
    normalized_id = _uuid_text(item_id, label="待整理图片 ID")
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT i.id, i.batch_id, i.blob_sha256, i.original_name, i.sort_order,
                   i.created_at, b.stored_relpath, b.suffix, b.mimetype,
                   b.size_bytes, b.width, b.height
            FROM candidate_intake_items i
            JOIN candidate_intake_blobs b ON b.sha256 = i.blob_sha256
            WHERE i.id = ?
            """,
            (normalized_id,),
        ).fetchone()
        return _item_from_row(row) if row is not None else None


def list_candidate_intake_batches(
    db_path: str | os.PathLike[str],
    *,
    status: object = "",
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    normalized_status = str(status or "").strip().lower()
    if normalized_status and normalized_status not in CANDIDATE_INTAKE_STATUSES:
        raise CandidateIntakeStoreError("待整理批次状态无效。")
    normalized_limit = _positive_int(limit, label="待整理批次分页数量")
    if normalized_limit > 1_000:
        raise CandidateIntakeStoreError("待整理批次分页数量不能超过 1000。")
    normalized_offset = _nonnegative_int(offset, label="待整理批次分页偏移")
    where = "WHERE status = ?" if normalized_status else ""
    params: tuple[object, ...] = (
        (normalized_status, normalized_limit, normalized_offset)
        if normalized_status
        else (normalized_limit, normalized_offset)
    )
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT * FROM candidate_intake_batches
            {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        return [_batch_from_row(connection, row) for row in rows]


def candidate_intake_stats(db_path: str | os.PathLike[str]) -> dict[str, int]:
    with _connect(db_path) as connection:
        batch_row = connection.execute(
            """
            SELECT COUNT(*) AS batch_total,
                   SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_batch_total,
                   SUM(CASE WHEN status = 'classified' THEN 1 ELSE 0 END) AS classified_batch_total
            FROM candidate_intake_batches
            """
        ).fetchone()
        item_row = connection.execute(
            """
            SELECT COUNT(*) AS item_total,
                   SUM(CASE WHEN b.status = 'pending' THEN 1 ELSE 0 END) AS pending_item_total,
                   SUM(CASE WHEN b.status = 'classified' THEN 1 ELSE 0 END) AS classified_item_total
            FROM candidate_intake_items i
            JOIN candidate_intake_batches b ON b.id = i.batch_id
            """
        ).fetchone()
        blob_row = connection.execute(
            "SELECT COUNT(*) AS blob_total, COALESCE(SUM(size_bytes), 0) AS blob_bytes FROM candidate_intake_blobs"
        ).fetchone()
    stats = {
        "batch_total": int(batch_row["batch_total"] or 0),
        "pending_batch_total": int(batch_row["pending_batch_total"] or 0),
        "classified_batch_total": int(batch_row["classified_batch_total"] or 0),
        "item_total": int(item_row["item_total"] or 0),
        "pending_item_total": int(item_row["pending_item_total"] or 0),
        "classified_item_total": int(item_row["classified_item_total"] or 0),
        "blob_total": int(blob_row["blob_total"] or 0),
        "blob_bytes": int(blob_row["blob_bytes"] or 0),
    }
    # The page calls a classified batch "completed" while storage keeps the
    # explicit lifecycle word ``classified``.
    stats["completed_batch_total"] = stats["classified_batch_total"]
    stats["completed_item_total"] = stats["classified_item_total"]
    return stats


def _normalized_blob(value: Mapping[str, object]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CandidateIntakeStoreError("待整理 blob 元数据必须是对象。")
    sha256 = _sha256_text(value.get("sha256"), label="待整理 blob SHA-256")
    suffix = str(value.get("suffix") or "").strip().lower()
    if suffix not in _SAFE_IMAGE_SUFFIXES:
        raise CandidateIntakeStoreError("待整理 blob 后缀不是受支持的栅格图片。")
    mimetype = str(value.get("mimetype") or "").strip().lower()
    if (
        mimetype not in _SAFE_IMAGE_MIMETYPES
        or _MIMETYPE_BY_SUFFIX[suffix] != mimetype
    ):
        raise CandidateIntakeStoreError("待整理 blob MIME 类型无效。")
    size_bytes = _positive_int(value.get("size_bytes"), label="待整理 blob 大小")
    width = _positive_int(value.get("width"), label="待整理图片宽度")
    height = _positive_int(value.get("height"), label="待整理图片高度")
    if width * height > MAX_CANDIDATE_INTAKE_IMAGE_PIXELS:
        raise CandidateIntakeStoreError("待整理图片像素数超过安全限制。")
    return {
        "sha256": sha256,
        "stored_relpath": _safe_stored_relpath(
            value.get("stored_relpath"), sha256=sha256, suffix=suffix
        ),
        "suffix": suffix,
        "mimetype": mimetype,
        "size_bytes": size_bytes,
        "width": width,
        "height": height,
    }


def _normalized_item(value: Mapping[str, object]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CandidateIntakeStoreError("待整理图片元数据必须是对象。")
    return {
        "blob_sha256": _sha256_text(
            value.get("blob_sha256"), label="待整理图片 blob SHA-256"
        ),
        "original_name": _safe_original_name(value.get("original_name")),
        "sort_order": _nonnegative_int(value.get("sort_order"), label="待整理图片顺序"),
    }


def _normalized_inventory(
    blobs: Sequence[Mapping[str, object]], items: Sequence[Mapping[str, object]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if isinstance(blobs, (str, bytes, bytearray)) or not isinstance(blobs, Sequence):
        raise CandidateIntakeStoreError("待整理 blob 必须以序列提交。")
    if isinstance(items, (str, bytes, bytearray)) or not isinstance(items, Sequence):
        raise CandidateIntakeStoreError("待整理图片必须以序列提交。")
    normalized_blobs = [_normalized_blob(value) for value in blobs]
    normalized_items = [_normalized_item(value) for value in items]
    if not normalized_blobs or not normalized_items:
        raise CandidateIntakeStoreError("待整理批次至少需要一张图片。")
    if len(normalized_items) > MAX_CANDIDATE_INTAKE_FILES:
        raise CandidateIntakeStoreError(
            f"待整理批次图片不能超过 {MAX_CANDIDATE_INTAKE_FILES} 张。"
        )
    if any(
        blob["size_bytes"] > MAX_CANDIDATE_INTAKE_BLOB_BYTES
        for blob in normalized_blobs
    ):
        raise CandidateIntakeStoreError("待整理图片超过 20 MiB 单文件限制。")
    if sum(blob["size_bytes"] for blob in normalized_blobs) > MAX_CANDIDATE_INTAKE_TOTAL_BYTES:
        raise CandidateIntakeStoreError("待整理图片超过 100 MiB 批次总大小限制。")
    blob_hashes = [item["sha256"] for item in normalized_blobs]
    item_hashes = [item["blob_sha256"] for item in normalized_items]
    if len(set(blob_hashes)) != len(blob_hashes) or len(set(item_hashes)) != len(item_hashes):
        raise CandidateIntakeStoreError("待整理批次包含重复图片内容。")
    if set(blob_hashes) != set(item_hashes):
        raise CandidateIntakeStoreError("待整理 blob 与图片清单不一致。")
    if [item["sort_order"] for item in normalized_items] != list(range(len(normalized_items))):
        raise CandidateIntakeStoreError("待整理图片顺序必须从 0 连续递增。")
    return normalized_blobs, normalized_items


def _inventory_matches(
    existing: Mapping[str, Any],
    *,
    note: str,
    user_id: int | None,
    blobs: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
) -> bool:
    if (
        str(existing.get("note") or "") != note
        or existing.get("created_by_user_id") != user_id
    ):
        return False
    expected_blobs = {str(item["sha256"]): dict(item) for item in blobs}
    if len(existing.get("items") or []) != len(items):
        return False
    for expected, actual in zip(items, existing.get("items") or []):
        if (
            str(actual.get("blob_sha256") or "") != expected["blob_sha256"]
            or str(actual.get("original_name") or "") != expected["original_name"]
            or int(actual.get("sort_order") or 0) != expected["sort_order"]
        ):
            return False
        blob = expected_blobs.get(expected["blob_sha256"])
        if blob is None or any(
            actual.get(key) != blob[key]
            for key in ("stored_relpath", "suffix", "mimetype", "size_bytes", "width", "height")
        ):
            return False
    return True


def save_candidate_intake_batch(
    db_path: str | os.PathLike[str],
    *,
    batch_id: object,
    operation_token: object,
    payload_hash: object,
    note: object,
    user_id: object = None,
    blobs: Sequence[Mapping[str, object]],
    items: Sequence[Mapping[str, object]],
) -> dict[str, Any]:
    """Atomically insert one pending batch, or return its exact token replay."""

    normalized_batch_id = _uuid_text(batch_id, label="待整理批次 ID")
    normalized_token = _uuid_text(operation_token, label="operation_token")
    normalized_payload_hash = _sha256_text(payload_hash, label="payload_hash")
    normalized_note = _note_text(note)
    normalized_user_id = _optional_user_id(user_id)
    normalized_blobs, normalized_items = _normalized_inventory(blobs, items)
    now = time.time()
    created_blob_records = 0
    with _connect(db_path) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing_row = _get_batch_row(connection, operation_token=normalized_token)
            if existing_row is not None:
                existing = _batch_from_row(connection, existing_row)
                if (
                    str(existing.get("payload_hash") or "") != normalized_payload_hash
                    or not _inventory_matches(
                        existing,
                        note=normalized_note,
                        user_id=normalized_user_id,
                        blobs=normalized_blobs,
                        items=normalized_items,
                    )
                ):
                    raise CandidateIntakeConflictError(
                        "operation_token 已用于另一组待整理上传内容。"
                    )
                existing.update(
                    {
                        "created": 0,
                        "reused": 1,
                        "created_blob_record_count": 0,
                        "reused_blob_record_count": len(normalized_blobs),
                    }
                )
                connection.commit()
                return existing

            for blob in normalized_blobs:
                existing_blob = connection.execute(
                    "SELECT * FROM candidate_intake_blobs WHERE sha256 = ?",
                    (blob["sha256"],),
                ).fetchone()
                if existing_blob is not None:
                    durable = dict(existing_blob)
                    if any(
                        durable.get(key) != blob[key]
                        for key in (
                            "stored_relpath",
                            "suffix",
                            "mimetype",
                            "size_bytes",
                            "width",
                            "height",
                        )
                    ):
                        raise CandidateIntakeIntegrityError(
                            "相同 SHA-256 的待整理 blob 元数据不一致。"
                        )
                    continue
                connection.execute(
                    """
                    INSERT INTO candidate_intake_blobs (
                        sha256, stored_relpath, suffix, mimetype,
                        size_bytes, width, height, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        blob["sha256"],
                        blob["stored_relpath"],
                        blob["suffix"],
                        blob["mimetype"],
                        blob["size_bytes"],
                        blob["width"],
                        blob["height"],
                        now,
                    ),
                )
                created_blob_records += 1

            connection.execute(
                """
                INSERT INTO candidate_intake_batches (
                    id, operation_token, payload_hash, note, status,
                    created_by_user_id, classified_by_user_id,
                    created_at, updated_at, classified_at, candidate_ids_json
                ) VALUES (?, ?, ?, ?, 'pending', ?, NULL, ?, ?, 0, '[]')
                """,
                (
                    normalized_batch_id,
                    normalized_token,
                    normalized_payload_hash,
                    normalized_note,
                    normalized_user_id,
                    now,
                    now,
                ),
            )
            for item in normalized_items:
                connection.execute(
                    """
                    INSERT INTO candidate_intake_items (
                        id, batch_id, blob_sha256, original_name, sort_order, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        normalized_batch_id,
                        item["blob_sha256"],
                        item["original_name"],
                        item["sort_order"],
                        now,
                    ),
                )
            row = _get_batch_row(connection, batch_id=normalized_batch_id)
            if row is None:
                raise CandidateIntakeIntegrityError("待整理批次提交后无法读取。")
            result = _batch_from_row(connection, row)
            result.update(
                {
                    "created": 1,
                    "reused": 0,
                    "created_blob_record_count": created_blob_records,
                    "reused_blob_record_count": len(normalized_blobs) - created_blob_records,
                }
            )
            connection.commit()
            return result
        except CandidateIntakeStoreError:
            connection.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            connection.rollback()
            raise CandidateIntakeConflictError(
                "待整理上传与已有批次或 blob 冲突。"
            ) from exc
        except sqlite3.Error as exc:
            connection.rollback()
            raise CandidateIntakeStoreError("保存待整理上传批次失败。") from exc


def candidate_intake_blob_is_referenced(
    db_path: str | os.PathLike[str], sha256: object
) -> bool:
    digest = _sha256_text(sha256, label="待整理 blob SHA-256")
    try:
        with _connect(db_path) as connection:
            row = connection.execute(
                "SELECT 1 FROM candidate_intake_items WHERE blob_sha256 = ? LIMIT 1",
                (digest,),
            ).fetchone()
            return row is not None
    except sqlite3.Error as exc:
        raise CandidateIntakeStoreError("无法核对待整理 blob 引用。") from exc


def mark_candidate_intake_classified(
    db_path: str | os.PathLike[str],
    batch_id: object,
    *,
    candidate_ids: Sequence[object],
    user_id: object = None,
) -> dict[str, Any]:
    """Record a future explicit classification result without creating it."""

    normalized_batch_id = _uuid_text(batch_id, label="待整理批次 ID")
    if isinstance(candidate_ids, (str, bytes, bytearray)) or not isinstance(candidate_ids, Sequence):
        raise CandidateIntakeStoreError("分类结果候选 ID 必须以序列提交。")
    normalized_candidate_ids = _json_string_list(candidate_ids, label="分类结果候选 ID")
    if not normalized_candidate_ids:
        raise CandidateIntakeStoreError("分类结果至少需要一个候选 ID。")
    normalized_user_id = _optional_user_id(user_id)
    with _connect(db_path) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = _get_batch_row(connection, batch_id=normalized_batch_id)
            if row is None:
                raise CandidateIntakeNotFoundError("待整理批次不存在。")
            current = _batch_from_row(connection, row)
            if current["status"] == "classified":
                if current["candidate_ids"] != normalized_candidate_ids:
                    raise CandidateIntakeConflictError(
                        "待整理批次已记录另一组分类结果。"
                    )
                connection.commit()
                current["replay"] = True
                return current
            now = time.time()
            connection.execute(
                """
                UPDATE candidate_intake_batches
                SET status = 'classified', candidate_ids_json = ?,
                    classified_by_user_id = ?, classified_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (
                    _json(normalized_candidate_ids),
                    normalized_user_id,
                    now,
                    now,
                    normalized_batch_id,
                ),
            )
            updated = _get_batch_row(connection, batch_id=normalized_batch_id)
            if updated is None:
                raise CandidateIntakeIntegrityError("分类后无法读取待整理批次。")
            result = _batch_from_row(connection, updated)
            result["replay"] = False
            connection.commit()
            return result
        except CandidateIntakeStoreError:
            connection.rollback()
            raise
        except sqlite3.Error as exc:
            connection.rollback()
            raise CandidateIntakeStoreError("更新待整理批次状态失败。") from exc


def _safe_intake_root(value: str | os.PathLike[str]) -> Path | None:
    raw = Path(value)
    try:
        metadata = os.lstat(raw)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            return None
        return raw.resolve(strict=True)
    except OSError:
        return None


def safe_candidate_intake_source_path(
    intake_root: str | os.PathLike[str], source: Mapping[str, object]
) -> Path | None:
    """Return a verified private blob path, or ``None`` on any uncertainty."""

    if not isinstance(source, Mapping):
        return None
    try:
        sha256 = _sha256_text(
            source.get("blob_sha256", source.get("sha256")),
            label="待整理 blob SHA-256",
        )
        suffix = str(source.get("suffix") or "").strip().lower()
        if suffix not in _SAFE_IMAGE_SUFFIXES:
            return None
        if (
            str(source.get("mimetype") or "").strip().lower()
            != _MIMETYPE_BY_SUFFIX[suffix]
        ):
            return None
        relative_path = _safe_stored_relpath(
            source.get("stored_relpath"), sha256=sha256, suffix=suffix
        )
        expected_size = _positive_int(source.get("size_bytes"), label="待整理 blob 大小")
        if expected_size > MAX_CANDIDATE_INTAKE_BLOB_BYTES:
            return None
    except CandidateIntakeStoreError:
        return None
    root = _safe_intake_root(intake_root)
    if root is None:
        return None
    relative = PurePosixPath(relative_path)
    current = root
    try:
        for part in relative.parts[:-1]:
            current = current / part
            metadata = os.lstat(current)
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                return None
        candidate = current / relative.name
        metadata = os.lstat(candidate)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            return None
        resolved = candidate.resolve(strict=True)
        if root not in resolved.parents:
            return None
        descriptor = os.open(
            candidate,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or int(opened.st_nlink) != 1
                or int(opened.st_size) != expected_size
                or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
            ):
                return None
            digest = hashlib.sha256()
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            if digest.hexdigest() != sha256:
                return None
        finally:
            os.close(descriptor)
        return resolved
    except OSError:
        return None


# Short aliases for route/view-model injection.
ensure_intake_store = ensure_candidate_intake_store
get_intake_batch = get_candidate_intake_batch
get_intake_item = get_candidate_intake_item
list_intake_batches = list_candidate_intake_batches
intake_stats = candidate_intake_stats
candidate_intake_source_path = safe_candidate_intake_source_path
mark_intake_classified = mark_candidate_intake_classified


__all__ = [
    "CANDIDATE_INTAKE_STATUSES",
    "MAX_CANDIDATE_INTAKE_IMAGE_PIXELS",
    "MAX_CANDIDATE_INTAKE_BLOB_BYTES",
    "MAX_CANDIDATE_INTAKE_FILES",
    "MAX_CANDIDATE_INTAKE_NOTE_LENGTH",
    "MAX_CANDIDATE_INTAKE_TOTAL_BYTES",
    "CandidateIntakeConflictError",
    "CandidateIntakeIntegrityError",
    "CandidateIntakeNotFoundError",
    "CandidateIntakeStoreError",
    "candidate_intake_blob_is_referenced",
    "candidate_intake_source_path",
    "candidate_intake_stats",
    "ensure_candidate_intake_store",
    "ensure_intake_store",
    "get_candidate_intake_batch",
    "get_candidate_intake_batch_by_operation_token",
    "get_candidate_intake_item",
    "get_intake_batch",
    "get_intake_item",
    "intake_stats",
    "list_candidate_intake_batches",
    "list_intake_batches",
    "mark_candidate_intake_classified",
    "mark_intake_classified",
    "safe_candidate_intake_source_path",
    "save_candidate_intake_batch",
]
