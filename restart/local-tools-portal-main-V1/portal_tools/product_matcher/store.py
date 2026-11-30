from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from .ai import has_substantive_trend_signals
from portal_tools.product_library.candidate_store import (
    candidate_index_version as _candidate_index_version,
    candidate_stats,
    claim_candidate_for_index as _claim_candidate_for_index,
    ensure_candidate_store,
    get_candidate_item as _get_candidate_item,
    list_ready_candidates as _list_ready_candidates,
    mark_candidate_index_failed as _mark_candidate_index_failed,
    recover_stale_candidate_index_claims,
    save_candidate_profile as _save_candidate_profile,
    search_candidate_fts as _search_candidate_fts,
)
from product_library_store import ensure_store as ensure_product_library_store


CASE_STATUSES = {
    "queued",
    "analyzing",
    "awaiting_confirmation",
    "queued_matching",
    "matching",
    "ready",
    "failed",
}
INDEX_STATUSES = {"pending", "processing", "ready", "failed"}
ENTITY_KINDS = {"product", "candidate_item"}


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode(value: object, fallback: object) -> object:
    try:
        payload = json.loads(str(value or ""))
    except Exception:
        return fallback
    return payload


def _create_entity_match_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS trend_entity_matches (
            case_id TEXT NOT NULL REFERENCES trend_cases(id) ON DELETE CASCADE,
            entity_kind TEXT NOT NULL CHECK(entity_kind IN ('product', 'candidate_item')),
            entity_id TEXT NOT NULL,
            rank INTEGER NOT NULL CHECK(rank > 0),
            score REAL NOT NULL,
            semantic_score REAL NOT NULL DEFAULT 0,
            attribute_score REAL NOT NULL DEFAULT 0,
            category_score REAL NOT NULL DEFAULT 0,
            lexical_score REAL NOT NULL DEFAULT 0,
            reasons_json TEXT NOT NULL DEFAULT '[]',
            differences_json TEXT NOT NULL DEFAULT '[]',
            entity_snapshot_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            PRIMARY KEY(case_id, entity_kind, entity_id),
            UNIQUE(case_id, rank)
        )
        """
    )


def ensure_matcher_store(product_db_path: Path, matcher_db_path: Path) -> Path:
    ensure_product_library_store(product_db_path)
    ensure_candidate_store(product_db_path)
    with _connect(product_db_path) as connection:
        profile_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(product_search_profiles)").fetchall()
        }
        for name, declaration in {
            "claimed_at": "REAL NOT NULL DEFAULT 0",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "claim_token": "TEXT NOT NULL DEFAULT ''",
            "claim_source_hash": "TEXT NOT NULL DEFAULT ''",
        }.items():
            if name not in profile_columns:
                connection.execute(
                    f"ALTER TABLE product_search_profiles ADD COLUMN {name} {declaration}"
                )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_category_suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                suggested_name TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0,
                evidence_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'pending',
                resolved_category_id INTEGER REFERENCES product_categories(id),
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(product_id, suggested_name)
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_category_suggestions_status ON product_category_suggestions(status, confidence DESC)"
        )

    matcher_db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(matcher_db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS trend_cases (
                id TEXT PRIMARY KEY,
                original_name TEXT NOT NULL,
                stored_relpath TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                mimetype TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                page_count INTEGER NOT NULL DEFAULT 0,
                extracted_text TEXT NOT NULL DEFAULT '',
                signals_json TEXT NOT NULL DEFAULT '{}',
                confirmed_signals_json TEXT NOT NULL DEFAULT '{}',
                warnings_json TEXT NOT NULL DEFAULT '[]',
                error_message TEXT NOT NULL DEFAULT '',
                vision_model TEXT NOT NULL DEFAULT '',
                embedding_model TEXT NOT NULL DEFAULT '',
                index_version TEXT NOT NULL DEFAULT '',
                claimed_at REAL NOT NULL DEFAULT 0,
                claim_token TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        case_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(trend_cases)").fetchall()
        }
        if "index_version" not in case_columns:
            connection.execute(
                "ALTER TABLE trend_cases ADD COLUMN index_version TEXT NOT NULL DEFAULT ''"
            )
        if "claim_token" not in case_columns:
            connection.execute(
                "ALTER TABLE trend_cases ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS trend_matches (
                case_id TEXT NOT NULL REFERENCES trend_cases(id) ON DELETE CASCADE,
                product_id INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                score REAL NOT NULL,
                semantic_score REAL NOT NULL DEFAULT 0,
                attribute_score REAL NOT NULL DEFAULT 0,
                category_score REAL NOT NULL DEFAULT 0,
                lexical_score REAL NOT NULL DEFAULT 0,
                reasons_json TEXT NOT NULL DEFAULT '[]',
                differences_json TEXT NOT NULL DEFAULT '[]',
                product_snapshot_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                PRIMARY KEY(case_id, product_id)
            )
            """
        )
        _create_entity_match_table(connection)
        entity_schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'trend_entity_matches'"
        ).fetchone()
        if entity_schema is not None and "'candidate_item'" not in str(entity_schema["sql"] or ""):
            connection.execute("DROP INDEX IF EXISTS idx_trend_entity_matches_rank")
            connection.execute(
                "ALTER TABLE trend_entity_matches RENAME TO trend_entity_matches_legacy_candidate"
            )
            _create_entity_match_table(connection)
            connection.execute(
                """
                INSERT INTO trend_entity_matches (
                    case_id, entity_kind, entity_id, rank, score, semantic_score,
                    attribute_score, category_score, lexical_score, reasons_json,
                    differences_json, entity_snapshot_json, created_at
                )
                SELECT case_id,
                       CASE WHEN entity_kind = 'candidate' THEN 'candidate_item' ELSE entity_kind END,
                       entity_id, rank, score, semantic_score, attribute_score,
                       category_score, lexical_score, reasons_json, differences_json,
                       entity_snapshot_json, created_at
                FROM trend_entity_matches_legacy_candidate
                """
            )
            connection.execute("DROP TABLE trend_entity_matches_legacy_candidate")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_trend_cases_status ON trend_cases(status, updated_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_trend_matches_rank ON trend_matches(case_id, rank)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_trend_entity_matches_rank ON trend_entity_matches(case_id, rank)"
        )
    return matcher_db_path


def queue_product_reindex(product_db_path: Path, *, force: bool = False) -> int:
    ensure_product_library_store(product_db_path)
    with _connect(product_db_path) as connection:
        status_filter = "" if force else "AND index_status IN ('failed', 'pending')"
        source_reset = ", source_hash = ''" if force else ""
        cursor = connection.execute(
            f"""
            UPDATE product_search_profiles
            SET index_status = 'pending', error_message = '', claimed_at = 0,
                claim_token = '', claim_source_hash = ''{source_reset}
            WHERE EXISTS (
                SELECT 1 FROM products p
                WHERE p.id = product_search_profiles.product_id
                  AND p.is_active = 1
                  AND p.lifecycle_status IN ('sampling', 'shipped')
            )
            {status_filter}
            """
        )
    return max(int(cursor.rowcount or 0), 0)


def queue_outdated_entity_profiles(
    product_db_path: Path,
    *,
    model_version: str,
    product_prompt_version: str,
    candidate_prompt_version: str,
) -> dict[str, int]:
    """Queue ready/processing profiles built with a different AI contract."""

    normalized_model = str(model_version or "").strip()
    normalized_product_prompt = str(product_prompt_version or "").strip()
    normalized_candidate_prompt = str(candidate_prompt_version or "").strip()
    if not normalized_model or not normalized_product_prompt or not normalized_candidate_prompt:
        raise ValueError("当前索引模型或提示词版本不能为空。")
    now = time.time()
    with _connect(product_db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        product_cursor = connection.execute(
            """
            UPDATE product_search_profiles
            SET index_status = 'pending', error_message = '', claimed_at = 0,
                claim_token = '', claim_source_hash = '', updated_at = ?
            WHERE index_status IN ('ready', 'processing')
              AND (model_version != ? OR prompt_version != ?)
              AND EXISTS (
                  SELECT 1 FROM products p
                  WHERE p.id = product_search_profiles.product_id
                    AND p.is_active = 1
                    AND p.lifecycle_status IN ('sampling', 'shipped')
              )
            """,
            (now, normalized_model, normalized_product_prompt),
        )
        candidate_cursor = connection.execute(
            """
            UPDATE candidate_search_profiles
            SET index_status = 'pending', error_message = '', claimed_at = 0,
                claim_token = '', claim_source_hash = '', updated_at = ?
            WHERE index_status IN ('ready', 'processing')
              AND (model_version != ? OR prompt_version != ?)
              AND EXISTS (
                  SELECT 1 FROM candidate_items i
                  WHERE i.id = candidate_search_profiles.candidate_id
                    AND i.status = 'active'
              )
            """,
            (now, normalized_model, normalized_candidate_prompt),
        )
        product_backlog = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM product_search_profiles sp
                JOIN products p ON p.id = sp.product_id
                  AND p.is_active = 1
                  AND p.lifecycle_status IN ('sampling', 'shipped')
                WHERE sp.index_status IN ('pending', 'processing')
                """
            ).fetchone()[0]
        )
        candidate_backlog = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM candidate_search_profiles sp
                JOIN candidate_items i ON i.id = sp.candidate_id AND i.status = 'active'
                WHERE sp.index_status IN ('pending', 'processing')
                """
            ).fetchone()[0]
        )
        connection.commit()
    return {
        "product_queued": max(int(product_cursor.rowcount or 0), 0),
        "candidate_queued": max(int(candidate_cursor.rowcount or 0), 0),
        "product_backlog": product_backlog,
        "candidate_backlog": candidate_backlog,
    }


def recover_stale_claims(product_db_path: Path, matcher_db_path: Path, *, older_than: float) -> None:
    now = time.time()
    with _connect(product_db_path) as connection:
        connection.execute(
            """
            UPDATE product_search_profiles
            SET index_status = 'pending', claimed_at = 0,
                claim_token = '', claim_source_hash = ''
            WHERE index_status = 'processing' AND claimed_at > 0 AND claimed_at < ?
            """,
            (now - max(float(older_than), 60),),
        )
    with _connect(matcher_db_path) as connection:
        connection.execute(
            """
            UPDATE trend_cases
            SET status = CASE WHEN status = 'matching' THEN 'queued_matching' ELSE 'queued' END,
                claimed_at = 0, claim_token = '', updated_at = ?
            WHERE status IN ('analyzing', 'matching') AND claimed_at > 0 AND claimed_at < ?
            """,
            (now, now - max(float(older_than), 60)),
        )
    recover_stale_candidate_index_claims(
        product_db_path,
        older_than=max(float(older_than), 60),
    )


def claim_candidate_for_index(product_db_path: Path) -> dict[str, Any] | None:
    return _claim_candidate_for_index(product_db_path)


def save_candidate_profile(
    product_db_path: Path,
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
    return _save_candidate_profile(
        product_db_path,
        candidate_id=candidate_id,
        source_hash=source_hash,
        structured=structured,
        search_text=search_text,
        embedding=embedding,
        image_count=image_count,
        model_version=model_version,
        prompt_version=prompt_version,
        claim_token=claim_token,
        claim_source_hash=claim_source_hash,
    )


def mark_candidate_index_failed(
    product_db_path: Path,
    candidate_id: object,
    message: object,
    *,
    claim_token: object,
    claim_source_hash: object,
) -> dict[str, Any]:
    """Fail only the exact candidate-index claim owned by this worker."""

    return _mark_candidate_index_failed(
        product_db_path,
        candidate_id,
        message,
        claim_token=claim_token,
        claim_source_hash=claim_source_hash,
    )


def _product_index_state_hash(
    connection: sqlite3.Connection,
    product_id: int,
) -> str:
    product = connection.execute(
        """
        SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material,
               p.price, p.lifecycle_status, p.category_id, p.category_source,
               p.is_active, p.updated_at,
               COALESCE(c.name, '') AS active_category_name,
               COALESCE(c.aliases_json, '[]') AS active_category_aliases_json
        FROM products p
        LEFT JOIN product_categories c
          ON c.id = p.category_id AND c.is_active = 1
        WHERE p.id = ?
        """,
        (int(product_id),),
    ).fetchone()
    if product is None:
        return hashlib.sha256(f"missing:{int(product_id)}".encode("ascii")).hexdigest()
    assets = [
        dict(row)
        for row in connection.execute(
            """
            SELECT id, asset_type, stored_relpath, mimetype, size_bytes,
                   sha256, sort_order, created_at
            FROM product_assets WHERE product_id = ?
            ORDER BY asset_type, sort_order, id
            """,
            (int(product_id),),
        ).fetchall()
    ]
    return hashlib.sha256(
        _json({"product": dict(product), "assets": assets}).encode("utf-8")
    ).hexdigest()


def claim_product_for_index(product_db_path: Path) -> dict[str, Any] | None:
    ensure_product_library_store(product_db_path)
    now = time.time()
    with _connect(product_db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT sp.product_id
            FROM product_search_profiles sp
            JOIN products p ON p.id = sp.product_id
              AND p.is_active = 1
              AND p.lifecycle_status IN ('sampling', 'shipped')
            WHERE sp.index_status = 'pending'
            ORDER BY sp.updated_at, sp.product_id
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            connection.commit()
            return None
        product_id = int(row["product_id"])
        claim_token = str(uuid.uuid4())
        claim_source_hash = _product_index_state_hash(connection, product_id)
        cursor = connection.execute(
            """
            UPDATE product_search_profiles
            SET index_status = 'processing', claimed_at = ?, attempts = attempts + 1,
                error_message = '', claim_token = ?, claim_source_hash = ?
            WHERE product_id = ? AND index_status = 'pending'
            """,
            (now, claim_token, claim_source_hash, product_id),
        )
        if int(cursor.rowcount or 0) != 1:
            connection.commit()
            return None
        product = connection.execute(
            """
            SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material,
                   p.price, p.lifecycle_status, p.category_id, p.category_source,
                   c.name AS category_name, c.aliases_json AS category_aliases_json,
                   p.updated_at,
                   sp.source_hash AS existing_source_hash,
                   sp.structured_json AS existing_structured_json,
                   sp.search_text AS existing_search_text,
                   sp.embedding_json AS existing_embedding_json,
                   sp.indexed_image_count AS existing_image_count,
                   sp.model_version AS existing_model_version,
                   sp.prompt_version AS existing_prompt_version
            FROM products p
            JOIN product_search_profiles sp ON sp.product_id = p.id
            LEFT JOIN product_categories c ON c.id = p.category_id AND c.is_active = 1
            WHERE p.id = ? AND p.is_active = 1
              AND p.lifecycle_status IN ('sampling', 'shipped')
            """,
            (product_id,),
        ).fetchone()
        assets = connection.execute(
            """
            SELECT id, asset_type, original_name, stored_relpath, mimetype,
                   size_bytes, sort_order, created_at
            FROM product_assets
            WHERE product_id = ? AND asset_type = 'image'
            ORDER BY sort_order, id
            LIMIT 4
            """,
            (product_id,),
        ).fetchall()
        connection.commit()
    if product is None:
        mark_product_index_failed(
            product_db_path,
            product_id,
            "产品不存在或已停用。",
            claim_token=claim_token,
            claim_source_hash=claim_source_hash,
        )
        return None
    result = dict(product)
    result["category_aliases"] = _decode(
        result.pop("category_aliases_json", "[]"),
        [],
    )
    result["existing_structured"] = _decode(result.pop("existing_structured_json", "{}"), {})
    result["existing_embedding"] = _decode(result.pop("existing_embedding_json", "[]"), [])
    result["assets"] = [dict(asset) for asset in assets]
    result["claim_token"] = claim_token
    result["claim_source_hash"] = claim_source_hash
    return result


def save_product_profile(
    product_db_path: Path,
    *,
    product_id: int,
    source_hash: str,
    structured: Mapping[str, object],
    search_text: str,
    embedding: Iterable[float],
    image_count: int,
    model_version: str,
    prompt_version: str,
    claim_token: object,
    claim_source_hash: object,
) -> dict[str, Any]:
    now = time.time()
    expected_token = str(claim_token or "").strip()
    expected_claim_source_hash = str(claim_source_hash or "").strip().lower()
    with _connect(product_db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        profile = connection.execute(
            "SELECT * FROM product_search_profiles WHERE product_id = ?",
            (int(product_id),),
        ).fetchone()
        if profile is None:
            raise ValueError("产品索引资料不存在。")
        current_state_hash = _product_index_state_hash(connection, int(product_id))
        claim_is_current = (
            str(profile["index_status"] or "") == "processing"
            and bool(expected_token)
            and bool(expected_claim_source_hash)
            and expected_token == str(profile["claim_token"] or "")
            and expected_claim_source_hash == str(profile["claim_source_hash"] or "")
            and expected_claim_source_hash == current_state_hash
        )
        if not claim_is_current:
            if (
                str(profile["index_status"] or "") == "processing"
                and expected_token == str(profile["claim_token"] or "")
                and expected_claim_source_hash == str(profile["claim_source_hash"] or "")
            ):
                connection.execute(
                    """
                    UPDATE product_search_profiles
                    SET index_status = 'pending', error_message = '', claimed_at = 0,
                        claim_token = '', claim_source_hash = '', updated_at = ?
                    WHERE product_id = ? AND index_status = 'processing'
                      AND claim_token = ? AND claim_source_hash = ?
                    """,
                    (
                        now,
                        int(product_id),
                        expected_token,
                        expected_claim_source_hash,
                    ),
                )
            row = connection.execute(
                "SELECT * FROM product_search_profiles WHERE product_id = ?",
                (int(product_id),),
            ).fetchone()
            connection.commit()
            result = dict(row) if row is not None else {"product_id": int(product_id)}
            result["stale"] = True
            return result
        cursor = connection.execute(
            """
            UPDATE product_search_profiles
            SET source_hash = ?, structured_json = ?, search_text = ?,
                embedding_json = ?, indexed_image_count = ?, model_version = ?,
                prompt_version = ?, schema_version = 1, index_status = 'ready',
                error_message = '', claimed_at = 0, claim_token = '',
                claim_source_hash = '', updated_at = ?
            WHERE product_id = ? AND index_status = 'processing'
              AND claim_token = ? AND claim_source_hash = ?
            """,
            (
                source_hash,
                _json(dict(structured)),
                str(search_text or ""),
                _json([float(value) for value in embedding]),
                max(int(image_count), 0),
                str(model_version or ""),
                str(prompt_version or ""),
                now,
                int(product_id),
                expected_token,
                expected_claim_source_hash,
            ),
        )
        if int(cursor.rowcount or 0) != 1:
            connection.commit()
            return {"product_id": int(product_id), "stale": True}
        connection.execute("DELETE FROM product_search_fts WHERE product_id = ?", (int(product_id),))
        connection.execute(
            "INSERT INTO product_search_fts (product_id, search_text) VALUES (?, ?)",
            (int(product_id), str(search_text or "")),
        )
        row = connection.execute(
            "SELECT * FROM product_search_profiles WHERE product_id = ?",
            (int(product_id),),
        ).fetchone()
        connection.commit()
    result = dict(row) if row is not None else {"product_id": int(product_id)}
    result["stale"] = False
    return result


def mark_product_index_failed(
    product_db_path: Path,
    product_id: int,
    message: object,
    *,
    claim_token: object,
    claim_source_hash: object,
) -> dict[str, Any]:
    expected_token = str(claim_token or "").strip()
    expected_source_hash = str(claim_source_hash or "").strip().lower()
    with _connect(product_db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        profile = connection.execute(
            "SELECT * FROM product_search_profiles WHERE product_id = ?",
            (int(product_id),),
        ).fetchone()
        if profile is None:
            return {"product_id": int(product_id), "stale": True}
        current_source_hash = _product_index_state_hash(connection, int(product_id))
        stored_token = str(profile["claim_token"] or "")
        stored_source_hash = str(profile["claim_source_hash"] or "")
        claim_is_current = (
            str(profile["index_status"] or "") == "processing"
            and bool(expected_token)
            and bool(expected_source_hash)
            and expected_token == stored_token
            and expected_source_hash == stored_source_hash
            and expected_source_hash == current_source_hash
        )
        if not claim_is_current:
            if (
                str(profile["index_status"] or "") == "processing"
                and expected_token == stored_token
                and expected_source_hash == stored_source_hash
                and current_source_hash != stored_source_hash
            ):
                connection.execute(
                    """
                    UPDATE product_search_profiles
                    SET index_status = 'pending', error_message = '', claimed_at = 0,
                        claim_token = '', claim_source_hash = '', updated_at = ?
                    WHERE product_id = ? AND index_status = 'processing'
                      AND claim_token = ? AND claim_source_hash = ?
                    """,
                    (
                        time.time(),
                        int(product_id),
                        stored_token,
                        stored_source_hash,
                    ),
                )
            row = connection.execute(
                "SELECT * FROM product_search_profiles WHERE product_id = ?",
                (int(product_id),),
            ).fetchone()
            connection.commit()
            result = dict(row) if row is not None else {"product_id": int(product_id)}
            result["stale"] = True
            return result
        cursor = connection.execute(
            """
            UPDATE product_search_profiles SET index_status = 'failed',
                error_message = ?, claimed_at = 0, claim_token = '',
                claim_source_hash = '', updated_at = ?
            WHERE product_id = ? AND index_status = 'processing'
              AND claim_token = ? AND claim_source_hash = ?
            """,
            (
                str(message or "索引失败。")[:1000],
                time.time(),
                int(product_id),
                expected_token,
                expected_source_hash,
            ),
        )
        row = connection.execute(
            "SELECT * FROM product_search_profiles WHERE product_id = ?",
            (int(product_id),),
        ).fetchone()
        connection.commit()
    result = dict(row) if row is not None else {"product_id": int(product_id)}
    result["stale"] = int(cursor.rowcount or 0) != 1
    return result


def upsert_category_suggestion(
    product_db_path: Path,
    *,
    product_id: int,
    name: str,
    confidence: float,
    evidence: object,
) -> None:
    normalized = str(name or "").strip()
    if not normalized:
        return
    now = time.time()
    with _connect(product_db_path) as connection:
        connection.execute(
            """
            INSERT INTO product_category_suggestions (
                product_id, suggested_name, confidence, evidence_json,
                status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 'pending', ?, ?)
            ON CONFLICT(product_id, suggested_name) DO UPDATE SET
                confidence = excluded.confidence,
                evidence_json = excluded.evidence_json,
                updated_at = excluded.updated_at
            """,
            (
                int(product_id),
                normalized[:120],
                min(max(float(confidence), 0.0), 1.0),
                _json(evidence if isinstance(evidence, list) else []),
                now,
                now,
            ),
        )


def list_category_suggestions(
    product_db_path: Path,
    *,
    status: str = "pending",
    limit: int = 100,
) -> list[dict[str, Any]]:
    ensure_product_library_store(product_db_path)
    with _connect(product_db_path) as connection:
        suggestion_table = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = 'product_category_suggestions'
            """
        ).fetchone()
        if suggestion_table is None:
            return []
        rows = connection.execute(
            """
            SELECT s.id, s.product_id, s.suggested_name, s.confidence,
                   s.evidence_json, s.status, s.resolved_category_id,
                   s.created_at, s.updated_at, p.keycode, p.name_zh,
                   p.name_en, p.category_id, p.category_source,
                   c.name AS category_name
            FROM product_category_suggestions s
            JOIN products p ON p.id = s.product_id AND p.is_active = 1
            LEFT JOIN product_categories c ON c.id = p.category_id
            WHERE s.status = ?
            ORDER BY s.confidence DESC, s.updated_at DESC
            LIMIT ?
            """,
            (str(status), min(max(int(limit), 1), 500)),
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["evidence"] = _decode(item.pop("evidence_json", "[]"), [])
        result.append(item)
    return result


def resolve_category_suggestion(
    product_db_path: Path,
    suggestion_id: int,
    *,
    status: str,
    resolved_category_id: int | None = None,
) -> dict[str, Any]:
    if status not in {"accepted", "rejected", "blocked_manual"}:
        raise ValueError("品类建议处理状态无效。")
    now = time.time()
    with _connect(product_db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE product_category_suggestions
            SET status = ?, resolved_category_id = ?, updated_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (status, resolved_category_id, now, int(suggestion_id)),
        )
        row = connection.execute(
            """
            SELECT id, product_id, suggested_name, confidence, evidence_json,
                   status, resolved_category_id, created_at, updated_at
            FROM product_category_suggestions WHERE id = ?
            """,
            (int(suggestion_id),),
        ).fetchone()
    if row is None:
        raise ValueError("品类建议不存在。")
    if int(cursor.rowcount or 0) != 1:
        raise ValueError("品类建议已经处理。")
    item = dict(row)
    item["evidence"] = _decode(item.pop("evidence_json", "[]"), [])
    return item


def list_ready_products(
    product_db_path: Path,
    *,
    model_version: str = "",
    prompt_version: str = "",
) -> list[dict[str, Any]]:
    ensure_product_library_store(product_db_path)
    with _connect(product_db_path) as connection:
        rows = connection.execute(
            """
            SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material,
                   p.price, p.lifecycle_status, p.category_id, c.name AS category_name,
                   c.aliases_json AS category_aliases_json,
                   sp.structured_json, sp.search_text, sp.embedding_json,
                   sp.model_version, sp.prompt_version,
                   (SELECT id FROM product_assets a WHERE a.product_id = p.id
                    AND a.asset_type = 'image' ORDER BY a.sort_order, a.id LIMIT 1) AS image_asset_id
            FROM products p
            JOIN product_search_profiles sp ON sp.product_id = p.id AND sp.index_status = 'ready'
            LEFT JOIN product_categories c ON c.id = p.category_id AND c.is_active = 1
            WHERE p.is_active = 1
              AND p.lifecycle_status IN ('sampling', 'shipped')
            ORDER BY p.id
            """
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if model_version and str(item.get("model_version") or "") != str(model_version):
            continue
        if prompt_version and str(item.get("prompt_version") or "") != str(prompt_version):
            continue
        item["category_aliases"] = _decode(
            item.pop("category_aliases_json", "[]"),
            [],
        )
        item["structured"] = _decode(item.pop("structured_json", "{}"), {})
        item["embedding"] = _decode(item.pop("embedding_json", "[]"), [])
        result.append(item)
    return result


def list_ready_candidates(
    product_db_path: Path,
    *,
    model_version: str = "",
    prompt_version: str = "",
) -> list[dict[str, Any]]:
    """Return active candidate entities with their ready visual-search profiles."""

    result: list[dict[str, Any]] = []
    for payload in _list_ready_candidates(product_db_path):
        item = dict(payload)
        profile = item.get("search_profile")
        if not isinstance(profile, Mapping) or profile.get("index_status") != "ready":
            continue
        if model_version and str(profile.get("model_version") or "") != str(model_version):
            continue
        if prompt_version and str(profile.get("prompt_version") or "") != str(prompt_version):
            continue
        item["structured"] = (
            dict(profile.get("structured"))
            if isinstance(profile.get("structured"), Mapping)
            else {}
        )
        item["embedding"] = (
            list(profile.get("embedding"))
            if isinstance(profile.get("embedding"), list)
            else []
        )
        item["search_text"] = str(profile.get("search_text") or "")
        result.append(item)
    return result


def get_candidate_item(
    product_db_path: Path,
    candidate_id: object,
) -> dict[str, Any] | None:
    return _get_candidate_item(product_db_path, candidate_id)


def product_index_version(product_db_path: Path) -> str:
    """Build a stable fingerprint of the searchable product snapshot."""
    ensure_product_library_store(product_db_path)
    digest = hashlib.sha256()
    count = 0
    with _connect(product_db_path) as connection:
        rows = connection.execute(
            """
            SELECT sp.product_id, sp.source_hash, sp.model_version,
                   sp.prompt_version, sp.schema_version, sp.updated_at
            FROM product_search_profiles sp
            JOIN products p ON p.id = sp.product_id
              AND p.is_active = 1
              AND p.lifecycle_status IN ('sampling', 'shipped')
            WHERE sp.index_status = 'ready'
            ORDER BY sp.product_id
            """
        )
        for row in rows:
            count += 1
            digest.update(
                _json(
                    [
                        int(row["product_id"]),
                        str(row["source_hash"] or ""),
                        str(row["model_version"] or ""),
                        str(row["prompt_version"] or ""),
                        int(row["schema_version"] or 0),
                        float(row["updated_at"] or 0),
                    ]
                ).encode("utf-8")
            )
    return f"v1:{count}:{digest.hexdigest()}"


def candidate_index_version(product_db_path: Path) -> str:
    return _candidate_index_version(product_db_path)


def entity_index_version(product_db_path: Path) -> str:
    """Fingerprint the exact product + candidate snapshot used for matching."""

    product_version = product_index_version(product_db_path)
    candidate_version = candidate_index_version(product_db_path)
    digest = hashlib.sha256(
        _json([product_version, candidate_version]).encode("utf-8")
    ).hexdigest()
    product_count = product_version.split(":", 2)[1]
    candidate_count = candidate_version.split(":", 2)[1]
    return f"entity-v2:p{product_count}:c{candidate_count}:{digest}"


def search_product_fts(
    product_db_path: Path,
    terms: Iterable[object],
    *,
    limit: int = 200,
) -> dict[int, float]:
    """Return normalized FTS5 relevance for active, ready product profiles."""
    ensure_product_library_store(product_db_path)
    normalized: list[str] = []
    seen: set[str] = set()
    for value in terms:
        term = " ".join(str(value or "").strip().split())
        marker = term.casefold()
        if not term or marker in seen:
            continue
        seen.add(marker)
        normalized.append(term[:240])
        if len(normalized) >= 40:
            break
    if not normalized:
        return {}
    query = " OR ".join(
        f'"{term.replace(chr(34), chr(34) * 2)}"' for term in normalized
    )
    with _connect(product_db_path) as connection:
        rows = connection.execute(
            """
            SELECT CAST(product_search_fts.product_id AS INTEGER) AS product_id,
                   bm25(product_search_fts) AS fts_rank
            FROM product_search_fts
            JOIN products p
             ON p.id = CAST(product_search_fts.product_id AS INTEGER)
             AND p.is_active = 1
             AND p.lifecycle_status IN ('sampling', 'shipped')
            JOIN product_search_profiles sp
              ON sp.product_id = p.id
             AND sp.index_status = 'ready'
            WHERE product_search_fts MATCH ?
            ORDER BY fts_rank, product_id
            LIMIT ?
            """,
            (query, min(max(int(limit), 1), 1000)),
        ).fetchall()
    if not rows:
        return {}
    relevance = [max(-float(row["fts_rank"] or 0), 0.0) for row in rows]
    best = max(relevance) if relevance else 0.0
    result: dict[int, float] = {}
    for index, row in enumerate(rows):
        score = relevance[index] / best if best > 0 else 1.0 / (1.0 + index)
        result[int(row["product_id"])] = min(max(float(score), 0.0), 1.0)
    return result


def search_candidate_fts(
    product_db_path: Path,
    terms: Iterable[object],
    *,
    limit: int = 200,
) -> dict[str, float]:
    return _search_candidate_fts(product_db_path, terms, limit=limit)


def create_case(
    matcher_db_path: Path,
    *,
    case_id: str | None = None,
    original_name: str,
    stored_relpath: str,
    sha256: str,
    size_bytes: int,
    mimetype: str,
    vision_model: str,
    embedding_model: str,
) -> dict[str, Any]:
    case_id = str(case_id or uuid.uuid4().hex)
    now = time.time()
    with _connect(matcher_db_path) as connection:
        connection.execute(
            """
            INSERT INTO trend_cases (
                id, original_name, stored_relpath, sha256, size_bytes, mimetype,
                status, vision_model, embedding_model, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                case_id,
                str(original_name or "")[:255],
                str(stored_relpath or "")[:500],
                str(sha256 or "")[:64],
                max(int(size_bytes), 0),
                str(mimetype or "")[:160],
                str(vision_model or "")[:160],
                str(embedding_model or "")[:160],
                now,
                now,
            ),
        )
    return get_case(matcher_db_path, case_id) or {}


def _case_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    item = dict(row)
    item["signals"] = _decode(item.pop("signals_json", "{}"), {})
    item["confirmed_signals"] = _decode(item.pop("confirmed_signals_json", "{}"), {})
    item["warnings"] = _decode(item.pop("warnings_json", "[]"), [])
    return item


def get_case(matcher_db_path: Path, case_id: str) -> dict[str, Any] | None:
    with _connect(matcher_db_path) as connection:
        row = connection.execute("SELECT * FROM trend_cases WHERE id = ?", (str(case_id),)).fetchone()
    return _case_from_row(row)


def claim_case(matcher_db_path: Path, *, status: str) -> dict[str, Any] | None:
    if status not in {"queued", "queued_matching"}:
        raise ValueError("任务认领状态无效。")
    claimed_status = "analyzing" if status == "queued" else "matching"
    now = time.time()
    with _connect(matcher_db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT id FROM trend_cases WHERE status = ? ORDER BY created_at LIMIT 1",
            (status,),
        ).fetchone()
        if row is None:
            connection.commit()
            return None
        case_id = str(row["id"])
        claim_token = str(uuid.uuid4())
        cursor = connection.execute(
            """
            UPDATE trend_cases SET status = ?, claimed_at = ?, attempts = attempts + 1,
                error_message = '', claim_token = ?, updated_at = ?
            WHERE id = ? AND status = ?
            """,
            (claimed_status, now, claim_token, now, case_id, status),
        )
        connection.commit()
    if int(cursor.rowcount or 0) != 1:
        return None
    return get_case(matcher_db_path, case_id)


def save_case_analysis(
    matcher_db_path: Path,
    *,
    case_id: str,
    page_count: int,
    extracted_text: str,
    signals: Mapping[str, object],
    warnings: Iterable[object],
    claim_token: object,
) -> dict[str, Any]:
    now = time.time()
    with _connect(matcher_db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE trend_cases
            SET status = 'awaiting_confirmation', page_count = ?, extracted_text = ?,
                signals_json = ?, warnings_json = ?, error_message = '', claimed_at = 0,
                claim_token = '', updated_at = ?
            WHERE id = ? AND status = 'analyzing' AND claim_token = ?
            """,
            (
                max(int(page_count), 0),
                str(extracted_text or "")[:500000],
                _json(dict(signals)),
                _json([str(item) for item in warnings]),
                now,
                str(case_id),
                str(claim_token or "").strip(),
            ),
        )
    result = get_case(matcher_db_path, case_id) or {}
    result["stale"] = int(cursor.rowcount or 0) != 1
    return result


def confirm_case(
    matcher_db_path: Path,
    *,
    case_id: str,
    signals: Mapping[str, object],
) -> dict[str, Any]:
    if not has_substantive_trend_signals(signals):
        raise ValueError("确认后的趋势信号至少需要摘要或一项正向趋势条件。")
    now = time.time()
    with _connect(matcher_db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE trend_cases
            SET status = 'queued_matching', confirmed_signals_json = ?,
                error_message = '', claimed_at = 0, claim_token = '', updated_at = ?
            WHERE id = ? AND status = 'awaiting_confirmation'
            """,
            (_json(dict(signals)), now, str(case_id)),
        )
    if int(cursor.rowcount or 0) != 1:
        raise ValueError("趋势信号尚未完成分析，或已经确认过。")
    return get_case(matcher_db_path, case_id) or {}


def save_matches(
    matcher_db_path: Path,
    *,
    case_id: str,
    matches: Iterable[Mapping[str, object]],
    index_version: str,
    claim_token: object,
) -> dict[str, Any]:
    normalized_matches: list[dict[str, Any]] = []
    identities: set[tuple[str, str]] = set()
    for rank, raw_match in enumerate(matches, start=1):
        if rank > 200:
            break
        match = dict(raw_match)
        entity_kind = str(match.get("entity_kind") or "").strip().lower()
        if not entity_kind and match.get("product_id") is not None:
            entity_kind = "product"
        if entity_kind == "candidate":
            entity_kind = "candidate_item"
        if entity_kind not in ENTITY_KINDS:
            raise ValueError("匹配结果实体类型无效。")
        raw_entity_id = match.get("entity_id")
        if raw_entity_id is None and entity_kind == "product":
            raw_entity_id = match.get("product_id")
        entity_id = str(raw_entity_id or "").strip()
        if not entity_id:
            raise ValueError("匹配结果实体编号不能为空。")
        if entity_kind == "product":
            try:
                product_id = int(entity_id)
            except (TypeError, ValueError) as exc:
                raise ValueError("产品匹配实体编号无效。") from exc
            if product_id < 1:
                raise ValueError("产品匹配实体编号无效。")
            entity_id = str(product_id)
        else:
            try:
                entity_id = str(uuid.UUID(entity_id))
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError("候选素材匹配实体编号无效。") from exc
        identity = (entity_kind, entity_id)
        if identity in identities:
            raise ValueError("匹配结果包含重复实体。")
        identities.add(identity)
        snapshot_source = match.get(entity_kind)
        if not isinstance(snapshot_source, Mapping) and entity_kind == "candidate_item":
            snapshot_source = match.get("candidate")
        if not isinstance(snapshot_source, Mapping):
            snapshot_source = match.get("entity")
        snapshot = dict(snapshot_source) if isinstance(snapshot_source, Mapping) else {}
        if entity_kind == "candidate_item":
            for forbidden in (
                "keycode",
                "name",
                "name_zh",
                "name_en",
                "lifecycle_status",
                "stage",
                "product_id",
            ):
                snapshot.pop(forbidden, None)
        normalized_matches.append(
            {
                "entity_kind": entity_kind,
                "entity_id": entity_id,
                "rank": rank,
                "score": float(match.get("score") or 0),
                "semantic_score": float(match.get("semantic_score") or 0),
                "attribute_score": float(match.get("attribute_score") or 0),
                "category_score": float(match.get("category_score") or 0),
                "lexical_score": float(match.get("lexical_score") or 0),
                "reasons": list(match.get("reasons") or []),
                "differences": list(match.get("differences") or []),
                "snapshot": snapshot,
            }
        )
    now = time.time()
    with _connect(matcher_db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        case_row = connection.execute(
            "SELECT status, index_version, claim_token FROM trend_cases WHERE id = ?",
            (str(case_id),),
        ).fetchone()
        if case_row is None:
            raise ValueError("趋势任务不存在。")
        existing_rows = connection.execute(
            """
            SELECT entity_kind, entity_id, rank, score, semantic_score,
                   attribute_score, category_score, lexical_score,
                   reasons_json, differences_json, entity_snapshot_json
            FROM trend_entity_matches WHERE case_id = ? ORDER BY rank
            """,
            (str(case_id),),
        ).fetchall()
        existing_matches = [
            {
                "entity_kind": (
                    "candidate_item"
                    if str(row["entity_kind"]) == "candidate"
                    else str(row["entity_kind"])
                ),
                "entity_id": str(row["entity_id"]),
                "rank": int(row["rank"]),
                "score": float(row["score"]),
                "semantic_score": float(row["semantic_score"]),
                "attribute_score": float(row["attribute_score"]),
                "category_score": float(row["category_score"]),
                "lexical_score": float(row["lexical_score"]),
                "reasons": _decode(row["reasons_json"], []),
                "differences": _decode(row["differences_json"], []),
                "snapshot": _decode(row["entity_snapshot_json"], {}),
            }
            for row in existing_rows
        ]
        idempotent_replay = (
            str(case_row["status"] or "") == "ready"
            and str(case_row["index_version"] or "") == str(index_version or "")[:160]
            and existing_matches == normalized_matches
        )
        expected_claim_token = str(claim_token or "").strip()
        claim_is_current = (
            str(case_row["status"] or "") == "matching"
            and bool(expected_claim_token)
            and expected_claim_token == str(case_row["claim_token"] or "")
        )
        if not idempotent_replay and not claim_is_current:
            connection.commit()
            result = get_case(matcher_db_path, case_id) or {}
            result["stale"] = True
            return result
        if not idempotent_replay:
            connection.execute("DELETE FROM trend_matches WHERE case_id = ?", (str(case_id),))
            connection.execute(
                "DELETE FROM trend_entity_matches WHERE case_id = ?",
                (str(case_id),),
            )
            for match in normalized_matches:
                connection.execute(
                    """
                    INSERT INTO trend_entity_matches (
                        case_id, entity_kind, entity_id, rank, score, semantic_score,
                        attribute_score, category_score, lexical_score,
                        reasons_json, differences_json, entity_snapshot_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(case_id),
                        match["entity_kind"],
                        match["entity_id"],
                        match["rank"],
                        match["score"],
                        match["semantic_score"],
                        match["attribute_score"],
                        match["category_score"],
                        match["lexical_score"],
                        _json(match["reasons"]),
                        _json(match["differences"]),
                        _json(match["snapshot"]),
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE trend_cases
                SET status = 'ready', index_version = ?, error_message = '',
                    claimed_at = 0, claim_token = '', updated_at = ?
                WHERE id = ? AND status = 'matching' AND claim_token = ?
                """,
                (
                    str(index_version or "")[:160],
                    now,
                    str(case_id),
                    expected_claim_token,
                ),
            )
        connection.commit()
    result = get_case(matcher_db_path, case_id) or {}
    result["stale"] = False
    result["replayed"] = idempotent_replay
    return result


def fail_case(
    matcher_db_path: Path,
    case_id: str,
    message: object,
    *,
    claim_token: object,
    expected_status: str,
) -> dict[str, Any]:
    if expected_status not in {"analyzing", "matching"}:
        raise ValueError("趋势任务失败状态无效。")
    with _connect(matcher_db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE trend_cases
            SET status = 'failed', error_message = ?, claimed_at = 0,
                claim_token = '', updated_at = ?
            WHERE id = ? AND status = ? AND claim_token = ?
            """,
            (
                str(message or "趋势任务失败。")[:2000],
                time.time(),
                str(case_id),
                expected_status,
                str(claim_token or "").strip(),
            ),
        )
    result = get_case(matcher_db_path, case_id) or {}
    result["stale"] = int(cursor.rowcount or 0) != 1
    return result


def list_matches(
    matcher_db_path: Path,
    *,
    case_id: str,
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    safe_limit = min(max(int(limit), 1), 200)
    safe_offset = max(int(offset), 0)
    with _connect(matcher_db_path) as connection:
        v2_count_row = connection.execute(
            "SELECT COUNT(*) AS total FROM trend_entity_matches WHERE case_id = ?",
            (str(case_id),),
        ).fetchone()
        v2_total = int(dict(v2_count_row or {}).get("total") or 0)
        if v2_total:
            rows = connection.execute(
                """
                SELECT * FROM trend_entity_matches
                WHERE case_id = ? ORDER BY rank LIMIT ? OFFSET ?
                """,
                (str(case_id), safe_limit, safe_offset),
            ).fetchall()
            legacy = False
            total = v2_total
        else:
            count_row = connection.execute(
                "SELECT COUNT(*) AS total FROM trend_matches WHERE case_id = ?",
                (str(case_id),),
            ).fetchone()
            rows = connection.execute(
                """
                SELECT * FROM trend_matches
                WHERE case_id = ? ORDER BY rank LIMIT ? OFFSET ?
                """,
                (str(case_id), safe_limit, safe_offset),
            ).fetchall()
            legacy = True
            total = int(dict(count_row or {}).get("total") or 0)
    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["reasons"] = _decode(item.pop("reasons_json", "[]"), [])
        item["differences"] = _decode(item.pop("differences_json", "[]"), [])
        if legacy:
            product_id = int(item["product_id"])
            item["entity_kind"] = "product"
            item["entity_id"] = str(product_id)
            item["result_schema_version"] = 1
            item["product"] = _decode(item.pop("product_snapshot_json", "{}"), {})
        else:
            snapshot = _decode(item.pop("entity_snapshot_json", "{}"), {})
            if item["entity_kind"] == "candidate":
                item["entity_kind"] = "candidate_item"
            item["result_schema_version"] = 2
            if item["entity_kind"] == "product":
                item["product_id"] = int(item["entity_id"])
                item["product"] = snapshot
            else:
                item["candidate_item"] = snapshot
        results.append(item)
    return results, total


def matcher_stats(product_db_path: Path, matcher_db_path: Path) -> dict[str, int]:
    with _connect(product_db_path) as connection:
        index_rows = connection.execute(
            """
            SELECT sp.index_status, COUNT(*) AS count
            FROM product_search_profiles sp
            JOIN products p ON p.id = sp.product_id
              AND p.is_active = 1
              AND p.lifecycle_status IN ('sampling', 'shipped')
            GROUP BY sp.index_status
            """
        ).fetchall()
    with _connect(matcher_db_path) as connection:
        case_rows = connection.execute(
            "SELECT status, COUNT(*) AS count FROM trend_cases GROUP BY status"
        ).fetchall()
    candidate_rows = candidate_stats(product_db_path)
    return {
        **{f"index_{row['index_status']}": int(row["count"]) for row in index_rows},
        **{f"candidate_{key}": int(value) for key, value in candidate_rows.items()},
        **{f"case_{row['status']}": int(row["count"]) for row in case_rows},
    }
