from __future__ import annotations

"""Additive SQLite store for image-first product candidates.

Candidate material is deliberately kept separate from ``products``.  A candidate
has a UUID, a stable content hash, images and typed tags; it has no keycode,
product name, lifecycle status or public token.  Promotion creates only an audit
link to an already-created product.

The schema lives in the product-library SQLite database, but this module never
alters or writes ``products`` or ``product_assets``.
"""

import hashlib
import json
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Mapping, Sequence


CANDIDATE_STATUSES = {"active", "promoted", "archived"}
CANDIDATE_GROUPING_KINDS = {"single", "same_product_multiview", "variant_family"}
CANDIDATE_CATEGORY_SOURCES = {"", "manual", "ai", "import"}
CANDIDATE_TAG_SOURCES = {"manual", "ai", "import"}
CANDIDATE_TAG_DECISIONS = {"accepted", "rejected"}
CANDIDATE_INDEX_STATUSES = {"pending", "processing", "ready", "failed"}
CANDIDATE_IMPORT_STATUSES = {
    "started",
    "processing",
    "completed",
    "failed",
    "rolled_back",
    "rollback_partial",
}
CANDIDATE_IMPORT_ITEM_KINDS = {"candidate", "blob", "asset", "source", "tag", "link"}


class CandidateStoreError(RuntimeError):
    """Base error for candidate-pool persistence."""


class CandidateNotFoundError(CandidateStoreError):
    """Raised when a candidate-pool record does not exist."""


class CandidateConflictError(CandidateStoreError):
    """Raised when an idempotency key points at different content."""


class CandidateProtectedError(CandidateStoreError):
    """Raised when an explicit manual decision would be overwritten."""


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(db_path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def _connect_readonly(db_path: Path) -> Iterator[sqlite3.Connection]:
    path = Path(db_path).resolve()
    if not path.is_file():
        raise CandidateNotFoundError("产品资料库数据库不存在。")
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        yield connection
    finally:
        connection.close()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _decode(value: object, fallback: object) -> object:
    try:
        return json.loads(str(value or ""))
    except Exception:
        return fallback


def _text(value: object, *, label: str, required: bool = False, limit: int = 500) -> str:
    normalized = " ".join(str(value or "").strip().split())
    if required and not normalized:
        raise ValueError(f"{label}不能为空。")
    if len(normalized) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符。")
    return normalized


def _sha256(value: object, *, label: str = "SHA-256") -> str:
    digest = str(value or "").strip().lower()
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ValueError(f"{label} 必须是 64 位十六进制字符串。")
    return digest


def _candidate_uuid(value: object | None = None) -> str:
    if value in (None, ""):
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("候选素材 ID 必须是 UUID。") from exc


def _normalized_tag_value(value: object) -> tuple[str, str]:
    display = _text(value, label="标签值", required=True, limit=240)
    normalized = " ".join(display.casefold().split())
    return display, normalized


def _grouping_kind(value: object) -> str:
    normalized = str(value or "single").strip().lower()
    if normalized not in CANDIDATE_GROUPING_KINDS:
        raise ValueError("候选素材分组类型无效。")
    return normalized


def _safe_relpath(value: object, *, sha256: str) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        raw = f"candidate-blobs/{sha256[:2]}/{sha256[2:4]}/{sha256}"
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("候选素材存储路径必须是安全的相对路径。")
    return str(path)


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (table,),
    ).fetchone() is not None


def _require_candidate(connection: sqlite3.Connection, candidate_id: object) -> sqlite3.Row:
    normalized_id = _candidate_uuid(candidate_id)
    row = connection.execute(
        "SELECT * FROM candidate_items WHERE id = ?", (normalized_id,)
    ).fetchone()
    if row is None:
        raise CandidateNotFoundError("候选素材不存在。")
    return row


def _mark_search_pending(connection: sqlite3.Connection, candidate_id: str) -> None:
    connection.execute(
        """
        INSERT INTO candidate_search_profiles (candidate_id, index_status, error_message)
        VALUES (?, 'pending', '')
        ON CONFLICT(candidate_id) DO UPDATE SET
            index_status = 'pending', error_message = '', claimed_at = 0,
            claim_token = '', claim_source_hash = ''
        """,
        (candidate_id,),
    )


def _candidate_item_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row(row)
    if item is None:
        return None
    item["category_id"] = int(item["category_id"]) if item.get("category_id") is not None else None
    item["category_confidence"] = (
        float(item["category_confidence"])
        if item.get("category_confidence") is not None
        else None
    )
    item["category_evidence"] = _decode(item.pop("category_evidence_json", "[]"), [])
    item["reused"] = bool(item.get("reused", False))
    item["protected"] = bool(item.get("protected", False))
    return item


def _tag_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row(row)
    if item is None:
        return None
    item["evidence"] = _decode(item.pop("evidence_json", "[]"), [])
    item["confidence"] = (
        float(item["confidence"]) if item.get("confidence") is not None else None
    )
    item["is_locked"] = bool(item.get("is_locked"))
    item["effective"] = bool(item.get("effective", True))
    item["reused"] = bool(item.get("reused", False))
    item["protected"] = bool(item.get("protected", False))
    return item


def ensure_candidate_store(db_path: Path) -> Path:
    """Create candidate-only tables without migrating core product tables."""

    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_items (
                id TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL COLLATE NOCASE UNIQUE,
                grouping_kind TEXT NOT NULL DEFAULT 'single'
                    CHECK(grouping_kind IN ('single', 'same_product_multiview', 'variant_family')),
                category_id INTEGER REFERENCES product_categories(id) ON DELETE SET NULL,
                category_source TEXT NOT NULL DEFAULT ''
                    CHECK(category_source IN ('', 'manual', 'ai', 'import')),
                category_confidence REAL
                    CHECK(category_confidence IS NULL OR
                          (category_confidence >= 0 AND category_confidence <= 1)),
                category_evidence_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK(status IN ('active', 'promoted', 'archived')),
                created_by_user_id INTEGER,
                updated_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                promoted_at REAL NOT NULL DEFAULT 0
            )
            """
        )
        candidate_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(candidate_items)").fetchall()
        }
        if "category_confidence" not in candidate_columns:
            connection.execute(
                "ALTER TABLE candidate_items ADD COLUMN category_confidence REAL"
            )
        if "category_evidence_json" not in candidate_columns:
            connection.execute(
                "ALTER TABLE candidate_items ADD COLUMN category_evidence_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "grouping_kind" not in candidate_columns:
            connection.execute(
                "ALTER TABLE candidate_items ADD COLUMN grouping_kind TEXT NOT NULL DEFAULT 'single'"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_blobs (
                sha256 TEXT PRIMARY KEY COLLATE NOCASE,
                stored_relpath TEXT NOT NULL UNIQUE,
                mimetype TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0 CHECK(size_bytes >= 0),
                width INTEGER NOT NULL DEFAULT 0 CHECK(width >= 0),
                height INTEGER NOT NULL DEFAULT 0 CHECK(height >= 0),
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_item_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE CASCADE,
                blob_sha256 TEXT NOT NULL REFERENCES candidate_blobs(sha256) ON DELETE RESTRICT,
                asset_role TEXT NOT NULL DEFAULT 'image',
                original_name TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                UNIQUE(candidate_id, blob_sha256)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_import_batches (
                id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL COLLATE NOCASE UNIQUE,
                manifest_hash TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'started'
                    CHECK(status IN ('started', 'processing', 'completed', 'failed',
                                     'rolled_back', 'rollback_partial')),
                summary_json TEXT NOT NULL DEFAULT '{}',
                error_message TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL NOT NULL DEFAULT 0,
                rolled_back_at REAL NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE CASCADE,
                source_type TEXT NOT NULL,
                source_ref TEXT NOT NULL DEFAULT '',
                original_name TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                import_batch_id TEXT REFERENCES candidate_import_batches(id),
                created_at REAL NOT NULL,
                UNIQUE(candidate_id, source_type, source_ref)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE CASCADE,
                tag_type TEXT NOT NULL,
                tag_value TEXT NOT NULL,
                normalized_value TEXT NOT NULL,
                source TEXT NOT NULL CHECK(source IN ('manual', 'ai', 'import')),
                confidence REAL
                    CHECK(confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
                evidence_json TEXT NOT NULL DEFAULT '[]',
                decision TEXT NOT NULL DEFAULT 'accepted'
                    CHECK(decision IN ('accepted', 'rejected')),
                is_locked INTEGER NOT NULL DEFAULT 0 CHECK(is_locked IN (0, 1)),
                created_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(candidate_id, tag_type, normalized_value, source),
                CHECK(source = 'manual' OR decision = 'accepted'),
                CHECK(source = 'manual' OR is_locked = 0)
            )
            """
        )
        tag_confidence_column = next(
            (
                row
                for row in connection.execute(
                    "PRAGMA table_info(candidate_tags)"
                ).fetchall()
                if str(row["name"]) == "confidence"
            ),
            None,
        )
        if tag_confidence_column is not None and bool(tag_confidence_column["notnull"]):
            # This pool has not been released yet, but preserve any development
            # rows while replacing the earlier NOT NULL draft with true unknown.
            connection.commit()
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("PRAGMA legacy_alter_table = ON")
            connection.execute(
                "ALTER TABLE candidate_tags RENAME TO candidate_tags_notnull_legacy"
            )
            connection.execute(
                """
                CREATE TABLE candidate_tags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE CASCADE,
                    tag_type TEXT NOT NULL,
                    tag_value TEXT NOT NULL,
                    normalized_value TEXT NOT NULL,
                    source TEXT NOT NULL CHECK(source IN ('manual', 'ai', 'import')),
                    confidence REAL
                        CHECK(confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    decision TEXT NOT NULL DEFAULT 'accepted'
                        CHECK(decision IN ('accepted', 'rejected')),
                    is_locked INTEGER NOT NULL DEFAULT 0 CHECK(is_locked IN (0, 1)),
                    created_by_user_id INTEGER,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(candidate_id, tag_type, normalized_value, source),
                    CHECK(source = 'manual' OR decision = 'accepted'),
                    CHECK(source = 'manual' OR is_locked = 0)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO candidate_tags (
                    id, candidate_id, tag_type, tag_value, normalized_value,
                    source, confidence, evidence_json, decision, is_locked,
                    created_by_user_id, created_at, updated_at
                )
                SELECT id, candidate_id, tag_type, tag_value, normalized_value,
                       source, confidence, evidence_json, decision, is_locked,
                       created_by_user_id, created_at, updated_at
                FROM candidate_tags_notnull_legacy
                """
            )
            connection.execute("DROP TABLE candidate_tags_notnull_legacy")
            connection.commit()
            connection.execute("PRAGMA legacy_alter_table = OFF")
            connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_tag_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tag_id INTEGER NOT NULL REFERENCES candidate_tags(id) ON DELETE RESTRICT,
                candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE CASCADE,
                old_snapshot_json TEXT NOT NULL,
                new_snapshot_json TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                revised_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_import_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_batch_id TEXT NOT NULL REFERENCES candidate_import_batches(id),
                source_item_id TEXT NOT NULL,
                item_kind TEXT NOT NULL
                    CHECK(item_kind IN ('candidate', 'blob', 'asset', 'source', 'tag', 'link')),
                candidate_id TEXT REFERENCES candidate_items(id) ON DELETE SET NULL,
                blob_sha256 TEXT,
                record_id TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL CHECK(action IN ('created', 'reused')),
                source_hash TEXT NOT NULL DEFAULT '',
                target_snapshot_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                UNIQUE(import_batch_id, source_item_id, item_kind)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_import_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_batch_id TEXT NOT NULL,
                import_item_id INTEGER,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_search_profiles (
                candidate_id TEXT PRIMARY KEY REFERENCES candidate_items(id) ON DELETE CASCADE,
                source_hash TEXT NOT NULL DEFAULT '',
                structured_json TEXT NOT NULL DEFAULT '{}',
                search_text TEXT NOT NULL DEFAULT '',
                embedding_json TEXT NOT NULL DEFAULT '[]',
                indexed_image_count INTEGER NOT NULL DEFAULT 0,
                model_version TEXT NOT NULL DEFAULT '',
                prompt_version TEXT NOT NULL DEFAULT '',
                schema_version INTEGER NOT NULL DEFAULT 1,
                index_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(index_status IN ('pending', 'processing', 'ready', 'failed')),
                error_message TEXT NOT NULL DEFAULT '',
                claimed_at REAL NOT NULL DEFAULT 0,
                claim_token TEXT NOT NULL DEFAULT '',
                claim_source_hash TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            )
            """
        )
        search_columns = {
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(candidate_search_profiles)"
            ).fetchall()
        }
        if "claim_token" not in search_columns:
            connection.execute(
                "ALTER TABLE candidate_search_profiles ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''"
            )
        if "claim_source_hash" not in search_columns:
            connection.execute(
                "ALTER TABLE candidate_search_profiles ADD COLUMN claim_source_hash TEXT NOT NULL DEFAULT ''"
            )
        connection.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS candidate_search_fts
            USING fts5(candidate_id UNINDEXED, search_text, tokenize='unicode61')
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_product_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE RESTRICT,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
                link_type TEXT NOT NULL DEFAULT 'promoted',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL,
                UNIQUE(candidate_id, product_id)
            )
            """
        )

        connection.execute(
            """
            INSERT OR IGNORE INTO candidate_search_profiles (candidate_id, index_status)
            SELECT id, 'pending' FROM candidate_items
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_items_status ON candidate_items(status, updated_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_items_category ON candidate_items(category_id, status, updated_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_assets_item ON candidate_item_assets(candidate_id, sort_order, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_sources_item ON candidate_sources(candidate_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_tags_item ON candidate_tags(candidate_id, tag_type, normalized_value)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_tags_value ON candidate_tags(tag_type, normalized_value, decision)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_tag_history_tag ON candidate_tag_history(tag_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_import_items_batch ON candidate_import_items(import_batch_id, id)"
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_import_manifest_unique
            ON candidate_import_batches(manifest_hash) WHERE manifest_hash != ''
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_import_history_batch ON candidate_import_history(import_batch_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_search_status ON candidate_search_profiles(index_status, updated_at, candidate_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_candidate_links_product ON candidate_product_links(product_id, candidate_id)"
        )
    return path


def derive_candidate_content_hash(blob_hashes: Iterable[object]) -> str:
    """Create an order-stable identity hash from one or more blob SHA-256 values."""

    values = sorted({_sha256(value, label="素材 SHA-256") for value in blob_hashes})
    if not values:
        raise ValueError("至少需要一个素材 SHA-256。")
    return hashlib.sha256(_json(values).encode("utf-8")).hexdigest()


def _validate_category(
    connection: sqlite3.Connection,
    category_id: int | None,
) -> int | None:
    if category_id in (None, ""):
        return None
    normalized = int(category_id)
    if not _table_exists(connection, "product_categories"):
        raise ValueError("产品品类表尚未初始化。")
    row = connection.execute(
        "SELECT id, is_active FROM product_categories WHERE id = ?", (normalized,)
    ).fetchone()
    if row is None or not bool(row["is_active"]):
        raise ValueError("产品品类不存在或已停用。")
    return normalized


def _category_metadata(
    *,
    category_id: int | None,
    source: object,
    confidence: float | None,
    evidence: object,
    allowed_sources: set[str] | None = None,
) -> tuple[str, float | None, list[object]]:
    if category_id is None:
        return "", None, []
    normalized_source = str(source or "").strip().lower()
    accepted_sources = allowed_sources or (CANDIDATE_CATEGORY_SOURCES - {""})
    if normalized_source not in accepted_sources:
        raise ValueError("候选素材品类来源无效。")
    normalized_confidence = float(confidence) if confidence is not None else None
    if normalized_confidence is not None and (
        not math.isfinite(normalized_confidence) or not 0 <= normalized_confidence <= 1
    ):
        raise ValueError("候选素材品类置信度必须在 0 到 1 之间。")
    if evidence is None:
        normalized_evidence: list[object] = []
    elif isinstance(evidence, (list, tuple)):
        normalized_evidence = list(evidence)
    else:
        raise ValueError("候选素材品类证据必须是数组。")
    # Validate serializability before opening a write path that consumes it.
    _json(normalized_evidence)
    return normalized_source, normalized_confidence, normalized_evidence


def _get_blob_in_connection(
    connection: sqlite3.Connection, sha256: str
) -> dict[str, Any] | None:
    return _row(
        connection.execute(
            """
            SELECT sha256, stored_relpath, mimetype, size_bytes, width, height, created_at
            FROM candidate_blobs WHERE sha256 = ?
            """,
            (sha256,),
        ).fetchone()
    )


def _create_blob_in_connection(
    connection: sqlite3.Connection,
    *,
    sha256: object,
    stored_relpath: object = "",
    mimetype: object = "",
    size_bytes: int = 0,
    width: int = 0,
    height: int = 0,
) -> dict[str, Any]:
    digest = _sha256(sha256, label="素材 SHA-256")
    relpath = _safe_relpath(stored_relpath, sha256=digest)
    normalized_mimetype = _text(mimetype, label="MIME", limit=160)
    normalized_size = max(int(size_bytes or 0), 0)
    normalized_width = max(int(width or 0), 0)
    normalized_height = max(int(height or 0), 0)
    existing = _get_blob_in_connection(connection, digest)
    if existing is not None:
        conflicts = (
            str(existing["stored_relpath"]) != relpath
            or (normalized_size > 0 and int(existing["size_bytes"] or 0) not in {0, normalized_size})
            or (normalized_mimetype and str(existing["mimetype"] or "") not in {"", normalized_mimetype})
            or (normalized_width > 0 and int(existing["width"] or 0) not in {0, normalized_width})
            or (normalized_height > 0 and int(existing["height"] or 0) not in {0, normalized_height})
        )
        if conflicts:
            raise CandidateConflictError("相同素材哈希对应了不同的文件元数据。")
        existing["reused"] = True
        return existing
    try:
        connection.execute(
            """
            INSERT INTO candidate_blobs (
                sha256, stored_relpath, mimetype, size_bytes, width, height, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest,
                relpath,
                normalized_mimetype,
                normalized_size,
                normalized_width,
                normalized_height,
                time.time(),
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise CandidateConflictError("候选素材存储路径已经被其他哈希占用。") from exc
    result = _get_blob_in_connection(connection, digest) or {}
    result["reused"] = False
    return result


def create_candidate_blob(
    db_path: Path,
    *,
    sha256: object,
    stored_relpath: object = "",
    mimetype: object = "",
    size_bytes: int = 0,
    width: int = 0,
    height: int = 0,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        return _create_blob_in_connection(
            connection,
            sha256=sha256,
            stored_relpath=stored_relpath,
            mimetype=mimetype,
            size_bytes=size_bytes,
            width=width,
            height=height,
        )


def get_candidate_blob(db_path: Path, sha256: object) -> dict[str, Any] | None:
    ensure_candidate_store(db_path)
    digest = _sha256(sha256, label="素材 SHA-256")
    with _connect(Path(db_path)) as connection:
        return _get_blob_in_connection(connection, digest)


def _create_item_in_connection(
    connection: sqlite3.Connection,
    *,
    content_hash: object,
    candidate_id: object | None = None,
    grouping_kind: str = "single",
    category_id: int | None = None,
    category_source: str = "manual",
    category_confidence: float | None = None,
    category_evidence: object = None,
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    digest = _sha256(content_hash, label="候选内容哈希")
    normalized_id = _candidate_uuid(candidate_id)
    normalized_grouping_kind = _grouping_kind(grouping_kind)
    normalized_category_id = _validate_category(connection, category_id)
    normalized_source, normalized_confidence, normalized_evidence = _category_metadata(
        category_id=normalized_category_id,
        source=category_source,
        confidence=category_confidence,
        evidence=category_evidence,
    )
    existing = connection.execute(
        "SELECT * FROM candidate_items WHERE content_hash = ?", (digest,)
    ).fetchone()
    if existing is not None:
        result = _candidate_item_from_row(existing) or {}
        if (
            str(result.get("grouping_kind") or "single") != normalized_grouping_kind
            or result.get("category_id") != normalized_category_id
            or str(result.get("category_source") or "") != normalized_source
            or result.get("category_confidence") != normalized_confidence
            or _json(result.get("category_evidence") or []) != _json(normalized_evidence)
        ):
            raise CandidateConflictError(
                "相同图片内容已对应不同分组或品类 provenance，禁止静默合并。"
            )
        result["reused"] = True
        return result
    same_id = connection.execute(
        "SELECT content_hash FROM candidate_items WHERE id = ?", (normalized_id,)
    ).fetchone()
    if same_id is not None:
        raise CandidateConflictError("候选素材 UUID 已对应其他内容。")
    now = time.time()
    try:
        connection.execute(
            """
            INSERT INTO candidate_items (
                id, content_hash, grouping_kind, category_id, category_source,
                category_confidence, category_evidence_json, status,
                created_by_user_id, updated_by_user_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
            """,
            (
                normalized_id,
                digest,
                normalized_grouping_kind,
                normalized_category_id,
                normalized_source,
                normalized_confidence,
                _json(normalized_evidence),
                created_by_user_id,
                created_by_user_id,
                now,
                now,
            ),
        )
    except sqlite3.IntegrityError as exc:
        concurrent = connection.execute(
            "SELECT * FROM candidate_items WHERE content_hash = ?", (digest,)
        ).fetchone()
        if concurrent is None:
            raise CandidateConflictError("候选素材 UUID 已对应其他内容。") from exc
        result = _candidate_item_from_row(concurrent) or {}
        if (
            str(result.get("grouping_kind") or "single") != normalized_grouping_kind
            or result.get("category_id") != normalized_category_id
            or str(result.get("category_source") or "") != normalized_source
            or result.get("category_confidence") != normalized_confidence
            or _json(result.get("category_evidence") or []) != _json(normalized_evidence)
        ):
            raise CandidateConflictError(
                "相同图片内容已对应不同分组或品类 provenance，禁止静默合并。"
            ) from exc
        result["reused"] = True
        return result
    _mark_search_pending(connection, normalized_id)
    result = _candidate_item_from_row(
        connection.execute("SELECT * FROM candidate_items WHERE id = ?", (normalized_id,)).fetchone()
    ) or {}
    result["reused"] = False
    return result


def create_candidate_item(
    db_path: Path,
    *,
    content_hash: object,
    candidate_id: object | None = None,
    grouping_kind: str = "single",
    category_id: int | None = None,
    category_source: str = "manual",
    category_confidence: float | None = None,
    category_evidence: object = None,
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        return _create_item_in_connection(
            connection,
            content_hash=content_hash,
            candidate_id=candidate_id,
            grouping_kind=grouping_kind,
            category_id=category_id,
            category_source=category_source,
            category_confidence=category_confidence,
            category_evidence=category_evidence,
            created_by_user_id=created_by_user_id,
        )


create_candidate = create_candidate_item


def _add_asset_in_connection(
    connection: sqlite3.Connection,
    *,
    candidate_id: object,
    blob_sha256: object,
    asset_role: object = "image",
    original_name: object = "",
    sort_order: int | None = None,
) -> dict[str, Any]:
    candidate = _require_candidate(connection, candidate_id)
    normalized_id = str(candidate["id"])
    digest = _sha256(blob_sha256, label="素材 SHA-256")
    if _get_blob_in_connection(connection, digest) is None:
        raise CandidateNotFoundError("候选素材文件不存在。")
    role = _text(asset_role, label="素材用途", required=True, limit=40)
    normalized_original_name = _text(original_name, label="原文件名", limit=255)
    existing = connection.execute(
        "SELECT * FROM candidate_item_assets WHERE candidate_id = ? AND blob_sha256 = ?",
        (normalized_id, digest),
    ).fetchone()
    if existing is not None:
        normalized_order = (
            int(existing["sort_order"])
            if sort_order is None
            else max(int(sort_order), 0)
        )
        if (
            str(existing["asset_role"] or "") != role
            or int(existing["sort_order"] or 0) != normalized_order
        ):
            raise CandidateConflictError(
                "相同候选图片已对应不同用途或排序，禁止静默复用。"
            )
        result = dict(existing)
        result["reused"] = True
        return result
    if sort_order is None:
        order_row = connection.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order FROM candidate_item_assets WHERE candidate_id = ?",
            (normalized_id,),
        ).fetchone()
        normalized_order = int(order_row["next_order"] if order_row is not None else 0)
    else:
        normalized_order = max(int(sort_order), 0)
    cursor = connection.execute(
        """
        INSERT INTO candidate_item_assets (
            candidate_id, blob_sha256, asset_role, original_name, sort_order, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            normalized_id,
            digest,
            role,
            normalized_original_name,
            normalized_order,
            time.time(),
        ),
    )
    connection.execute(
        "UPDATE candidate_items SET updated_at = ? WHERE id = ?", (time.time(), normalized_id)
    )
    _mark_search_pending(connection, normalized_id)
    result = dict(
        connection.execute(
            "SELECT * FROM candidate_item_assets WHERE id = ?", (int(cursor.lastrowid),)
        ).fetchone()
    )
    result["reused"] = False
    return result


def add_candidate_asset(
    db_path: Path,
    *,
    candidate_id: object,
    blob_sha256: object,
    asset_role: object = "image",
    original_name: object = "",
    sort_order: int | None = None,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        return _add_asset_in_connection(
            connection,
            candidate_id=candidate_id,
            blob_sha256=blob_sha256,
            asset_role=asset_role,
            original_name=original_name,
            sort_order=sort_order,
        )


def _add_source_in_connection(
    connection: sqlite3.Connection,
    *,
    candidate_id: object,
    source_type: object,
    source_ref: object = "",
    original_name: object = "",
    metadata: Mapping[str, object] | None = None,
    import_batch_id: object | None = None,
) -> dict[str, Any]:
    candidate = _require_candidate(connection, candidate_id)
    normalized_id = str(candidate["id"])
    normalized_type = _text(source_type, label="来源类型", required=True, limit=80)
    normalized_ref = _text(source_ref, label="来源标识", limit=1000)
    normalized_original_name = _text(original_name, label="来源文件名", limit=255)
    normalized_metadata = dict(metadata or {})
    normalized_metadata_json = _json(normalized_metadata)
    normalized_batch = _candidate_uuid(import_batch_id) if import_batch_id not in (None, "") else None
    if normalized_batch is not None and connection.execute(
        "SELECT 1 FROM candidate_import_batches WHERE id = ?", (normalized_batch,)
    ).fetchone() is None:
        raise CandidateNotFoundError("候选素材导入批次不存在。")
    existing = connection.execute(
        """
        SELECT * FROM candidate_sources
        WHERE candidate_id = ? AND source_type = ? AND source_ref = ?
        """,
        (normalized_id, normalized_type, normalized_ref),
    ).fetchone()
    if existing is not None:
        if (
            str(existing["original_name"] or "") != normalized_original_name
            or str(existing["metadata_json"] or "{}") != normalized_metadata_json
        ):
            raise CandidateConflictError(
                "相同候选来源标识已对应不同文件名或元数据，禁止静默复用。"
            )
        result = dict(existing)
        result["metadata"] = _decode(result.pop("metadata_json", "{}"), {})
        result["reused"] = True
        return result
    cursor = connection.execute(
        """
        INSERT INTO candidate_sources (
            candidate_id, source_type, source_ref, original_name,
            metadata_json, import_batch_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            normalized_id,
            normalized_type,
            normalized_ref,
            normalized_original_name,
            normalized_metadata_json,
            normalized_batch,
            time.time(),
        ),
    )
    result = dict(
        connection.execute("SELECT * FROM candidate_sources WHERE id = ?", (int(cursor.lastrowid),)).fetchone()
    )
    connection.execute(
        "UPDATE candidate_items SET updated_at = ? WHERE id = ?", (time.time(), normalized_id)
    )
    _mark_search_pending(connection, normalized_id)
    result["metadata"] = _decode(result.pop("metadata_json", "{}"), {})
    result["reused"] = False
    return result


def add_candidate_source(
    db_path: Path,
    *,
    candidate_id: object,
    source_type: object,
    source_ref: object = "",
    original_name: object = "",
    metadata: Mapping[str, object] | None = None,
    import_batch_id: object | None = None,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        return _add_source_in_connection(
            connection,
            candidate_id=candidate_id,
            source_type=source_type,
            source_ref=source_ref,
            original_name=original_name,
            metadata=metadata,
            import_batch_id=import_batch_id,
        )


def _add_tag_in_connection(
    connection: sqlite3.Connection,
    *,
    candidate_id: object,
    tag_type: object,
    tag_value: object,
    source: str,
    confidence: float | None = 1.0,
    evidence: object = None,
    decision: str = "accepted",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    candidate = _require_candidate(connection, candidate_id)
    normalized_id = str(candidate["id"])
    normalized_type = _text(tag_type, label="标签类型", required=True, limit=80).casefold()
    display_value, normalized_value = _normalized_tag_value(tag_value)
    normalized_source = str(source or "").strip().lower()
    normalized_decision = str(decision or "accepted").strip().lower()
    if normalized_source not in CANDIDATE_TAG_SOURCES:
        raise ValueError("候选素材标签来源无效。")
    if normalized_decision not in CANDIDATE_TAG_DECISIONS:
        raise ValueError("候选素材标签决定无效。")
    if normalized_source != "manual" and normalized_decision != "accepted":
        raise ValueError("只有人工标签可以明确拒绝。")
    normalized_confidence = float(confidence) if confidence is not None else None
    if normalized_confidence is not None and (
        not math.isfinite(normalized_confidence) or not 0 <= normalized_confidence <= 1
    ):
        raise ValueError("标签置信度必须在 0 到 1 之间。")
    normalized_evidence = evidence if evidence is not None else []
    normalized_evidence_json = _json(normalized_evidence)

    manual = connection.execute(
        """
        SELECT *, 1 AS effective FROM candidate_tags
        WHERE candidate_id = ? AND tag_type = ? AND normalized_value = ?
          AND source = 'manual'
        """,
        (normalized_id, normalized_type, normalized_value),
    ).fetchone()
    if normalized_source != "manual" and manual is not None:
        protected = _tag_from_row(manual) or {}
        protected["protected"] = True
        protected["reused"] = True
        protected["ignored_source"] = normalized_source
        return protected
    if normalized_source == "manual" and manual is not None:
        existing = _tag_from_row(manual) or {}
        if (
            str(existing.get("tag_value") or "") != display_value
            or str(existing.get("decision") or "") != normalized_decision
            or existing.get("confidence") != normalized_confidence
            or _json(existing.get("evidence") or []) != normalized_evidence_json
        ):
            raise CandidateProtectedError(
                "该人工标签已经锁定；如需改变值、置信度、证据或决定，应走明确的人工修订流程。"
            )
        existing["protected"] = True
        existing["reused"] = True
        return existing

    existing = connection.execute(
        """
        SELECT *, 1 AS effective FROM candidate_tags
        WHERE candidate_id = ? AND tag_type = ? AND normalized_value = ? AND source = ?
        """,
        (normalized_id, normalized_type, normalized_value, normalized_source),
    ).fetchone()
    if existing is not None:
        result = _tag_from_row(existing) or {}
        if (
            str(result.get("tag_value") or "") != display_value
            or str(result.get("decision") or "") != normalized_decision
            or result.get("confidence") != normalized_confidence
            or _json(result.get("evidence") or []) != normalized_evidence_json
        ):
            raise CandidateConflictError(
                "相同候选标签键已对应不同置信度、证据或显示值，禁止静默复用。"
            )
        result["reused"] = True
        return result
    now = time.time()
    cursor = connection.execute(
        """
        INSERT INTO candidate_tags (
            candidate_id, tag_type, tag_value, normalized_value, source,
            confidence, evidence_json, decision, is_locked,
            created_by_user_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            normalized_id,
            normalized_type,
            display_value,
            normalized_value,
            normalized_source,
            normalized_confidence,
            normalized_evidence_json,
            normalized_decision,
            1 if normalized_source == "manual" else 0,
            created_by_user_id,
            now,
            now,
        ),
    )
    connection.execute(
        "UPDATE candidate_items SET updated_by_user_id = ?, updated_at = ? WHERE id = ?",
        (created_by_user_id, now, normalized_id),
    )
    _mark_search_pending(connection, normalized_id)
    result = _tag_from_row(
        connection.execute(
            "SELECT *, 1 AS effective FROM candidate_tags WHERE id = ?", (int(cursor.lastrowid),)
        ).fetchone()
    ) or {}
    result["reused"] = False
    return result


def add_candidate_tag(
    db_path: Path,
    *,
    candidate_id: object,
    tag_type: object,
    tag_value: object,
    source: str,
    confidence: float | None = 1.0,
    evidence: object = None,
    decision: str = "accepted",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    """Create a typed tag while honoring locked manual accept/reject decisions."""

    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        return _add_tag_in_connection(
            connection,
            candidate_id=candidate_id,
            tag_type=tag_type,
            tag_value=tag_value,
            source=source,
            confidence=confidence,
            evidence=evidence,
            decision=decision,
            created_by_user_id=created_by_user_id,
        )


def _tag_audit_snapshot(row: sqlite3.Row | Mapping[str, object]) -> dict[str, Any]:
    raw = dict(row)
    if "evidence_json" in raw:
        raw["evidence"] = _decode(raw.pop("evidence_json"), [])
    for helper_key in ("effective", "reused", "protected", "ignored_source"):
        raw.pop(helper_key, None)
    if "is_locked" in raw:
        raw["is_locked"] = bool(raw["is_locked"])
    return raw


def revise_manual_candidate_tag(
    db_path: Path,
    *,
    candidate_id: object,
    tag_type: object,
    tag_value: object,
    decision: str,
    confidence: float | None = None,
    evidence: object = None,
    reason: object = "",
    user_id: int | None = None,
) -> dict[str, Any]:
    """Explicitly revise a locked manual tag and retain before/after evidence."""

    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    normalized_type = _text(
        tag_type, label="标签类型", required=True, limit=80
    ).casefold()
    _display_value, normalized_value = _normalized_tag_value(tag_value)
    normalized_decision = str(decision or "").strip().lower()
    if normalized_decision not in CANDIDATE_TAG_DECISIONS:
        raise ValueError("候选素材标签决定无效。")
    normalized_reason = _text(reason, label="人工标签修订原因", limit=1000)
    with _connect(Path(db_path)) as connection:
        _require_candidate(connection, normalized_id)
        existing = connection.execute(
            """
            SELECT * FROM candidate_tags
            WHERE candidate_id = ? AND tag_type = ? AND normalized_value = ?
              AND source = 'manual'
            """,
            (normalized_id, normalized_type, normalized_value),
        ).fetchone()
        if existing is None:
            raise CandidateNotFoundError("待修订的人工标签不存在。")
        if not bool(existing["is_locked"]):
            raise CandidateProtectedError("人工标签未处于锁定状态，拒绝无审计修订。")
        normalized_confidence = (
            float(existing["confidence"])
            if confidence is None and existing["confidence"] is not None
            else (float(confidence) if confidence is not None else None)
        )
        if normalized_confidence is not None and (
            not math.isfinite(normalized_confidence) or not 0 <= normalized_confidence <= 1
        ):
            raise ValueError("标签置信度必须在 0 到 1 之间。")
        normalized_evidence = (
            _decode(existing["evidence_json"], []) if evidence is None else evidence
        )
        normalized_evidence_json = _json(normalized_evidence)
        old_snapshot = _tag_audit_snapshot(existing)
        now = time.time()
        connection.execute(
            """
            UPDATE candidate_tags
            SET confidence = ?, evidence_json = ?, decision = ?, is_locked = 1,
                updated_at = ?
            WHERE id = ? AND source = 'manual' AND is_locked = 1
            """,
            (
                normalized_confidence,
                normalized_evidence_json,
                normalized_decision,
                now,
                int(existing["id"]),
            ),
        )
        current = connection.execute(
            "SELECT * FROM candidate_tags WHERE id = ?", (int(existing["id"]),)
        ).fetchone()
        if current is None:
            raise CandidateConflictError("人工标签在修订过程中消失。")
        new_snapshot = _tag_audit_snapshot(current)
        cursor = connection.execute(
            """
            INSERT INTO candidate_tag_history (
                tag_id, candidate_id, old_snapshot_json, new_snapshot_json,
                reason, revised_by_user_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(existing["id"]),
                normalized_id,
                _json(old_snapshot),
                _json(new_snapshot),
                normalized_reason,
                user_id,
                now,
            ),
        )
        connection.execute(
            "UPDATE candidate_items SET updated_by_user_id = ?, updated_at = ? WHERE id = ?",
            (user_id, now, normalized_id),
        )
        _mark_search_pending(connection, normalized_id)
        result = _tag_from_row(current) or {}
        result["revision_id"] = int(cursor.lastrowid)
        result["reused"] = False
        return result


def list_manual_candidate_tag_history(
    db_path: Path, *, candidate_id: object, tag_id: int | None = None
) -> list[dict[str, Any]]:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    clauses = ["candidate_id = ?"]
    params: list[object] = [normalized_id]
    if tag_id is not None:
        clauses.append("tag_id = ?")
        params.append(int(tag_id))
    with _connect(Path(db_path)) as connection:
        rows = connection.execute(
            f"""
            SELECT * FROM candidate_tag_history
            WHERE {' AND '.join(clauses)} ORDER BY id
            """,
            params,
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["old_snapshot"] = _decode(item.pop("old_snapshot_json", "{}"), {})
        item["new_snapshot"] = _decode(item.pop("new_snapshot_json", "{}"), {})
        result.append(item)
    return result


def list_candidate_tags(
    db_path: Path,
    *,
    candidate_id: object,
    include_suppressed: bool = False,
    include_rejected: bool = False,
) -> list[dict[str, Any]]:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    clauses = ["t.candidate_id = ?"]
    params: list[object] = [normalized_id]
    if not include_suppressed:
        clauses.append(
            """(
                t.source = 'manual' OR NOT EXISTS (
                    SELECT 1 FROM candidate_tags manual
                    WHERE manual.candidate_id = t.candidate_id
                      AND manual.tag_type = t.tag_type
                      AND manual.normalized_value = t.normalized_value
                      AND manual.source = 'manual'
                )
            )"""
        )
    if not include_rejected:
        clauses.append("t.decision = 'accepted'")
    with _connect(Path(db_path)) as connection:
        rows = connection.execute(
            f"""
            SELECT t.*,
                   CASE WHEN t.source = 'manual' OR NOT EXISTS (
                       SELECT 1 FROM candidate_tags manual
                       WHERE manual.candidate_id = t.candidate_id
                         AND manual.tag_type = t.tag_type
                         AND manual.normalized_value = t.normalized_value
                         AND manual.source = 'manual'
                   ) THEN 1 ELSE 0 END AS effective
            FROM candidate_tags t
            WHERE {' AND '.join(clauses)}
            ORDER BY t.tag_type, t.normalized_value,
                     CASE t.source WHEN 'manual' THEN 0 WHEN 'import' THEN 1 ELSE 2 END,
                     t.id
            """,
            params,
        ).fetchall()
    return [_tag_from_row(row) or {} for row in rows]


def set_candidate_category(
    db_path: Path,
    candidate_id: object,
    *,
    category_id: int | None,
    source: str = "manual",
    confidence: float | None = None,
    evidence: object = None,
    user_id: int | None = None,
    preserve_manual: bool = True,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    requested_source = str(source or "").strip().lower()
    with _connect(Path(db_path)) as connection:
        existing = _require_candidate(connection, normalized_id)
        normalized_category_id = _validate_category(connection, category_id)
        normalized_source, normalized_confidence, normalized_evidence = _category_metadata(
            category_id=normalized_category_id,
            source=requested_source,
            confidence=confidence,
            evidence=evidence,
        )
        if (
            requested_source != "manual"
            and str(existing["category_source"] or "") == "manual"
        ):
            result = _candidate_item_from_row(existing) or {}
            result["protected"] = True
            return result
        if normalized_category_id is None and requested_source != "manual":
            raise CandidateProtectedError("只有人工操作可以清空候选素材品类。")
        now = time.time()
        connection.execute(
            """
            UPDATE candidate_items
            SET category_id = ?, category_source = ?, category_confidence = ?,
                category_evidence_json = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                normalized_category_id,
                normalized_source if normalized_category_id is not None else "",
                normalized_confidence,
                _json(normalized_evidence),
                user_id,
                now,
                normalized_id,
            ),
        )
        _mark_search_pending(connection, normalized_id)
        result = _candidate_item_from_row(
            connection.execute("SELECT * FROM candidate_items WHERE id = ?", (normalized_id,)).fetchone()
        ) or {}
        result["protected"] = False
        return result


def set_candidate_status(
    db_path: Path,
    candidate_id: object,
    *,
    status: str,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in CANDIDATE_STATUSES:
        raise ValueError("候选素材状态无效。")
    with _connect(Path(db_path)) as connection:
        existing = _require_candidate(connection, normalized_id)
        current_status = str(existing["status"] or "")
        if normalized_status == "promoted":
            raise CandidateProtectedError("候选素材只能通过正式产品创建流程标记为已转产品。")
        if current_status == "promoted":
            raise CandidateProtectedError("已转正式产品的候选素材不能归档或恢复。")
        if normalized_status == current_status:
            return _candidate_item_from_row(existing) or {}
        if (current_status, normalized_status) not in {
            ("active", "archived"),
            ("archived", "active"),
        }:
            raise CandidateProtectedError("候选素材状态转换无效。")
        now = time.time()
        cursor = connection.execute(
            """
            UPDATE candidate_items
            SET status = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ? AND status = ?
              AND NOT EXISTS (
                  SELECT 1 FROM candidate_product_links
                  WHERE candidate_id = candidate_items.id
              )
            """,
            (normalized_status, user_id, now, normalized_id, current_status),
        )
        if int(cursor.rowcount or 0) != 1:
            latest = _require_candidate(connection, normalized_id)
            if str(latest["status"] or "") == "promoted":
                raise CandidateProtectedError("已转正式产品的候选素材不能归档或恢复。")
            linked = connection.execute(
                "SELECT 1 FROM candidate_product_links WHERE candidate_id = ? LIMIT 1",
                (normalized_id,),
            ).fetchone()
            if linked is not None:
                raise CandidateProtectedError("已关联正式产品的候选素材不能归档或恢复。")
            raise CandidateConflictError("候选素材状态已变化，请刷新后重试。")
        result = _candidate_item_from_row(
            connection.execute("SELECT * FROM candidate_items WHERE id = ?", (normalized_id,)).fetchone()
        )
    return result or {}


def _import_batch_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row(row)
    if item is None:
        return None
    item["summary"] = _decode(item.pop("summary_json", "{}"), {})
    item["reused"] = bool(item.get("reused", False))
    return item


def get_candidate_import_batch(db_path: Path, batch_id: object) -> dict[str, Any] | None:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(batch_id)
    with _connect(Path(db_path)) as connection:
        return _import_batch_from_row(
            connection.execute(
                "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
            ).fetchone()
        )


def get_candidate_import_batch_by_manifest(
    db_path: Path, manifest_hash: object
) -> dict[str, Any] | None:
    ensure_candidate_store(db_path)
    digest = _sha256(manifest_hash, label="Manifest SHA-256")
    with _connect(Path(db_path)) as connection:
        return _import_batch_from_row(
            connection.execute(
                """
                SELECT * FROM candidate_import_batches
                WHERE manifest_hash = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (digest,),
            ).fetchone()
        )


def create_candidate_import_batch(
    db_path: Path,
    *,
    idempotency_key: object,
    manifest_hash: object = "",
    source_name: object = "",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    normalized_key = _text(
        idempotency_key, label="候选素材导入幂等键", required=True, limit=200
    )
    normalized_manifest = (
        _sha256(manifest_hash, label="Manifest SHA-256") if str(manifest_hash or "").strip() else ""
    )
    normalized_source = _text(source_name, label="候选素材来源名", limit=500)
    with _connect(Path(db_path)) as connection:
        existing = connection.execute(
            "SELECT * FROM candidate_import_batches WHERE idempotency_key = ?",
            (normalized_key,),
        ).fetchone()
        if existing is not None:
            item = _import_batch_from_row(existing) or {}
            if (
                str(item.get("manifest_hash") or "") != normalized_manifest
                or str(item.get("source_name") or "") != normalized_source
            ):
                raise CandidateConflictError("导入幂等键已对应其他 manifest 或来源。")
            item["reused"] = True
            return item
        if normalized_manifest:
            existing_manifest = connection.execute(
                "SELECT * FROM candidate_import_batches WHERE manifest_hash = ?",
                (normalized_manifest,),
            ).fetchone()
            if existing_manifest is not None:
                item = _import_batch_from_row(existing_manifest) or {}
                item["reused"] = True
                item["reused_by_manifest"] = True
                return item
        now = time.time()
        batch_id = str(uuid.uuid4())
        try:
            connection.execute(
                """
                INSERT INTO candidate_import_batches (
                    id, idempotency_key, manifest_hash, source_name, status,
                    created_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'started', ?, ?, ?)
                """,
                (
                    batch_id,
                    normalized_key,
                    normalized_manifest,
                    normalized_source,
                    created_by_user_id,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            concurrent = connection.execute(
                """
                SELECT * FROM candidate_import_batches
                WHERE idempotency_key = ? OR (? != '' AND manifest_hash = ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (normalized_key, normalized_manifest, normalized_manifest),
            ).fetchone()
            if concurrent is None:
                raise CandidateConflictError("候选素材导入批次唯一键冲突。") from exc
            item = _import_batch_from_row(concurrent) or {}
            if str(item.get("manifest_hash") or "") != normalized_manifest:
                raise CandidateConflictError("导入幂等键已对应其他 manifest。") from exc
            item["reused"] = True
            return item
        connection.execute(
            """
            INSERT INTO candidate_import_history (
                import_batch_id, event_type, payload_json, created_at
            ) VALUES (?, 'batch_created', ?, ?)
            """,
            (batch_id, _json({"manifest_hash": normalized_manifest}), now),
        )
        result = _import_batch_from_row(
            connection.execute(
                "SELECT * FROM candidate_import_batches WHERE id = ?", (batch_id,)
            ).fetchone()
        ) or {}
        result["reused"] = False
        return result


def _candidate_import_inventory(
    connection: sqlite3.Connection, batch_id: str
) -> dict[str, Any]:
    rows = connection.execute(
        """
        SELECT source_item_id, item_kind, candidate_id, blob_sha256, record_id,
               action, source_hash, target_snapshot_json
        FROM candidate_import_items WHERE import_batch_id = ?
        ORDER BY source_item_id, item_kind
        """,
        (batch_id,),
    ).fetchall()
    kind_counts = {kind: 0 for kind in sorted(CANDIDATE_IMPORT_ITEM_KINDS)}
    payload: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        kind = str(item["item_kind"] or "")
        kind_counts[kind] = kind_counts.get(kind, 0) + 1
        payload.append(item)
    return {
        "row_count": len(payload),
        "kind_counts": kind_counts,
        "sha256": hashlib.sha256(_json(payload).encode("utf-8")).hexdigest(),
    }


def update_candidate_import_batch(
    db_path: Path,
    batch_id: object,
    *,
    status: str,
    summary: Mapping[str, object] | None = None,
    error_message: object = "",
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(batch_id)
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in CANDIDATE_IMPORT_STATUSES:
        raise ValueError("候选素材导入批次状态无效。")
    if normalized_status in {"rolled_back", "rollback_partial"}:
        raise ValueError("回滚状态只能由保守回滚函数设置。")
    transitions = {
        "started": {"started", "processing", "completed", "failed"},
        "processing": {"processing", "completed", "failed"},
        "completed": {"completed"},
        "failed": {"failed"},
        "rolled_back": {"rolled_back"},
        "rollback_partial": {"rollback_partial"},
    }
    with _connect(Path(db_path)) as connection:
        existing = connection.execute(
            "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
        ).fetchone()
        if existing is None:
            raise CandidateNotFoundError("候选素材导入批次不存在。")
        previous = str(existing["status"] or "")
        if normalized_status not in transitions.get(previous, {previous}):
            raise CandidateConflictError(
                f"导入批次不能从 {previous or 'unknown'} 变更为 {normalized_status}。"
            )
        now = time.time()
        if summary is not None:
            next_summary: dict[str, object] = dict(summary)
        else:
            decoded_summary = _decode(existing["summary_json"], {})
            next_summary = (
                dict(decoded_summary) if isinstance(decoded_summary, Mapping) else {}
            )
        if normalized_status == "completed":
            next_summary["_candidate_import_inventory"] = _candidate_import_inventory(
                connection, normalized_id
            )
        summary_json = _json(next_summary)
        connection.execute(
            """
            UPDATE candidate_import_batches
            SET status = ?, summary_json = ?, error_message = ?, updated_at = ?,
                completed_at = CASE WHEN ? = 'completed' THEN ? ELSE completed_at END
            WHERE id = ?
            """,
            (
                normalized_status,
                summary_json,
                str(error_message or "")[:2000],
                now,
                normalized_status,
                now,
                normalized_id,
            ),
        )
        connection.execute(
            """
            INSERT INTO candidate_import_history (
                import_batch_id, event_type, payload_json, created_at
            ) VALUES (?, 'batch_status', ?, ?)
            """,
            (normalized_id, _json({"from": previous, "to": normalized_status}), now),
        )
        return _import_batch_from_row(
            connection.execute(
                "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
            ).fetchone()
        ) or {}


def _created_import_target_exists(
    connection: sqlite3.Connection, item: sqlite3.Row
) -> bool:
    """Return whether a row created by an old attempt still exists."""

    if str(item["action"] or "") != "created":
        return False
    kind = str(item["item_kind"] or "")
    candidate_id = str(item["candidate_id"] or "")
    blob_sha256 = str(item["blob_sha256"] or "")
    record_id = str(item["record_id"] or "")
    if candidate_id and connection.execute(
        "SELECT 1 FROM candidate_items WHERE id = ?", (candidate_id,)
    ).fetchone() is not None:
        return True
    if kind == "blob" and blob_sha256 and connection.execute(
        "SELECT 1 FROM candidate_blobs WHERE sha256 = ?", (blob_sha256,)
    ).fetchone() is not None:
        return True
    table_and_key = {
        "asset": ("candidate_item_assets", "id"),
        "source": ("candidate_sources", "id"),
        "tag": ("candidate_tags", "id"),
        "link": ("candidate_product_links", "id"),
    }.get(kind)
    if table_and_key is not None and record_id:
        try:
            normalized_record_id = int(record_id)
        except ValueError:
            return True
        table, key = table_and_key
        return connection.execute(
            f"SELECT 1 FROM {table} WHERE {key} = ?", (normalized_record_id,)
        ).fetchone() is not None
    return False


def restart_candidate_import_batch(
    db_path: Path,
    batch_id: object,
    *,
    summary: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Reopen only a fully rolled-back, target-clean import batch.

    Old item ledgers are copied to append-only history before their unique keys
    are released.  ``rollback_partial`` is intentionally not recoverable here.
    """

    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(batch_id)
    with _connect(Path(db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        batch = connection.execute(
            "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
        ).fetchone()
        if batch is None:
            raise CandidateNotFoundError("候选素材导入批次不存在。")
        status = str(batch["status"] or "")
        if status == "rollback_partial":
            raise CandidateConflictError("部分回滚批次含有需人工处理的记录，禁止自动重启。")
        if status != "rolled_back":
            raise CandidateConflictError("只有完整回滚的候选素材导入批次可以重启。")
        prior_summary = _decode(batch["summary_json"], {})
        rollback_summary = (
            dict(prior_summary.get("rollback") or {})
            if isinstance(prior_summary, Mapping)
            else {}
        )
        if list(rollback_summary.get("blocked_candidates") or []):
            raise CandidateConflictError("回滚记录仍含被保护的候选素材，禁止自动重启。")
        items = connection.execute(
            "SELECT * FROM candidate_import_items WHERE import_batch_id = ? ORDER BY id",
            (normalized_id,),
        ).fetchall()
        unsafe = [int(item["id"]) for item in items if _created_import_target_exists(connection, item)]
        if unsafe:
            raise CandidateConflictError("回滚批次仍有本批次创建的目标记录，禁止自动重启。")

        now = time.time()
        for item in items:
            connection.execute(
                """
                INSERT INTO candidate_import_history (
                    import_batch_id, import_item_id, event_type, payload_json, created_at
                ) VALUES (?, ?, 'restart_archived_item', ?, ?)
                """,
                (normalized_id, int(item["id"]), _json(dict(item)), now),
            )
        connection.execute(
            "DELETE FROM candidate_import_items WHERE import_batch_id = ?", (normalized_id,)
        )
        next_summary = dict(summary or {})
        connection.execute(
            """
            UPDATE candidate_import_batches
            SET status = 'started', summary_json = ?, error_message = '',
                updated_at = ?, completed_at = 0, rolled_back_at = 0
            WHERE id = ?
            """,
            (_json(next_summary), now, normalized_id),
        )
        connection.execute(
            """
            INSERT INTO candidate_import_history (
                import_batch_id, event_type, payload_json, created_at
            ) VALUES (?, 'batch_restarted', ?, ?)
            """,
            (
                normalized_id,
                _json({"archived_item_count": len(items), "prior_status": status}),
                now,
            ),
        )
        result = _import_batch_from_row(
            connection.execute(
                "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
            ).fetchone()
        ) or {}
        result["restarted"] = True
        result["archived_item_count"] = len(items)
        connection.commit()
        return result


def list_candidate_import_batches(
    db_path: Path, *, limit: int = 50
) -> list[dict[str, Any]]:
    ensure_candidate_store(db_path)
    safe_limit = min(max(int(limit), 1), 500)
    with _connect(Path(db_path)) as connection:
        rows = connection.execute(
            "SELECT * FROM candidate_import_batches ORDER BY created_at DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
    return [_import_batch_from_row(row) or {} for row in rows]


def _require_writable_batch(
    connection: sqlite3.Connection, batch_id: object
) -> sqlite3.Row:
    normalized_id = _candidate_uuid(batch_id)
    row = connection.execute(
        "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
    ).fetchone()
    if row is None:
        raise CandidateNotFoundError("候选素材导入批次不存在。")
    if str(row["status"] or "") not in {"started", "processing"}:
        raise CandidateConflictError("候选素材导入批次当前不允许继续写入。")
    return row


def _record_import_item(
    connection: sqlite3.Connection,
    *,
    import_batch_id: str,
    source_item_id: str,
    item_kind: str,
    candidate_id: str | None,
    blob_sha256: str = "",
    record_id: object = "",
    action: str,
    source_hash: str = "",
    snapshot: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    if item_kind not in CANDIDATE_IMPORT_ITEM_KINDS:
        raise ValueError("候选素材导入项目类型无效。")
    if action not in {"created", "reused"}:
        raise ValueError("候选素材导入动作无效。")
    normalized_source_item_id = _text(
        source_item_id, label="导入来源项目 ID", required=True, limit=500
    )
    snapshot_json = _json(dict(snapshot or {}))
    existing = connection.execute(
        """
        SELECT * FROM candidate_import_items
        WHERE import_batch_id = ? AND source_item_id = ? AND item_kind = ?
        """,
        (import_batch_id, normalized_source_item_id, item_kind),
    ).fetchone()
    if existing is not None:
        if (
            str(existing["source_hash"] or "") != str(source_hash or "")
            or str(existing["target_snapshot_json"] or "{}") != snapshot_json
        ):
            raise CandidateConflictError("同一导入来源项目对应了不同内容。")
        result = dict(existing)
        result["reused_record"] = True
        return result
    cursor = connection.execute(
        """
        INSERT INTO candidate_import_items (
            import_batch_id, source_item_id, item_kind, candidate_id,
            blob_sha256, record_id, action, source_hash,
            target_snapshot_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            import_batch_id,
            normalized_source_item_id,
            item_kind,
            candidate_id,
            blob_sha256,
            str(record_id or ""),
            action,
            source_hash,
            snapshot_json,
            time.time(),
        ),
    )
    item_id = int(cursor.lastrowid)
    connection.execute(
        """
        INSERT INTO candidate_import_history (
            import_batch_id, import_item_id, event_type, payload_json, created_at
        ) VALUES (?, ?, 'item_recorded', ?, ?)
        """,
        (import_batch_id, item_id, _json({"item_kind": item_kind, "action": action}), time.time()),
    )
    result = dict(
        connection.execute(
            "SELECT * FROM candidate_import_items WHERE id = ?", (item_id,)
        ).fetchone()
    )
    result["reused_record"] = False
    return result


def _candidate_payload_in_connection(
    connection: sqlite3.Connection, candidate_id: str
) -> dict[str, Any] | None:
    item_row = connection.execute(
        "SELECT * FROM candidate_items WHERE id = ?", (candidate_id,)
    ).fetchone()
    item = _candidate_item_from_row(item_row)
    if item is None:
        return None
    category_name = ""
    category_aliases: list[str] = []
    if item.get("category_id") is not None and _table_exists(connection, "product_categories"):
        category = connection.execute(
            "SELECT name, aliases_json FROM product_categories WHERE id = ? AND is_active = 1",
            (int(item["category_id"]),),
        ).fetchone()
        if category is not None:
            category_name = str(category["name"] or "")
            decoded_aliases = _decode(category["aliases_json"], [])
            if isinstance(decoded_aliases, list):
                category_aliases = [
                    str(alias).strip() for alias in decoded_aliases if str(alias).strip()
                ]
    item["category_name"] = category_name
    item["category_aliases"] = category_aliases
    item["assets"] = [
        dict(row)
        for row in connection.execute(
            """
            SELECT a.id, a.candidate_id, a.blob_sha256, a.asset_role,
                   a.original_name, a.sort_order, a.created_at,
                   b.stored_relpath, b.mimetype, b.size_bytes, b.width, b.height
            FROM candidate_item_assets a
            JOIN candidate_blobs b ON b.sha256 = a.blob_sha256
            WHERE a.candidate_id = ?
            ORDER BY a.sort_order, a.id
            """,
            (candidate_id,),
        ).fetchall()
    ]
    source_rows = connection.execute(
        "SELECT * FROM candidate_sources WHERE candidate_id = ? ORDER BY id",
        (candidate_id,),
    ).fetchall()
    item["sources"] = []
    for row in source_rows:
        source = dict(row)
        source["metadata"] = _decode(source.pop("metadata_json", "{}"), {})
        item["sources"].append(source)

    tag_rows = connection.execute(
        """
        SELECT t.*,
               CASE WHEN t.source = 'manual' OR NOT EXISTS (
                   SELECT 1 FROM candidate_tags manual
                   WHERE manual.candidate_id = t.candidate_id
                     AND manual.tag_type = t.tag_type
                     AND manual.normalized_value = t.normalized_value
                     AND manual.source = 'manual'
               ) THEN 1 ELSE 0 END AS effective
        FROM candidate_tags t WHERE t.candidate_id = ?
        ORDER BY t.tag_type, t.normalized_value,
                 CASE t.source WHEN 'manual' THEN 0 WHEN 'import' THEN 1 ELSE 2 END,
                 t.id
        """,
        (candidate_id,),
    ).fetchall()
    item["all_tags"] = [_tag_from_row(row) or {} for row in tag_rows]
    item["tags"] = [
        tag
        for tag in item["all_tags"]
        if tag.get("effective") and tag.get("decision") == "accepted"
    ]
    profile = connection.execute(
        "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?", (candidate_id,)
    ).fetchone()
    item["search_profile"] = dict(profile) if profile is not None else None
    if item["search_profile"] is not None:
        item["search_profile"]["structured"] = _decode(
            item["search_profile"].pop("structured_json", "{}"), {}
        )
        item["search_profile"]["embedding"] = _decode(
            item["search_profile"].pop("embedding_json", "[]"), []
        )
    item["product_links"] = [
        dict(row)
        for row in connection.execute(
            "SELECT * FROM candidate_product_links WHERE candidate_id = ? ORDER BY id",
            (candidate_id,),
        ).fetchall()
    ]
    item["primary_asset"] = item["assets"][0] if item["assets"] else None
    return item


def get_candidate_item(db_path: Path, candidate_id: object) -> dict[str, Any] | None:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    with _connect(Path(db_path)) as connection:
        return _candidate_payload_in_connection(connection, normalized_id)


def get_candidate_items_by_ids(
    db_path: Path,
    candidate_ids: Sequence[object],
) -> dict[str, dict[str, Any]]:
    """Read at most 200 complete candidate projections with a fixed query budget."""

    normalized_ids: list[str] = []
    seen: set[str] = set()
    for value in candidate_ids:
        candidate_id = _candidate_uuid(value)
        if candidate_id not in seen:
            seen.add(candidate_id)
            normalized_ids.append(candidate_id)
    if len(normalized_ids) > 200:
        raise ValueError("单次批量读取最多支持 200 个候选素材。")
    if not normalized_ids:
        return {}

    placeholders = ",".join("?" for _value in normalized_ids)
    with _connect_readonly(Path(db_path)) as connection:
        if _table_exists(connection, "product_categories"):
            item_rows = connection.execute(
                f"""
                SELECT i.*, COALESCE(c.name, '') AS category_name,
                       COALESCE(c.aliases_json, '[]') AS category_aliases_json
                FROM candidate_items i
                LEFT JOIN product_categories c
                  ON c.id = i.category_id AND c.is_active = 1
                WHERE i.id IN ({placeholders})
                """,
                normalized_ids,
            ).fetchall()
        else:
            item_rows = connection.execute(
                f"""
                SELECT i.*, '' AS category_name, '[]' AS category_aliases_json
                FROM candidate_items i
                WHERE i.id IN ({placeholders})
                """,
                normalized_ids,
            ).fetchall()

        items_by_id: dict[str, dict[str, Any]] = {}
        for row in item_rows:
            item = _candidate_item_from_row(row) or {}
            candidate_id = str(item.get("id") or "")
            decoded_aliases = _decode(item.pop("category_aliases_json", "[]"), [])
            item["category_name"] = str(item.get("category_name") or "")
            item["category_aliases"] = (
                [str(alias).strip() for alias in decoded_aliases if str(alias).strip()]
                if isinstance(decoded_aliases, list)
                else []
            )
            item["assets"] = []
            item["sources"] = []
            item["all_tags"] = []
            item["tags"] = []
            item["search_profile"] = None
            item["product_links"] = []
            item["primary_asset"] = None
            items_by_id[candidate_id] = item

        asset_rows = connection.execute(
            f"""
            SELECT a.id, a.candidate_id, a.blob_sha256, a.asset_role,
                   a.original_name, a.sort_order, a.created_at,
                   b.stored_relpath, b.mimetype, b.size_bytes, b.width, b.height
            FROM candidate_item_assets a
            JOIN candidate_blobs b ON b.sha256 = a.blob_sha256
            WHERE a.candidate_id IN ({placeholders})
            ORDER BY a.candidate_id, a.sort_order, a.id
            """,
            normalized_ids,
        ).fetchall()
        for row in asset_rows:
            candidate_id = str(row["candidate_id"] or "")
            if candidate_id in items_by_id:
                items_by_id[candidate_id]["assets"].append(dict(row))

        source_rows = connection.execute(
            f"""
            SELECT * FROM candidate_sources
            WHERE candidate_id IN ({placeholders})
            ORDER BY candidate_id, id
            """,
            normalized_ids,
        ).fetchall()
        for row in source_rows:
            source = dict(row)
            candidate_id = str(source.get("candidate_id") or "")
            source["metadata"] = _decode(source.pop("metadata_json", "{}"), {})
            if candidate_id in items_by_id:
                items_by_id[candidate_id]["sources"].append(source)

        tag_rows = connection.execute(
            f"""
            SELECT t.*,
                   CASE WHEN t.source = 'manual' OR NOT EXISTS (
                       SELECT 1 FROM candidate_tags manual
                       WHERE manual.candidate_id = t.candidate_id
                         AND manual.tag_type = t.tag_type
                         AND manual.normalized_value = t.normalized_value
                         AND manual.source = 'manual'
                   ) THEN 1 ELSE 0 END AS effective
            FROM candidate_tags t
            WHERE t.candidate_id IN ({placeholders})
            ORDER BY t.candidate_id, t.tag_type, t.normalized_value,
                     CASE t.source WHEN 'manual' THEN 0 WHEN 'import' THEN 1 ELSE 2 END,
                     t.id
            """,
            normalized_ids,
        ).fetchall()
        for row in tag_rows:
            tag = _tag_from_row(row) or {}
            candidate_id = str(tag.get("candidate_id") or "")
            if candidate_id in items_by_id:
                items_by_id[candidate_id]["all_tags"].append(tag)

        profile_rows = connection.execute(
            f"""
            SELECT * FROM candidate_search_profiles
            WHERE candidate_id IN ({placeholders})
            """,
            normalized_ids,
        ).fetchall()
        for row in profile_rows:
            profile = dict(row)
            candidate_id = str(profile.get("candidate_id") or "")
            profile["structured"] = _decode(profile.pop("structured_json", "{}"), {})
            profile["embedding"] = _decode(profile.pop("embedding_json", "[]"), [])
            if candidate_id in items_by_id:
                items_by_id[candidate_id]["search_profile"] = profile

        link_rows = connection.execute(
            f"""
            SELECT * FROM candidate_product_links
            WHERE candidate_id IN ({placeholders})
            ORDER BY candidate_id, id
            """,
            normalized_ids,
        ).fetchall()
        for row in link_rows:
            link = dict(row)
            candidate_id = str(link.get("candidate_id") or "")
            if candidate_id in items_by_id:
                items_by_id[candidate_id]["product_links"].append(link)

    for item in items_by_id.values():
        item["tags"] = [
            tag
            for tag in item["all_tags"]
            if tag.get("effective") and tag.get("decision") == "accepted"
        ]
        item["primary_asset"] = item["assets"][0] if item["assets"] else None
    return {
        candidate_id: items_by_id[candidate_id]
        for candidate_id in normalized_ids
        if candidate_id in items_by_id
    }


get_candidate = get_candidate_item


def list_candidate_items(
    db_path: Path,
    *,
    query: object = "",
    status: str = "active",
    category_id: int | None = None,
    tag_type: object = "",
    tag_value: object = "",
    index_status: str = "",
    limit: int = 1000,
    offset: int = 0,
) -> list[dict[str, Any]]:
    ensure_candidate_store(db_path)
    clauses: list[str] = []
    params: list[object] = []
    normalized_status = str(status or "").strip().lower()
    if normalized_status:
        if normalized_status not in CANDIDATE_STATUSES:
            raise ValueError("候选素材状态无效。")
        clauses.append("i.status = ?")
        params.append(normalized_status)
    if category_id is not None:
        if int(category_id) == 0:
            clauses.append("i.category_id IS NULL")
        else:
            clauses.append("i.category_id = ?")
            params.append(int(category_id))
    normalized_index_status = str(index_status or "").strip().lower()
    if normalized_index_status:
        if normalized_index_status not in CANDIDATE_INDEX_STATUSES:
            raise ValueError("候选素材索引状态无效。")
        clauses.append("p.index_status = ?")
        params.append(normalized_index_status)
    normalized_tag_type = _text(tag_type, label="标签类型", limit=80).casefold()
    normalized_tag_value = " ".join(str(tag_value or "").strip().casefold().split())
    if normalized_tag_type or normalized_tag_value:
        tag_conditions = ["t.candidate_id = i.id", "t.decision = 'accepted'"]
        if normalized_tag_type:
            tag_conditions.append("t.tag_type = ?")
            params.append(normalized_tag_type)
        if normalized_tag_value:
            tag_conditions.append("t.normalized_value = ?")
            params.append(normalized_tag_value)
        tag_conditions.append(
            """(t.source = 'manual' OR NOT EXISTS (
                SELECT 1 FROM candidate_tags m
                WHERE m.candidate_id = t.candidate_id
                  AND m.tag_type = t.tag_type
                  AND m.normalized_value = t.normalized_value
                  AND m.source = 'manual'
            ))"""
        )
        clauses.append(f"EXISTS (SELECT 1 FROM candidate_tags t WHERE {' AND '.join(tag_conditions)})")
    search = " ".join(str(query or "").strip().casefold().split())
    if search:
        clauses.append(
            """(
                lower(i.content_hash) LIKE ? OR EXISTS (
                    SELECT 1 FROM candidate_tags tq
                    WHERE tq.candidate_id = i.id
                      AND tq.decision = 'accepted'
                      AND (tq.source = 'manual' OR NOT EXISTS (
                          SELECT 1 FROM candidate_tags mq
                          WHERE mq.candidate_id = tq.candidate_id
                            AND mq.tag_type = tq.tag_type
                            AND mq.normalized_value = tq.normalized_value
                            AND mq.source = 'manual'
                      ))
                      AND (lower(tq.tag_value) LIKE ? OR lower(tq.tag_type) LIKE ?)
                )
            )"""
        )
        marker = f"%{search}%"
        params.extend([marker, marker, marker])
    where_sql = "WHERE " + " AND ".join(clauses) if clauses else ""
    safe_limit = min(max(int(limit), 1), 5000)
    safe_offset = max(int(offset), 0)
    params.extend([safe_limit, safe_offset])
    with _connect(Path(db_path)) as connection:
        rows = connection.execute(
            f"""
            SELECT i.*, p.index_status, p.error_message,
                   (SELECT a.id FROM candidate_item_assets a
                    WHERE a.candidate_id = i.id ORDER BY a.sort_order, a.id LIMIT 1)
                       AS primary_asset_id,
                   (SELECT a.blob_sha256 FROM candidate_item_assets a
                    WHERE a.candidate_id = i.id ORDER BY a.sort_order, a.id LIMIT 1)
                       AS primary_blob_sha256,
                   (SELECT b.stored_relpath FROM candidate_item_assets a
                    JOIN candidate_blobs b ON b.sha256 = a.blob_sha256
                    WHERE a.candidate_id = i.id ORDER BY a.sort_order, a.id LIMIT 1)
                       AS primary_stored_relpath
            FROM candidate_items i
            JOIN candidate_search_profiles p ON p.candidate_id = i.id
            {where_sql}
            ORDER BY i.updated_at DESC, i.id
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
    return [_candidate_item_from_row(row) or {} for row in rows]


list_candidates = list_candidate_items


def candidate_stats(db_path: Path) -> dict[str, int]:
    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        status_rows = connection.execute(
            "SELECT status, COUNT(*) AS count FROM candidate_items GROUP BY status"
        ).fetchall()
        index_rows = connection.execute(
            "SELECT index_status, COUNT(*) AS count FROM candidate_search_profiles GROUP BY index_status"
        ).fetchall()
        scalar_queries = {
            "total": "SELECT COUNT(*) FROM candidate_items",
            "uncategorized_total": "SELECT COUNT(*) FROM candidate_items WHERE category_id IS NULL",
            "with_asset_total": "SELECT COUNT(DISTINCT candidate_id) FROM candidate_item_assets",
            "blob_total": "SELECT COUNT(*) FROM candidate_blobs",
            "tag_total": "SELECT COUNT(*) FROM candidate_tags",
            "manual_tag_total": "SELECT COUNT(*) FROM candidate_tags WHERE source = 'manual'",
            "rejected_tag_total": "SELECT COUNT(*) FROM candidate_tags WHERE decision = 'rejected'",
            "linked_total": "SELECT COUNT(DISTINCT candidate_id) FROM candidate_product_links",
            "import_batch_total": "SELECT COUNT(*) FROM candidate_import_batches",
        }
        result = {
            name: int(connection.execute(sql).fetchone()[0])
            for name, sql in scalar_queries.items()
        }
    for status in sorted(CANDIDATE_STATUSES):
        result[f"status_{status}"] = 0
    for row in status_rows:
        result[f"status_{row['status']}"] = int(row["count"])
    for status in sorted(CANDIDATE_INDEX_STATUSES):
        result[f"index_{status}"] = 0
    for row in index_rows:
        result[f"index_{row['index_status']}"] = int(row["count"])
    return result


candidate_pool_stats = candidate_stats


def _candidate_snapshot(connection: sqlite3.Connection, candidate_id: str) -> dict[str, Any]:
    item = connection.execute(
        """
        SELECT id, content_hash, grouping_kind, category_id, category_source,
               category_confidence, category_evidence_json, status,
               created_by_user_id, updated_by_user_id, created_at, updated_at, promoted_at
        FROM candidate_items WHERE id = ?
        """,
        (candidate_id,),
    ).fetchone()
    if item is None:
        return {"missing": True, "candidate_id": candidate_id}
    return {
        "item": dict(item),
        "assets": [
            dict(row)
            for row in connection.execute(
                """
                SELECT id, blob_sha256, asset_role, original_name, sort_order, created_at
                FROM candidate_item_assets WHERE candidate_id = ? ORDER BY id
                """,
                (candidate_id,),
            ).fetchall()
        ],
        "sources": [
            dict(row)
            for row in connection.execute(
                """
                SELECT id, source_type, source_ref, original_name, metadata_json,
                       import_batch_id, created_at
                FROM candidate_sources WHERE candidate_id = ? ORDER BY id
                """,
                (candidate_id,),
            ).fetchall()
        ],
        "tags": [
            dict(row)
            for row in connection.execute(
                """
                SELECT id, tag_type, tag_value, normalized_value, source, confidence,
                       evidence_json, decision, is_locked, created_by_user_id,
                       created_at, updated_at
                FROM candidate_tags WHERE candidate_id = ? ORDER BY id
                """,
                (candidate_id,),
            ).fetchall()
        ],
        "links": [
            dict(row)
            for row in connection.execute(
                """
                SELECT id, product_id, link_type, created_by_user_id, created_at
                FROM candidate_product_links WHERE candidate_id = ? ORDER BY id
                """,
                (candidate_id,),
            ).fetchall()
        ],
    }


def _current_import_target_snapshot(
    connection: sqlite3.Connection, import_item: sqlite3.Row
) -> dict[str, Any] | None:
    kind = str(import_item["item_kind"] or "")
    candidate_id = str(import_item["candidate_id"] or "")
    record_id = str(import_item["record_id"] or "")
    if kind == "candidate":
        target_id = candidate_id or record_id
        if not target_id:
            return None
        snapshot = _candidate_snapshot(connection, target_id)
        return None if snapshot.get("missing") else snapshot
    if kind == "blob":
        digest = str(import_item["blob_sha256"] or record_id).lower()
        row = connection.execute(
            "SELECT * FROM candidate_blobs WHERE sha256 = ?", (digest,)
        ).fetchone()
        return dict(row) if row is not None else None
    try:
        numeric_id = int(record_id)
    except (TypeError, ValueError):
        return None
    if kind == "asset":
        row = connection.execute(
            "SELECT * FROM candidate_item_assets WHERE id = ?", (numeric_id,)
        ).fetchone()
        return dict(row) if row is not None else None
    if kind == "source":
        row = connection.execute(
            "SELECT * FROM candidate_sources WHERE id = ?", (numeric_id,)
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["metadata"] = _decode(result.pop("metadata_json", "{}"), {})
        return result
    if kind == "tag":
        row = connection.execute(
            "SELECT * FROM candidate_tags WHERE id = ?", (numeric_id,)
        ).fetchone()
        return _tag_audit_snapshot(row) if row is not None else None
    if kind == "link":
        row = connection.execute(
            "SELECT * FROM candidate_product_links WHERE id = ?", (numeric_id,)
        ).fetchone()
        return dict(row) if row is not None else None
    return None


def _validate_import_item_rows(
    connection: sqlite3.Connection, rows: Sequence[sqlite3.Row]
) -> dict[str, int]:
    counts = {kind: 0 for kind in sorted(CANDIDATE_IMPORT_ITEM_KINDS)}
    for import_item in rows:
        kind = str(import_item["item_kind"] or "")
        expected = _decode(import_item["target_snapshot_json"], {})
        current = _current_import_target_snapshot(connection, import_item)
        if current is None:
            raise CandidateConflictError(
                f"已记录的候选导入目标缺失：{kind}:{import_item['record_id']}。"
            )
        if _json(current) != _json(expected):
            raise CandidateConflictError(
                f"已记录的候选导入目标已变化：{kind}:{import_item['record_id']}。"
            )
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def validate_candidate_import_batch(
    db_path: Path, batch_id: object
) -> dict[str, Any]:
    """Fail closed unless a completed import and every audited target are intact."""

    normalized_id = _candidate_uuid(batch_id)
    with _connect_readonly(Path(db_path)) as connection:
        required_tables = {
            "candidate_import_batches",
            "candidate_import_items",
            "candidate_items",
            "candidate_blobs",
            "candidate_item_assets",
            "candidate_sources",
            "candidate_tags",
            "candidate_product_links",
        }
        missing_tables = sorted(
            table for table in required_tables if not _table_exists(connection, table)
        )
        if missing_tables:
            raise CandidateConflictError("候选素材池 schema 不完整，不能零写重放。")
        batch = connection.execute(
            "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
        ).fetchone()
        if batch is None:
            raise CandidateNotFoundError("候选素材导入批次不存在。")
        return _validate_completed_import_batch_in_connection(connection, batch)


def _validate_completed_import_batch_in_connection(
    connection: sqlite3.Connection, batch: sqlite3.Row
) -> dict[str, Any]:
    normalized_id = str(batch["id"])
    if str(batch["status"] or "") != "completed":
        raise CandidateConflictError("只有已完成批次可以作为零写重放依据。")
    summary = _decode(batch["summary_json"], {})
    stored_inventory = (
        dict(summary.get("_candidate_import_inventory") or {})
        if isinstance(summary, Mapping)
        else {}
    )
    if not stored_inventory:
        raise CandidateConflictError("已完成批次缺少不可变导入清单，不能零写重放。")
    current_inventory = _candidate_import_inventory(connection, normalized_id)
    if _json(current_inventory) != _json(stored_inventory):
        raise CandidateConflictError("已完成批次的导入清单缺失或已变化，不能零写重放。")
    rows = connection.execute(
        """
        SELECT * FROM candidate_import_items
        WHERE import_batch_id = ? ORDER BY id
        """,
        (normalized_id,),
    ).fetchall()
    counts = _validate_import_item_rows(connection, rows)
    return {
        "valid": True,
        "batch_id": normalized_id,
        "manifest_hash": str(batch["manifest_hash"] or ""),
        "item_count": len(rows),
        "kind_counts": counts,
        "inventory": current_inventory,
    }


def _validate_import_source_replay(
    connection: sqlite3.Connection,
    *,
    batch_id: str,
    source_item_id: str,
    candidate_id: str,
    blob_inputs: Sequence[Mapping[str, object]],
    source_inputs: Sequence[Mapping[str, object]],
    tag_inputs: Sequence[Mapping[str, object]],
) -> None:
    expected_keys: set[tuple[str, str]] = {(source_item_id, "candidate")}
    for blob_input in blob_inputs:
        digest = _sha256(blob_input.get("sha256"), label="素材 SHA-256")
        expected_keys.add((f"{source_item_id}:blob:{digest}", "blob"))
        expected_keys.add((f"{source_item_id}:asset:{digest}", "asset"))
    expected_keys.update(
        (f"{source_item_id}:source:{index}", "source")
        for index, _source in enumerate(source_inputs)
    )
    expected_keys.update(
        (f"{source_item_id}:tag:{index}", "tag")
        for index, _tag in enumerate(tag_inputs)
    )
    rows = connection.execute(
        """
        SELECT * FROM candidate_import_items
        WHERE import_batch_id = ? AND candidate_id = ?
        ORDER BY id
        """,
        (batch_id, candidate_id),
    ).fetchall()
    by_key = {
        (str(row["source_item_id"]), str(row["item_kind"])): row for row in rows
    }
    missing = sorted(expected_keys - set(by_key))
    if missing:
        raise CandidateConflictError("候选导入重放缺少逐项审计记录，不能返回零写。")
    _validate_import_item_rows(connection, [by_key[key] for key in sorted(expected_keys)])


def create_candidate_for_import(
    db_path: Path,
    *,
    import_batch_id: object,
    source_item_id: object,
    content_hash: object,
    blobs: Sequence[Mapping[str, object]],
    sources: Sequence[Mapping[str, object]] = (),
    tags: Sequence[Mapping[str, object]] = (),
    grouping_kind: str = "single",
    category_id: int | None = None,
    category_source: str = "import",
    category_confidence: float | None = None,
    category_evidence: object = None,
    candidate_id: object | None = None,
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    """Atomically ingest one image-first candidate and its audit records.

    The operation is create-only.  Repeating the same ``source_item_id`` and
    content hash returns the prior result; changing the hash raises a conflict.
    """

    ensure_candidate_store(db_path)
    normalized_batch_id = _candidate_uuid(import_batch_id)
    normalized_source_item = _text(
        source_item_id, label="导入来源项目 ID", required=True, limit=360
    )
    digest = _sha256(content_hash, label="候选内容哈希")
    normalized_grouping_kind = _grouping_kind(grouping_kind)
    requested_category_source = str(category_source or "").strip().lower()
    if category_id in (None, ""):
        requested_category_source = ""
    elif requested_category_source not in {"ai", "import"}:
        raise ValueError("导入流程的品类来源只能是 ai 或 import，不能伪造 manual。")
    digest_category_id = int(category_id) if category_id not in (None, "") else None
    (
        normalized_category_source,
        normalized_category_confidence,
        normalized_category_evidence,
    ) = _category_metadata(
        category_id=digest_category_id,
        source=requested_category_source,
        confidence=category_confidence,
        evidence=category_evidence,
        allowed_sources={"ai", "import"},
    )
    blob_inputs = [dict(value) for value in blobs]
    if not blob_inputs:
        raise ValueError("候选素材至少需要一个图片或文件 blob。")
    source_inputs = [dict(value) for value in sources]
    tag_inputs = [dict(value) for value in tags]
    source_digest = hashlib.sha256(
        _json(
            {
                "content_hash": digest,
                "grouping_kind": normalized_grouping_kind,
                "category_id": digest_category_id,
                "category_source": normalized_category_source,
                "category_confidence": normalized_category_confidence,
                "category_evidence": normalized_category_evidence,
                "candidate_id": (
                    _candidate_uuid(candidate_id)
                    if candidate_id not in (None, "")
                    else ""
                ),
                "blobs": blob_inputs,
                "sources": source_inputs,
                "tags": tag_inputs,
            }
        ).encode("utf-8")
    ).hexdigest()
    with _connect(Path(db_path)) as connection:
        batch = connection.execute(
            "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_batch_id,)
        ).fetchone()
        if batch is None:
            raise CandidateNotFoundError("候选素材导入批次不存在。")
        prior_item = connection.execute(
            """
            SELECT * FROM candidate_import_items
            WHERE import_batch_id = ? AND source_item_id = ? AND item_kind = 'candidate'
            """,
            (normalized_batch_id, normalized_source_item),
        ).fetchone()
        if prior_item is not None:
            if str(prior_item["source_hash"] or "") != source_digest:
                raise CandidateConflictError("同一导入来源项目对应了不同候选内容或品类来源。")
            prior_candidate_id = str(prior_item["candidate_id"] or "")
            if str(batch["status"] or "") == "completed":
                _validate_completed_import_batch_in_connection(connection, batch)
            else:
                _validate_import_source_replay(
                    connection,
                    batch_id=normalized_batch_id,
                    source_item_id=normalized_source_item,
                    candidate_id=prior_candidate_id,
                    blob_inputs=blob_inputs,
                    source_inputs=source_inputs,
                    tag_inputs=tag_inputs,
                )
            prior_candidate = (
                _candidate_payload_in_connection(connection, prior_candidate_id)
                if prior_candidate_id
                else None
            )
            if prior_candidate is None:
                raise CandidateConflictError("该导入项目已经回滚，不能静默复用。")
            prior_candidate["reused"] = True
            return {
                "candidate": prior_candidate,
                "import_item": dict(prior_item),
                "import_item_reused": True,
                "created": {"candidate": 0, "blobs": 0, "assets": 0, "sources": 0, "tags": 0},
                "reused": {"candidate": 1, "blobs": 0, "assets": 0, "sources": 0, "tags": 0},
            }
        _require_writable_batch(connection, normalized_batch_id)
        if str(batch["status"] or "") == "started":
            connection.execute(
                "UPDATE candidate_import_batches SET status = 'processing', updated_at = ? WHERE id = ?",
                (time.time(), normalized_batch_id),
            )

        candidate = _create_item_in_connection(
            connection,
            content_hash=digest,
            candidate_id=candidate_id,
            grouping_kind=normalized_grouping_kind,
            category_id=category_id,
            category_source=normalized_category_source,
            category_confidence=normalized_category_confidence,
            category_evidence=normalized_category_evidence,
            created_by_user_id=created_by_user_id,
        )
        normalized_candidate_id = str(candidate["id"])
        counts_created = {"candidate": 0, "blobs": 0, "assets": 0, "sources": 0, "tags": 0}
        counts_reused = {"candidate": 0, "blobs": 0, "assets": 0, "sources": 0, "tags": 0}
        counts_reused["candidate"] = int(bool(candidate.get("reused")))
        counts_created["candidate"] = 1 - counts_reused["candidate"]

        if candidate.get("reused"):
            expected_assets = [
                (
                    (
                        int(blob_input["sort_order"])
                        if blob_input.get("sort_order") is not None
                        else index
                    ),
                    _sha256(blob_input.get("sha256"), label="素材 SHA-256"),
                    _text(
                        blob_input.get("asset_role", "image"),
                        label="素材用途",
                        required=True,
                        limit=40,
                    ),
                )
                for index, blob_input in enumerate(blob_inputs)
            ]
            current_assets = [
                (
                    int(row["sort_order"]),
                    str(row["blob_sha256"]),
                    str(row["asset_role"]),
                )
                for row in connection.execute(
                    """
                    SELECT blob_sha256, asset_role, sort_order
                    FROM candidate_item_assets WHERE candidate_id = ?
                    ORDER BY sort_order, id
                    """,
                    (normalized_candidate_id,),
                ).fetchall()
            ]
            if current_assets != expected_assets:
                raise CandidateConflictError(
                    "相同图片内容的候选素材已对应不同图片集合、用途或顺序，禁止静默合并。"
                )

        for index, blob_input in enumerate(blob_inputs):
            blob = _create_blob_in_connection(
                connection,
                sha256=blob_input.get("sha256"),
                stored_relpath=blob_input.get("stored_relpath", ""),
                mimetype=blob_input.get("mimetype", ""),
                size_bytes=int(blob_input.get("size_bytes") or 0),
                width=int(blob_input.get("width") or 0),
                height=int(blob_input.get("height") or 0),
            )
            blob_action = "reused" if blob.get("reused") else "created"
            counts_reused["blobs"] += int(blob_action == "reused")
            counts_created["blobs"] += int(blob_action == "created")
            blob_snapshot = {
                key: value for key, value in blob.items() if key != "reused"
            }
            _record_import_item(
                connection,
                import_batch_id=normalized_batch_id,
                source_item_id=f"{normalized_source_item}:blob:{blob['sha256']}",
                item_kind="blob",
                candidate_id=normalized_candidate_id,
                blob_sha256=str(blob["sha256"]),
                record_id=str(blob["sha256"]),
                action=blob_action,
                source_hash=str(blob["sha256"]),
                snapshot=blob_snapshot,
            )
            asset = _add_asset_in_connection(
                connection,
                candidate_id=normalized_candidate_id,
                blob_sha256=blob["sha256"],
                asset_role=blob_input.get("asset_role", "image"),
                original_name=blob_input.get("original_name", ""),
                sort_order=(
                    int(blob_input["sort_order"])
                    if blob_input.get("sort_order") is not None
                    else index
                ),
            )
            asset_action = "reused" if asset.get("reused") else "created"
            counts_reused["assets"] += int(asset_action == "reused")
            counts_created["assets"] += int(asset_action == "created")
            _record_import_item(
                connection,
                import_batch_id=normalized_batch_id,
                source_item_id=f"{normalized_source_item}:asset:{blob['sha256']}",
                item_kind="asset",
                candidate_id=normalized_candidate_id,
                blob_sha256=str(blob["sha256"]),
                record_id=asset["id"],
                action=asset_action,
                source_hash=str(blob["sha256"]),
                snapshot={key: value for key, value in asset.items() if key != "reused"},
            )

        for index, source_input in enumerate(source_inputs):
            source = _add_source_in_connection(
                connection,
                candidate_id=normalized_candidate_id,
                source_type=source_input.get("source_type", "import"),
                source_ref=source_input.get("source_ref", ""),
                original_name=source_input.get("original_name", ""),
                metadata=(
                    source_input.get("metadata")
                    if isinstance(source_input.get("metadata"), Mapping)
                    else {}
                ),
                import_batch_id=normalized_batch_id,
            )
            action = "reused" if source.get("reused") else "created"
            counts_reused["sources"] += int(action == "reused")
            counts_created["sources"] += int(action == "created")
            _record_import_item(
                connection,
                import_batch_id=normalized_batch_id,
                source_item_id=f"{normalized_source_item}:source:{index}",
                item_kind="source",
                candidate_id=normalized_candidate_id,
                record_id=source["id"],
                action=action,
                snapshot={key: value for key, value in source.items() if key != "reused"},
            )

        for index, tag_input in enumerate(tag_inputs):
            source_name = str(tag_input.get("source") or "import").strip().lower()
            if source_name == "manual":
                raise ValueError("导入流程不能创建被标记为人工锁定的标签。")
            tag = _add_tag_in_connection(
                connection,
                candidate_id=normalized_candidate_id,
                tag_type=tag_input.get("tag_type"),
                tag_value=tag_input.get("tag_value"),
                source=source_name,
                confidence=(
                    tag_input.get("confidence")
                    if "confidence" in tag_input
                    else 1.0
                ),
                evidence=tag_input.get("evidence", []),
                decision="accepted",
                created_by_user_id=created_by_user_id,
            )
            action = "reused" if tag.get("reused") else "created"
            counts_reused["tags"] += int(action == "reused")
            counts_created["tags"] += int(action == "created")
            _record_import_item(
                connection,
                import_batch_id=normalized_batch_id,
                source_item_id=f"{normalized_source_item}:tag:{index}",
                item_kind="tag",
                candidate_id=normalized_candidate_id,
                record_id=tag.get("id", ""),
                action=action,
                snapshot={
                    key: value
                    for key, value in tag.items()
                    if key not in {"reused", "protected", "ignored_source", "effective", "evidence"}
                }
                | {"evidence": tag.get("evidence", [])},
            )

        snapshot = _candidate_snapshot(connection, normalized_candidate_id)
        import_item = _record_import_item(
            connection,
            import_batch_id=normalized_batch_id,
            source_item_id=normalized_source_item,
            item_kind="candidate",
            candidate_id=normalized_candidate_id,
            record_id=normalized_candidate_id,
            action="reused" if candidate.get("reused") else "created",
            source_hash=source_digest,
            snapshot=snapshot,
        )
        payload = _candidate_payload_in_connection(connection, normalized_candidate_id) or {}
        payload["reused"] = bool(candidate.get("reused"))
        return {
            "candidate": payload,
            "import_item": import_item,
            "import_item_reused": False,
            "created": counts_created,
            "reused": counts_reused,
        }


def rollback_candidate_import_batch(
    db_path: Path, batch_id: object
) -> dict[str, Any]:
    """Conservatively undo rows that are still byte-for-byte import-owned.

    Changed, manually curated, promoted, linked or shared candidates are left in
    place and make the result ``rollback_partial``.  Blob paths are returned for
    physical cleanup only after their database row has been removed and no
    candidate asset still references the blob.
    """

    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(batch_id)
    with _connect(Path(db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        batch = connection.execute(
            "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
        ).fetchone()
        if batch is None:
            raise CandidateNotFoundError("候选素材导入批次不存在。")
        prior_status = str(batch["status"] or "")
        if prior_status in {"rolled_back", "rollback_partial"}:
            summary = _decode(batch["summary_json"], {})
            rollback_summary = (
                dict(summary.get("rollback") or {}) if isinstance(summary, Mapping) else {}
            )
            return {
                "batch": _import_batch_from_row(batch) or {},
                "status": prior_status,
                "deleted_candidates": int(rollback_summary.get("deleted_candidates") or 0),
                "deleted_blobs": int(rollback_summary.get("deleted_blobs") or 0),
                "cleanup_relpaths": list(rollback_summary.get("cleanup_relpaths") or []),
                "blocked_candidates": list(rollback_summary.get("blocked_candidates") or []),
                "reused": True,
            }
        if prior_status not in {"started", "processing", "completed", "failed"}:
            raise CandidateConflictError("候选素材导入批次当前不能回滚。")

        candidate_items = connection.execute(
            """
            SELECT * FROM candidate_import_items
            WHERE import_batch_id = ? AND item_kind = 'candidate'
            ORDER BY id DESC
            """,
            (normalized_id,),
        ).fetchall()
        deleted_candidates = 0
        blocked_candidates: list[str] = []
        for import_item in candidate_items:
            candidate_id = str(import_item["candidate_id"] or "")
            if not candidate_id:
                continue
            if str(import_item["action"] or "") != "created":
                created_children = connection.execute(
                    """
                    SELECT COUNT(*) FROM candidate_import_items
                    WHERE import_batch_id = ? AND candidate_id = ?
                      AND item_kind != 'candidate' AND action = 'created'
                    """,
                    (normalized_id, candidate_id),
                ).fetchone()[0]
                if int(created_children or 0) > 0:
                    blocked_candidates.append(candidate_id)
                continue
            current = _candidate_snapshot(connection, candidate_id)
            expected = _decode(import_item["target_snapshot_json"], {})
            used_elsewhere = connection.execute(
                """
                SELECT 1
                FROM candidate_import_items ii
                JOIN candidate_import_batches ib ON ib.id = ii.import_batch_id
                WHERE ii.candidate_id = ? AND ii.import_batch_id != ?
                  AND ib.status NOT IN ('rolled_back', 'rollback_partial')
                LIMIT 1
                """,
                (candidate_id, normalized_id),
            ).fetchone()
            if _json(current) != _json(expected) or used_elsewhere is not None:
                blocked_candidates.append(candidate_id)
                continue
            connection.execute(
                "DELETE FROM candidate_search_fts WHERE candidate_id = ?", (candidate_id,)
            )
            connection.execute("DELETE FROM candidate_items WHERE id = ?", (candidate_id,))
            deleted_candidates += 1

        cleanup_relpaths: list[str] = []
        deleted_blobs = 0
        blob_items = connection.execute(
            """
            SELECT * FROM candidate_import_items
            WHERE import_batch_id = ? AND item_kind = 'blob' AND action = 'created'
            ORDER BY id DESC
            """,
            (normalized_id,),
        ).fetchall()
        for import_item in blob_items:
            digest = str(import_item["blob_sha256"] or "")
            if not digest:
                continue
            referenced = connection.execute(
                "SELECT 1 FROM candidate_item_assets WHERE blob_sha256 = ? LIMIT 1", (digest,)
            ).fetchone()
            if referenced is not None:
                continue
            blob = connection.execute(
                "SELECT * FROM candidate_blobs WHERE sha256 = ?", (digest,)
            ).fetchone()
            if blob is None:
                continue
            expected = _decode(import_item["target_snapshot_json"], {})
            if _json(dict(blob)) != _json(expected):
                continue
            connection.execute("DELETE FROM candidate_blobs WHERE sha256 = ?", (digest,))
            cleanup_relpaths.append(str(blob["stored_relpath"]))
            deleted_blobs += 1

        final_status = "rollback_partial" if blocked_candidates else "rolled_back"
        prior_summary = _decode(batch["summary_json"], {})
        summary = dict(prior_summary) if isinstance(prior_summary, Mapping) else {}
        rollback_summary = {
            "deleted_candidates": deleted_candidates,
            "deleted_blobs": deleted_blobs,
            "cleanup_relpaths": cleanup_relpaths,
            "blocked_candidates": sorted(set(blocked_candidates)),
        }
        summary["rollback"] = rollback_summary
        now = time.time()
        connection.execute(
            """
            UPDATE candidate_import_batches
            SET status = ?, summary_json = ?, updated_at = ?, rolled_back_at = ?
            WHERE id = ?
            """,
            (final_status, _json(summary), now, now, normalized_id),
        )
        connection.execute(
            """
            INSERT INTO candidate_import_history (
                import_batch_id, event_type, payload_json, created_at
            ) VALUES (?, ?, ?, ?)
            """,
            (
                normalized_id,
                final_status,
                _json(rollback_summary),
                now,
            ),
        )
        result_batch = _import_batch_from_row(
            connection.execute(
                "SELECT * FROM candidate_import_batches WHERE id = ?", (normalized_id,)
            ).fetchone()
        ) or {}
        connection.commit()
    return {
        "batch": result_batch,
        "status": final_status,
        **rollback_summary,
        "reused": False,
    }


def _candidate_index_state_hash(
    connection: sqlite3.Connection, candidate_id: str
) -> str:
    item = connection.execute(
        """
        SELECT i.id, i.content_hash, i.grouping_kind, i.category_id,
               i.category_source, i.category_confidence,
               i.category_evidence_json, i.status,
               COALESCE(c.name, '') AS active_category_name,
               COALESCE(c.aliases_json, '[]') AS active_category_aliases_json
        FROM candidate_items i
        LEFT JOIN product_categories c
          ON c.id = i.category_id AND c.is_active = 1
        WHERE i.id = ?
        """,
        (candidate_id,),
    ).fetchone()
    if item is None:
        raise CandidateNotFoundError("候选素材不存在。")
    assets = [
        dict(row)
        for row in connection.execute(
            """
            SELECT blob_sha256, asset_role, sort_order
            FROM candidate_item_assets WHERE candidate_id = ?
            ORDER BY sort_order, id
            """,
            (candidate_id,),
        ).fetchall()
    ]
    sources = [
        dict(row)
        for row in connection.execute(
            """
            SELECT source_type, source_ref, original_name, metadata_json
            FROM candidate_sources WHERE candidate_id = ? ORDER BY id
            """,
            (candidate_id,),
        ).fetchall()
    ]
    tags = [
        dict(row)
        for row in connection.execute(
            """
            SELECT tag_type, tag_value, normalized_value, source, confidence,
                   evidence_json, decision, is_locked
            FROM candidate_tags WHERE candidate_id = ?
            ORDER BY tag_type, normalized_value, source, id
            """,
            (candidate_id,),
        ).fetchall()
    ]
    return hashlib.sha256(
        _json(
            {
                "item": dict(item),
                "assets": assets,
                "sources": sources,
                "tags": tags,
            }
        ).encode("utf-8")
    ).hexdigest()


def _search_profile_result(
    row: sqlite3.Row | None, *, stale: bool = False
) -> dict[str, Any]:
    result = dict(row) if row is not None else {}
    result["structured"] = _decode(result.pop("structured_json", "{}"), {})
    result["embedding"] = _decode(result.pop("embedding_json", "[]"), [])
    result["stale"] = stale
    return result


def queue_candidate_reindex(db_path: Path, *, force: bool = False) -> int:
    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        where = "" if force else "WHERE index_status IN ('pending', 'failed')"
        source_reset = ", source_hash = ''" if force else ""
        cursor = connection.execute(
            f"""
            UPDATE candidate_search_profiles
            SET index_status = 'pending', error_message = '', claimed_at = 0,
                claim_token = '', claim_source_hash = ''{source_reset}
            {where}
            """
        )
    return max(int(cursor.rowcount or 0), 0)


def recover_stale_candidate_index_claims(
    db_path: Path, *, older_than: float = 900
) -> int:
    ensure_candidate_store(db_path)
    threshold = time.time() - max(float(older_than), 60.0)
    with _connect(Path(db_path)) as connection:
        cursor = connection.execute(
            """
            UPDATE candidate_search_profiles
            SET index_status = 'pending', claimed_at = 0,
                claim_token = '', claim_source_hash = ''
            WHERE index_status = 'processing' AND claimed_at > 0 AND claimed_at < ?
            """,
            (threshold,),
        )
    return max(int(cursor.rowcount or 0), 0)


def claim_candidate_for_index(db_path: Path) -> dict[str, Any] | None:
    ensure_candidate_store(db_path)
    now = time.time()
    with _connect(Path(db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT p.candidate_id
            FROM candidate_search_profiles p
            JOIN candidate_items i ON i.id = p.candidate_id
            WHERE p.index_status = 'pending' AND i.status = 'active'
            ORDER BY p.updated_at, i.created_at, p.candidate_id
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            connection.commit()
            return None
        candidate_id = str(row["candidate_id"])
        claim_token = str(uuid.uuid4())
        claim_source_hash = _candidate_index_state_hash(connection, candidate_id)
        cursor = connection.execute(
            """
            UPDATE candidate_search_profiles
            SET index_status = 'processing', claimed_at = ?, attempts = attempts + 1,
                error_message = '', claim_token = ?, claim_source_hash = ?
            WHERE candidate_id = ? AND index_status = 'pending'
            """,
            (now, claim_token, claim_source_hash, candidate_id),
        )
        if int(cursor.rowcount or 0) != 1:
            connection.commit()
            return None
        payload = _candidate_payload_in_connection(connection, candidate_id)
        connection.commit()
    if payload is None:
        return None
    payload["assets"] = list(payload.get("assets") or [])[:4]
    payload["primary_asset"] = payload["assets"][0] if payload["assets"] else None
    payload["claim_token"] = claim_token
    payload["claim_source_hash"] = claim_source_hash
    return payload


def save_candidate_profile(
    db_path: Path,
    *,
    candidate_id: object,
    source_hash: object,
    structured: Mapping[str, object],
    search_text: object,
    embedding: Iterable[float],
    image_count: int,
    model_version: object,
    prompt_version: object,
    claim_token: object,
    claim_source_hash: object,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    digest = _sha256(source_hash, label="候选索引来源哈希")
    vector = [float(value) for value in embedding]
    if any(not math.isfinite(value) for value in vector):
        raise ValueError("候选素材向量包含无效数值。")
    normalized_search = str(search_text or "")[:500000]
    expected_claim_token = str(claim_token or "").strip()
    expected_claim_source_hash = (
        _sha256(claim_source_hash, label="候选索引 claim 来源哈希")
        if str(claim_source_hash or "").strip()
        else ""
    )
    now = time.time()
    with _connect(Path(db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        _require_candidate(connection, normalized_id)
        profile = connection.execute(
            "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?",
            (normalized_id,),
        ).fetchone()
        if profile is None:
            raise CandidateNotFoundError("候选素材索引资料不存在。")
        current_state_hash = _candidate_index_state_hash(connection, normalized_id)
        stored_claim_token = str(profile["claim_token"] or "")
        stored_claim_source_hash = str(profile["claim_source_hash"] or "")
        state_is_current = (
            str(profile["index_status"] or "") == "processing"
            and bool(stored_claim_token)
            and stored_claim_source_hash == current_state_hash
        )
        claim_is_current = (
            state_is_current
            and bool(expected_claim_token)
            and bool(expected_claim_source_hash)
            and expected_claim_token == stored_claim_token
            and expected_claim_source_hash == stored_claim_source_hash
        )
        if not claim_is_current:
            if (
                str(profile["index_status"] or "") == "processing"
                and not state_is_current
            ):
                connection.execute(
                    """
                    UPDATE candidate_search_profiles
                    SET index_status = 'pending', error_message = '', claimed_at = 0,
                        claim_token = '', claim_source_hash = '', updated_at = ?
                    WHERE candidate_id = ? AND index_status = 'processing'
                    """,
                    (now, normalized_id),
                )
            stale_row = connection.execute(
                "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?",
                (normalized_id,),
            ).fetchone()
            connection.commit()
            return _search_profile_result(stale_row, stale=True)
        cursor = connection.execute(
            """
            UPDATE candidate_search_profiles
            SET source_hash = ?, structured_json = ?, search_text = ?,
                embedding_json = ?, indexed_image_count = ?, model_version = ?,
                prompt_version = ?, schema_version = 1, index_status = 'ready',
                error_message = '', claimed_at = 0, claim_token = '',
                claim_source_hash = '', updated_at = ?
            WHERE candidate_id = ? AND index_status = 'processing'
              AND claim_token = ? AND claim_source_hash = ?
            """,
            (
                digest,
                _json(dict(structured)),
                normalized_search,
                _json(vector),
                max(int(image_count), 0),
                _text(model_version, label="模型版本", limit=160),
                _text(prompt_version, label="提示词版本", limit=160),
                now,
                normalized_id,
                stored_claim_token,
                stored_claim_source_hash,
            ),
        )
        if int(cursor.rowcount or 0) != 1:
            raise CandidateNotFoundError("候选素材索引资料不存在。")
        connection.execute(
            "DELETE FROM candidate_search_fts WHERE candidate_id = ?", (normalized_id,)
        )
        connection.execute(
            "INSERT INTO candidate_search_fts (candidate_id, search_text) VALUES (?, ?)",
            (normalized_id, normalized_search),
        )
        row = connection.execute(
            "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?", (normalized_id,)
        ).fetchone()
        connection.commit()
    return _search_profile_result(row, stale=False)


save_candidate_search_profile = save_candidate_profile


def mark_candidate_index_failed(
    db_path: Path,
    candidate_id: object,
    message: object,
    *,
    claim_token: object,
    claim_source_hash: object,
) -> dict[str, Any]:
    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    expected_claim_token = str(claim_token or "").strip()
    expected_claim_source_hash = (
        _sha256(claim_source_hash, label="候选索引 claim 来源哈希")
        if str(claim_source_hash or "").strip()
        else ""
    )
    now = time.time()
    with _connect(Path(db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        _require_candidate(connection, normalized_id)
        profile = connection.execute(
            "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?",
            (normalized_id,),
        ).fetchone()
        if profile is None:
            raise CandidateNotFoundError("候选素材索引资料不存在。")
        current_state_hash = _candidate_index_state_hash(connection, normalized_id)
        stored_claim_token = str(profile["claim_token"] or "")
        stored_claim_source_hash = str(profile["claim_source_hash"] or "")
        state_is_current = (
            str(profile["index_status"] or "") == "processing"
            and bool(stored_claim_token)
            and stored_claim_source_hash == current_state_hash
        )
        claim_is_current = (
            state_is_current
            and bool(expected_claim_token)
            and bool(expected_claim_source_hash)
            and expected_claim_token == stored_claim_token
            and expected_claim_source_hash == stored_claim_source_hash
        )
        if not claim_is_current:
            if str(profile["index_status"] or "") == "processing" and not state_is_current:
                connection.execute(
                    """
                    UPDATE candidate_search_profiles
                    SET index_status = 'pending', error_message = '', claimed_at = 0,
                        claim_token = '', claim_source_hash = '', updated_at = ?
                    WHERE candidate_id = ? AND index_status = 'processing'
                    """,
                    (now, normalized_id),
                )
            row = connection.execute(
                "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?",
                (normalized_id,),
            ).fetchone()
            connection.commit()
            return _search_profile_result(row, stale=True)
        cursor = connection.execute(
            """
            UPDATE candidate_search_profiles
            SET index_status = 'failed', error_message = ?, claimed_at = 0,
                claim_token = '', claim_source_hash = '', updated_at = ?
            WHERE candidate_id = ? AND index_status = 'processing'
              AND claim_token = ? AND claim_source_hash = ?
            """,
            (
                str(message or "索引失败。")[:2000],
                now,
                normalized_id,
                stored_claim_token,
                stored_claim_source_hash,
            ),
        )
        if int(cursor.rowcount or 0) != 1:
            connection.rollback()
            raise CandidateConflictError("候选素材索引认领已变化。")
        row = connection.execute(
            "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?", (normalized_id,)
        ).fetchone()
        connection.commit()
    return _search_profile_result(row, stale=False)


fail_candidate_index = mark_candidate_index_failed


def list_ready_candidates(db_path: Path) -> list[dict[str, Any]]:
    ensure_candidate_store(db_path)
    with _connect(Path(db_path)) as connection:
        ids = [
            str(row["id"])
            for row in connection.execute(
                """
                SELECT i.id FROM candidate_items i
                JOIN candidate_search_profiles p ON p.candidate_id = i.id
                WHERE i.status = 'active' AND p.index_status = 'ready'
                ORDER BY i.id
                """
            ).fetchall()
        ]
        return [
            payload
            for candidate_id in ids
            if (payload := _candidate_payload_in_connection(connection, candidate_id)) is not None
        ]


def candidate_index_version(db_path: Path) -> str:
    ensure_candidate_store(db_path)
    digest = hashlib.sha256()
    count = 0
    with _connect(Path(db_path)) as connection:
        rows = connection.execute(
            """
            SELECT p.candidate_id, p.source_hash, p.model_version,
                   p.prompt_version, p.schema_version, p.updated_at
            FROM candidate_search_profiles p
            JOIN candidate_items i ON i.id = p.candidate_id
            WHERE i.status = 'active' AND p.index_status = 'ready'
            ORDER BY p.candidate_id
            """
        )
        for row in rows:
            count += 1
            digest.update(
                _json(
                    [
                        str(row["candidate_id"]),
                        str(row["source_hash"] or ""),
                        str(row["model_version"] or ""),
                        str(row["prompt_version"] or ""),
                        int(row["schema_version"] or 0),
                        float(row["updated_at"] or 0),
                    ]
                ).encode("utf-8")
            )
    return f"candidate-v1:{count}:{digest.hexdigest()}"


def search_candidate_fts(
    db_path: Path, terms: Iterable[object], *, limit: int = 200
) -> dict[str, float]:
    ensure_candidate_store(db_path)
    normalized: list[str] = []
    seen: set[str] = set()
    for value in terms:
        term = " ".join(str(value or "").strip().split())[:240]
        marker = term.casefold()
        if term and marker not in seen:
            normalized.append(term)
            seen.add(marker)
        if len(normalized) >= 40:
            break
    if not normalized:
        return {}
    query = " OR ".join(
        f'"{term.replace(chr(34), chr(34) * 2)}"' for term in normalized
    )
    with _connect(Path(db_path)) as connection:
        rows = connection.execute(
            """
            SELECT candidate_search_fts.candidate_id AS candidate_id,
                   bm25(candidate_search_fts) AS fts_rank
            FROM candidate_search_fts
            JOIN candidate_items i ON i.id = candidate_search_fts.candidate_id
            JOIN candidate_search_profiles p ON p.candidate_id = i.id
            WHERE candidate_search_fts MATCH ?
              AND i.status = 'active' AND p.index_status = 'ready'
            ORDER BY fts_rank, candidate_id LIMIT ?
            """,
            (query, min(max(int(limit), 1), 1000)),
        ).fetchall()
    if not rows:
        return {}
    relevance = [max(-float(row["fts_rank"] or 0), 0.0) for row in rows]
    best = max(relevance) if relevance else 0.0
    return {
        str(row["candidate_id"]): min(
            max(relevance[index] / best if best > 0 else 1.0 / (index + 1), 0.0), 1.0
        )
        for index, row in enumerate(rows)
    }


def link_candidate_to_product(
    db_path: Path,
    *,
    candidate_id: object,
    product_id: int,
    link_type: object = "promoted",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    """Link a candidate after the real product has been created; never edit it."""

    ensure_candidate_store(db_path)
    normalized_id = _candidate_uuid(candidate_id)
    normalized_product_id = int(product_id)
    normalized_type = _text(link_type, label="候选产品关联类型", required=True, limit=40)
    if normalized_type != "promoted":
        raise CandidateProtectedError("候选素材只允许建立正式产品晋级关联。")
    with _connect(Path(db_path)) as connection:
        candidate = _require_candidate(connection, normalized_id)
        if not _table_exists(connection, "products") or connection.execute(
            "SELECT 1 FROM products WHERE id = ?", (normalized_product_id,)
        ).fetchone() is None:
            raise CandidateNotFoundError("待关联的正式产品不存在。")
        existing_links = connection.execute(
            """
            SELECT * FROM candidate_product_links
            WHERE candidate_id = ? ORDER BY id
            """,
            (normalized_id,),
        ).fetchall()
        current_status = str(candidate["status"] or "")
        if (
            current_status == "promoted"
            and len(existing_links) == 1
            and int(existing_links[0]["product_id"]) == normalized_product_id
            and str(existing_links[0]["link_type"] or "") == normalized_type
        ):
            result = dict(existing_links[0])
            result["reused"] = True
            return result
        if current_status != "active":
            raise CandidateProtectedError("只有可匹配状态的候选素材可以首次关联正式产品。")
        if existing_links:
            raise CandidateProtectedError("候选素材已经关联正式产品，不能再次关联。")
        now = time.time()
        cursor = connection.execute(
            """
            INSERT INTO candidate_product_links (
                candidate_id, product_id, link_type, created_by_user_id, created_at
            )
            SELECT ?, ?, ?, ?, ?
            WHERE EXISTS (
                SELECT 1 FROM candidate_items
                WHERE id = ? AND status = 'active'
            )
              AND NOT EXISTS (
                SELECT 1 FROM candidate_product_links WHERE candidate_id = ?
            )
            """,
            (
                normalized_id,
                normalized_product_id,
                normalized_type,
                created_by_user_id,
                now,
                normalized_id,
                normalized_id,
            ),
        )
        if int(cursor.rowcount or 0) != 1:
            latest = _require_candidate(connection, normalized_id)
            latest_links = connection.execute(
                "SELECT * FROM candidate_product_links WHERE candidate_id = ? ORDER BY id",
                (normalized_id,),
            ).fetchall()
            if (
                str(latest["status"] or "") == "promoted"
                and len(latest_links) == 1
                and int(latest_links[0]["product_id"]) == normalized_product_id
                and str(latest_links[0]["link_type"] or "") == normalized_type
            ):
                result = dict(latest_links[0])
                result["reused"] = True
                return result
            if latest_links:
                raise CandidateProtectedError("候选素材已经关联正式产品，不能再次关联。")
            raise CandidateConflictError("候选素材状态已变化，请刷新后重试。")
        updated = connection.execute(
            """
            UPDATE candidate_items
            SET status = 'promoted', promoted_at = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ? AND status = 'active'
            """,
            (now, created_by_user_id, now, normalized_id),
        )
        if int(updated.rowcount or 0) != 1:
            raise CandidateConflictError("候选素材状态已变化，请刷新后重试。")
        result = dict(
            connection.execute(
                "SELECT * FROM candidate_product_links WHERE id = ?", (int(cursor.lastrowid),)
            ).fetchone()
        )
        result["reused"] = False
        return result


# Small compatibility surface for callers that use "pool" or "create" wording.
ensure_candidate_pool_store = ensure_candidate_store
create_candidate_asset = add_candidate_asset
create_candidate_source = add_candidate_source
create_candidate_tag = add_candidate_tag
get_candidate_stats = candidate_stats
link_candidate_product = link_candidate_to_product
