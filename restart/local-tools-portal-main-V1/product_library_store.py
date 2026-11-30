from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence


DEFAULT_PUBLIC_FIELDS = ["keycode", "name_zh", "name_en", "image", "material", "price"]
PRODUCT_LIFECYCLE_STATUSES = {"candidate", "sampling", "shipped"}
WRITABLE_PRODUCT_LIFECYCLE_STATUSES = {"sampling", "shipped"}
DEFAULT_PRODUCT_LIFECYCLE_STATUS = "sampling"
PRODUCT_CATEGORY_SOURCES = {"", "manual", "ai"}
PRODUCT_IMPORT_BATCH_STATUSES = {
    "started", "processing", "success", "partial", "failed", "stored",
    "completed", "rollback_partial", "rolled_back",
}
PRODUCT_IMPORT_BATCH_TRANSITIONS = {
    "started": {"started", "processing", "completed", "failed"},
    "processing": {"processing", "success", "partial", "completed", "failed"},
    "success": {"success"},
    "partial": {"partial"},
    "failed": {"failed"},
    "stored": {"stored"},
    "completed": {"completed"},
    "rollback_partial": {"rollback_partial"},
    "rolled_back": {"rolled_back"},
}


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def _connect_readonly(db_path: Path) -> Iterator[sqlite3.Connection]:
    path = Path(db_path).resolve()
    if not path.is_file():
        raise FileNotFoundError("产品资料库数据库不存在。")
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        yield connection
    finally:
        connection.close()


def _mark_product_search_pending(connection: sqlite3.Connection, product_id: int) -> None:
    connection.execute(
        """
        INSERT INTO product_search_profiles (product_id, index_status, error_message)
        VALUES (?, 'pending', '')
        ON CONFLICT(product_id) DO UPDATE SET
            index_status = 'pending',
            error_message = ''
        """,
        (int(product_id),),
    )


def _candidate_pool_tables_available(connection: sqlite3.Connection) -> bool:
    expected = {"candidate_items", "candidate_search_profiles"}
    rows = connection.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table'
          AND name IN ('candidate_items', 'candidate_search_profiles')
        """
    ).fetchall()
    present = {str(row["name"] or "") for row in rows}
    if not present:
        return False
    if present != expected:
        raise RuntimeError("候选素材池数据表不完整，请先完成数据库迁移。")
    return True


def _mark_candidate_category_search_pending(
    connection: sqlite3.Connection,
    *,
    category_id: int,
) -> None:
    if not _candidate_pool_tables_available(connection):
        return

    profile_columns = {
        str(row["name"] or "")
        for row in connection.execute("PRAGMA table_info(candidate_search_profiles)").fetchall()
    }
    if not {"candidate_id", "index_status"}.issubset(profile_columns):
        raise RuntimeError("候选素材索引表结构不完整，请先完成数据库迁移。")

    assignments = ["index_status = 'pending'"]
    if "error_message" in profile_columns:
        assignments.append("error_message = ''")
    if "claimed_at" in profile_columns:
        assignments.append("claimed_at = 0")
    if "claim_token" in profile_columns:
        assignments.append("claim_token = ''")
    if "claim_source_hash" in profile_columns:
        assignments.append("claim_source_hash = ''")
    connection.execute(
        f"""
        UPDATE candidate_search_profiles
        SET {', '.join(assignments)}
        WHERE candidate_id IN (
            SELECT id
            FROM candidate_items
            WHERE category_id = ?
        )
        """,
        (int(category_id),),
    )


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def _as_text(value: object, *, label: str, required: bool = False, limit: int = 240) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{label}不能为空。")
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符。")
    return text


def _public_fields_json(public_fields: list[str] | tuple[str, ...] | None) -> str:
    fields = [str(field or "").strip() for field in (public_fields if public_fields is not None else DEFAULT_PUBLIC_FIELDS)]
    fields = [field for field in fields if field]
    return json.dumps(fields, ensure_ascii=False)


def _lifecycle_status(value: object, *, default: str = DEFAULT_PRODUCT_LIFECYCLE_STATUS) -> str:
    status = str(value or "").strip().lower()
    if not status:
        return default
    if status not in PRODUCT_LIFECYCLE_STATUSES:
        raise ValueError("产品阶段只能是“候选选品”、“打样中”或“已出货”。")
    return status


def _writable_lifecycle_status(value: object, *, default: str = DEFAULT_PRODUCT_LIFECYCLE_STATUS) -> str:
    status = _lifecycle_status(value, default=default)
    if status not in WRITABLE_PRODUCT_LIFECYCLE_STATUSES:
        raise ValueError("正式产品不能使用“候选选品”阶段，请使用候选素材池。")
    return status


def _category_source(value: object) -> str:
    source = str(value or "").strip().lower()
    if source not in PRODUCT_CATEGORY_SOURCES:
        raise ValueError("产品品类来源无效。")
    return source


def _sha256(value: object, *, label: str = "SHA-256") -> str:
    digest = str(value or "").strip().lower()
    if not digest:
        return ""
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ValueError(f"{label} 必须是 64 位十六进制字符串。")
    return digest


def _canonical_snapshot(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _product_import_snapshot(row: sqlite3.Row | dict[str, Any]) -> str:
    value = dict(row)
    return _canonical_snapshot({
        "barcode": str(value.get("barcode") or ""),
        "category_id": int(value["category_id"]) if value.get("category_id") is not None else None,
        "category_source": str(value.get("category_source") or ""),
        "is_active": int(value.get("is_active") or 0),
        "keycode": str(value.get("keycode") or ""),
        "lifecycle_status": str(value.get("lifecycle_status") or ""),
        "material": str(value.get("material") or ""),
        "name_en": str(value.get("name_en") or ""),
        "name_zh": str(value.get("name_zh") or ""),
        "price": str(value.get("price") or ""),
        "public_fields_json": str(value.get("public_fields_json") or ""),
    })


def _asset_import_snapshot(row: sqlite3.Row | dict[str, Any]) -> str:
    value = dict(row)
    return _canonical_snapshot({
        "asset_type": str(value.get("asset_type") or ""),
        "import_batch_id": int(value["import_batch_id"]) if value.get("import_batch_id") is not None else None,
        "mimetype": str(value.get("mimetype") or ""),
        "original_name": str(value.get("original_name") or ""),
        "product_id": int(value.get("product_id") or 0),
        "sha256": str(value.get("sha256") or ""),
        "size_bytes": int(value.get("size_bytes") or 0),
        "sort_order": int(value.get("sort_order") or 0),
        "stored_relpath": str(value.get("stored_relpath") or ""),
    })


def _decode_public_fields(value: object) -> list[str]:
    try:
        payload = json.loads(str(value or "[]"))
    except Exception:
        payload = []
    if not isinstance(payload, list):
        payload = []
    return [str(field or "").strip() for field in payload if str(field or "").strip()]


def _normalized_aliases(values: object, *, exclude: str = "") -> list[str]:
    raw_values: list[object]
    if isinstance(values, str):
        try:
            parsed = json.loads(values)
        except Exception:
            parsed = [part for part in values.replace("，", ",").split(",")]
        raw_values = parsed if isinstance(parsed, list) else []
    elif isinstance(values, (list, tuple, set)):
        raw_values = list(values)
    else:
        raw_values = []
    excluded = str(exclude or "").strip().casefold()
    seen: set[str] = set()
    aliases: list[str] = []
    for value in raw_values:
        alias = _as_text(value, label="品类别名", limit=120)
        folded = alias.casefold()
        if not alias or folded == excluded or folded in seen:
            continue
        seen.add(folded)
        aliases.append(alias)
    return aliases


def _category_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    category = _row_to_dict(row)
    if category is None:
        return None
    category["id"] = int(category["id"])
    category["is_active"] = bool(category.get("is_active"))
    category["merged_into_id"] = (
        int(category["merged_into_id"])
        if category.get("merged_into_id") is not None
        else None
    )
    category["aliases"] = _normalized_aliases(
        category.get("aliases_json"),
        exclude=str(category.get("name") or ""),
    )
    return category


def _new_public_token(connection: sqlite3.Connection) -> str:
    for _attempt in range(50):
        token = secrets.token_urlsafe(18).rstrip("=")
        row = connection.execute("SELECT 1 FROM products WHERE public_token = ?", (token,)).fetchone()
        if row is None:
            return token
    raise RuntimeError("无法生成唯一的公开资料 token。")


def _product_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    product = _row_to_dict(row)
    if product is None:
        return None
    product["is_active"] = bool(product.get("is_active"))
    product["lifecycle_status"] = _lifecycle_status(product.get("lifecycle_status"))
    product["public_fields"] = _decode_public_fields(product.get("public_fields_json"))
    product["category_id"] = int(product["category_id"]) if product.get("category_id") is not None else None
    product["category_source"] = _category_source(product.get("category_source"))
    return product


def ensure_store(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keycode TEXT NOT NULL COLLATE NOCASE UNIQUE,
                barcode TEXT NOT NULL DEFAULT '',
                name_zh TEXT NOT NULL DEFAULT '',
                name_en TEXT NOT NULL DEFAULT '',
                material TEXT NOT NULL DEFAULT '',
                price TEXT NOT NULL DEFAULT '',
                lifecycle_status TEXT NOT NULL DEFAULT 'sampling',
                category_id INTEGER,
                category_source TEXT NOT NULL DEFAULT '',
                public_token TEXT NOT NULL DEFAULT '',
                public_fields_json TEXT NOT NULL DEFAULT '[]',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by_user_id INTEGER,
                updated_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        existing_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(products)").fetchall()
        }
        product_column_defaults = {
            "barcode": "TEXT NOT NULL DEFAULT ''",
            "material": "TEXT NOT NULL DEFAULT ''",
            "price": "TEXT NOT NULL DEFAULT ''",
            "category_id": "INTEGER",
            "category_source": "TEXT NOT NULL DEFAULT ''",
            "public_token": "TEXT NOT NULL DEFAULT ''",
            "public_fields_json": "TEXT NOT NULL DEFAULT '[]'",
        }
        if "lifecycle_status" not in existing_columns:
            # Before lifecycle was explicit, every existing library row belonged
            # to the historic "打样中" collection. Preserve that meaning during
            # migration; ordinary user-created products default to sampling.
            connection.execute(
                "ALTER TABLE products ADD COLUMN lifecycle_status TEXT NOT NULL DEFAULT 'sampling'"
            )
        for column_name, column_sql in product_column_defaults.items():
            if column_name not in existing_columns:
                connection.execute(f"ALTER TABLE products ADD COLUMN {column_name} {column_sql}")
        for row in connection.execute("SELECT id FROM products WHERE public_token = '' OR public_token IS NULL").fetchall():
            connection.execute(
                "UPDATE products SET public_token = ? WHERE id = ?",
                (_new_public_token(connection), int(row["id"])),
            )
        connection.execute(
            "UPDATE products SET public_fields_json = ? WHERE public_fields_json = '' OR public_fields_json IS NULL",
            (_public_fields_json(DEFAULT_PUBLIC_FIELDS),),
        )
        connection.execute(
            "UPDATE products SET lifecycle_status = ? WHERE lifecycle_status = '' OR lifecycle_status IS NULL",
            (DEFAULT_PRODUCT_LIFECYCLE_STATUS,),
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                aliases_json TEXT NOT NULL DEFAULT '[]',
                merged_into_id INTEGER REFERENCES product_categories(id),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by_user_id INTEGER,
                updated_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                asset_type TEXT NOT NULL,
                original_name TEXT NOT NULL DEFAULT '',
                stored_relpath TEXT NOT NULL,
                mimetype TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                sha256 TEXT NOT NULL DEFAULT '',
                import_batch_id INTEGER REFERENCES product_import_batches(id),
                sort_order INTEGER NOT NULL DEFAULT 0,
                uploaded_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_token TEXT NOT NULL COLLATE NOCASE UNIQUE,
                batch_kind TEXT NOT NULL DEFAULT 'import',
                source_workbook_name TEXT NOT NULL DEFAULT '',
                source_zip_name TEXT NOT NULL DEFAULT '',
                inbox_relpath TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL,
                summary_json TEXT NOT NULL DEFAULT '{}',
                log_text TEXT NOT NULL DEFAULT ''
            )
            """
        )
        asset_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(product_assets)").fetchall()
        }
        if "sha256" not in asset_columns:
            connection.execute(
                "ALTER TABLE product_assets ADD COLUMN sha256 TEXT NOT NULL DEFAULT ''"
            )
        if "import_batch_id" not in asset_columns:
            connection.execute(
                "ALTER TABLE product_assets ADD COLUMN import_batch_id INTEGER REFERENCES product_import_batches(id)"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_import_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_batch_id INTEGER NOT NULL REFERENCES product_import_batches(id),
                manifest_id TEXT NOT NULL,
                source_item_id TEXT NOT NULL,
                item_kind TEXT NOT NULL CHECK(item_kind IN ('product', 'asset')),
                product_id INTEGER,
                asset_id INTEGER,
                action TEXT NOT NULL CHECK(action IN ('created', 'reused')),
                source_sha256 TEXT NOT NULL DEFAULT '',
                target_snapshot_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                UNIQUE(manifest_id, source_item_id, item_kind)
            )
            """
        )
        import_item_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(product_import_items)").fetchall()
        }
        if "target_snapshot_json" not in import_item_columns:
            connection.execute(
                "ALTER TABLE product_import_items ADD COLUMN target_snapshot_json TEXT NOT NULL DEFAULT '{}'"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_import_item_reuses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_item_id INTEGER NOT NULL REFERENCES product_import_items(id) ON DELETE CASCADE,
                import_batch_id INTEGER NOT NULL REFERENCES product_import_batches(id),
                created_at REAL NOT NULL,
                UNIQUE(import_item_id, import_batch_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_import_item_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_import_item_id INTEGER NOT NULL,
                import_batch_id INTEGER NOT NULL,
                manifest_id TEXT NOT NULL,
                source_item_id TEXT NOT NULL,
                item_kind TEXT NOT NULL,
                product_id INTEGER,
                asset_id INTEGER,
                action TEXT NOT NULL,
                source_sha256 TEXT NOT NULL DEFAULT '',
                target_snapshot_json TEXT NOT NULL DEFAULT '{}',
                archived_reason TEXT NOT NULL DEFAULT '',
                archived_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_library_editors (
                user_id INTEGER PRIMARY KEY,
                can_edit INTEGER NOT NULL DEFAULT 0,
                updated_by_user_id INTEGER,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS product_search_profiles (
                product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
                source_hash TEXT NOT NULL DEFAULT '',
                structured_json TEXT NOT NULL DEFAULT '{}',
                search_text TEXT NOT NULL DEFAULT '',
                embedding_json TEXT NOT NULL DEFAULT '[]',
                indexed_image_count INTEGER NOT NULL DEFAULT 0,
                model_version TEXT NOT NULL DEFAULT '',
                prompt_version TEXT NOT NULL DEFAULT '',
                schema_version INTEGER NOT NULL DEFAULT 1,
                index_status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS product_search_fts
            USING fts5(product_id UNINDEXED, search_text, tokenize='unicode61')
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO product_search_profiles (product_id, index_status)
            SELECT id, 'pending' FROM products
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_products_keycode ON products(keycode)")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_products_public_token ON products(public_token) WHERE public_token != ''")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_products_updated ON products(updated_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_products_lifecycle_status ON products(lifecycle_status, updated_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id, updated_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_product_categories_active ON product_categories(is_active, name)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_product_search_status ON product_search_profiles(index_status, updated_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_product_assets_product ON product_assets(product_id, asset_type, sort_order, id)")
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_product_assets_product_type_sha256
            ON product_assets(product_id, asset_type, sha256)
            WHERE sha256 != ''
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_import_batches_created ON product_import_batches(created_at DESC)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_product_import_items_batch ON product_import_items(import_batch_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_product_import_items_product ON product_import_items(product_id, import_batch_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_product_import_items_asset ON product_import_items(asset_id, import_batch_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_product_import_item_reuses_batch ON product_import_item_reuses(import_batch_id, import_item_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_product_import_item_history_batch ON product_import_item_history(import_batch_id, original_import_item_id)"
        )
    return db_path


def list_products(
    db_path: Path,
    *,
    query: str = "",
    include_inactive: bool = False,
    lifecycle_status: str = "",
    category_id: int | None = None,
    index_status: str = "",
    asset_filters: Sequence[str] = (),
    limit: int | None = 1000,
    offset: int = 0,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    search = str(query or "").strip().lower()
    where = []
    params: list[object] = []
    if not include_inactive:
        where.append("p.is_active = 1")
    status_filter = str(lifecycle_status or "").strip().lower()
    if status_filter:
        where.append("p.lifecycle_status = ?")
        params.append(_lifecycle_status(status_filter))
    if category_id is not None:
        if int(category_id) == 0:
            where.append("p.category_id IS NULL")
        else:
            where.append("p.category_id = ?")
            params.append(int(category_id))
    normalized_index_status = str(index_status or "").strip().lower()
    if normalized_index_status:
        if normalized_index_status not in {"pending", "processing", "ready", "failed"}:
            raise ValueError("产品索引状态无效。")
        where.append("COALESCE(sp.index_status, 'pending') = ?")
        params.append(normalized_index_status)
    selected = set(asset_filters)
    # OR within a presence pair, AND between independent asset dimensions.
    for key, condition in (
        ("model", "(af.asset_type IN ('stp', 'model3d') OR (af.asset_type = 'cad' AND (lower(af.original_name) LIKE '%.stp' OR lower(af.original_name) LIKE '%.step' OR lower(af.original_name) LIKE '%.igs' OR lower(af.original_name) LIKE '%.iges')))"),
        ("image", "af.asset_type = 'image'"),
        ("stp", "(lower(af.original_name) LIKE '%.stp' OR lower(af.original_name) LIKE '%.step')"),
    ):
        present, absent = f"has_{key}" in selected, f"no_{key}" in selected
        if present != absent:
            predicate = "EXISTS" if present else "NOT EXISTS"
            where.append(f"{predicate} (SELECT 1 FROM product_assets af WHERE af.product_id = p.id AND {condition})")
    if search:
        where.append(
            """
            (
                lower(p.keycode) LIKE ?
                OR lower(p.barcode) LIKE ?
                OR lower(p.name_zh) LIKE ?
                OR lower(p.name_en) LIKE ?
                OR lower(p.material) LIKE ?
                OR lower(p.price) LIKE ?
            )
            """
        )
        token = f"%{search}%"
        params.extend([token, token, token, token, token, token])
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    page_sql = ""
    if limit is not None:
        page_sql = "LIMIT ? OFFSET ?"
        params.extend([max(int(limit), 1), max(int(offset), 0)])
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT
                p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.is_active,
                p.material, p.price, p.lifecycle_status, p.category_id, p.category_source,
                c.name AS category_name, COALESCE(sp.index_status, 'pending') AS index_status,
                COALESCE(sp.error_message, '') AS index_error,
                p.public_token, p.public_fields_json,
                p.created_by_user_id, p.updated_by_user_id, p.created_at, p.updated_at,
                SUM(CASE WHEN a.asset_type = 'image' THEN 1 ELSE 0 END) AS image_count,
                SUM(CASE WHEN a.asset_type = 'cad' THEN 1 ELSE 0 END) AS cad_count,
                SUM(CASE WHEN a.asset_type = 'model3d' THEN 1 ELSE 0 END) AS model3d_count,
                SUM(CASE WHEN a.asset_type IN ('stp', 'cad', 'model3d') THEN 1 ELSE 0 END) AS stp_count,
                COUNT(a.id) AS asset_count
            FROM products p
            LEFT JOIN product_assets a ON a.product_id = p.id
            LEFT JOIN product_categories c ON c.id = p.category_id AND c.is_active = 1
            LEFT JOIN product_search_profiles sp ON sp.product_id = p.id
            {where_sql}
            GROUP BY p.id
            ORDER BY p.updated_at DESC, p.id DESC
            {page_sql}
            """,
            params,
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        for key in ("image_count", "cad_count", "model3d_count", "stp_count", "asset_count"):
            item[key] = int(item.get(key) or 0)
        item["is_active"] = bool(item.get("is_active"))
        item["lifecycle_status"] = _lifecycle_status(item.get("lifecycle_status"))
        item["category_id"] = int(item["category_id"]) if item.get("category_id") is not None else None
        item["category_source"] = _category_source(item.get("category_source"))
        item["public_fields"] = _decode_public_fields(item.get("public_fields_json"))
        result.append(item)
    return result


def product_stats(db_path: Path) -> dict[str, int]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_total,
                SUM(CASE WHEN is_active = 1 AND lifecycle_status = 'candidate' THEN 1 ELSE 0 END) AS candidate_total,
                SUM(CASE WHEN is_active = 1 AND lifecycle_status = 'sampling' THEN 1 ELSE 0 END) AS sampling_total,
                SUM(CASE WHEN is_active = 1 AND lifecycle_status = 'shipped' THEN 1 ELSE 0 END) AS shipped_total,
                SUM(CASE WHEN is_active = 1 AND category_id IS NULL THEN 1 ELSE 0 END) AS unclassified_total
            FROM products
            """
        ).fetchone()
        profile_row = connection.execute(
            """
            SELECT
                SUM(CASE WHEN p.is_active = 1 AND sp.index_status = 'ready' THEN 1 ELSE 0 END) AS index_ready_total,
                SUM(CASE WHEN p.is_active = 1 AND COALESCE(sp.index_status, 'pending') IN ('pending', 'processing') THEN 1 ELSE 0 END) AS index_pending_total,
                SUM(CASE WHEN p.is_active = 1 AND sp.index_status = 'failed' THEN 1 ELSE 0 END) AS index_failed_total
            FROM products p
            LEFT JOIN product_search_profiles sp ON sp.product_id = p.id
            """
        ).fetchone()
        asset_row = connection.execute(
            """
            SELECT
                SUM(CASE WHEN asset_type = 'image' THEN 1 ELSE 0 END) AS image_total,
                SUM(CASE WHEN asset_type = 'cad' THEN 1 ELSE 0 END) AS cad_total,
                SUM(CASE WHEN asset_type = 'model3d' THEN 1 ELSE 0 END) AS model3d_total,
                SUM(CASE WHEN asset_type IN ('stp', 'cad', 'model3d') THEN 1 ELSE 0 END) AS stp_total
            FROM product_assets
            """
        ).fetchone()
    item = dict(row) if row is not None else {}
    asset_item = dict(asset_row) if asset_row is not None else {}
    profile_item = dict(profile_row) if profile_row is not None else {}
    return {
        "total": int(item.get("total") or 0),
        "active_total": int(item.get("active_total") or 0),
        "candidate_total": int(item.get("candidate_total") or 0),
        "sampling_total": int(item.get("sampling_total") or 0),
        "shipped_total": int(item.get("shipped_total") or 0),
        "unclassified_total": int(item.get("unclassified_total") or 0),
        "index_ready_total": int(profile_item.get("index_ready_total") or 0),
        "index_pending_total": int(profile_item.get("index_pending_total") or 0),
        "index_failed_total": int(profile_item.get("index_failed_total") or 0),
        "image_total": int(asset_item.get("image_total") or 0),
        "cad_total": int(asset_item.get("cad_total") or 0),
        "model3d_total": int(asset_item.get("model3d_total") or 0),
        "stp_total": int(asset_item.get("stp_total") or 0),
    }


def get_product(db_path: Path, product_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material, p.price, p.lifecycle_status,
                   p.category_id, p.category_source, c.name AS category_name,
                   p.public_token, p.public_fields_json, p.is_active,
                   p.created_by_user_id, p.updated_by_user_id, p.created_at, p.updated_at
            FROM products p
            LEFT JOIN product_categories c ON c.id = p.category_id AND c.is_active = 1
            WHERE p.id = ?
            """,
            (int(product_id),),
        ).fetchone()
    return _product_from_row(row)


def _bulk_product_ids(product_ids: Sequence[object]) -> list[int]:
    normalized: list[int] = []
    seen: set[int] = set()
    for value in product_ids:
        product_id = int(value)
        if product_id < 1:
            raise ValueError("产品 ID 必须是正整数。")
        if product_id not in seen:
            seen.add(product_id)
            normalized.append(product_id)
    if len(normalized) > 200:
        raise ValueError("单次批量读取最多支持 200 个产品。")
    return normalized


def get_products_by_ids(
    db_path: Path,
    product_ids: Sequence[object],
) -> dict[int, dict[str, Any]]:
    """Read at most 200 products with one SELECT and no schema mutation."""

    normalized_ids = _bulk_product_ids(product_ids)
    if not normalized_ids:
        return {}
    placeholders = ",".join("?" for _value in normalized_ids)
    with _connect_readonly(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material, p.price, p.lifecycle_status,
                   p.category_id, p.category_source, c.name AS category_name,
                   p.public_token, p.public_fields_json, p.is_active,
                   p.created_by_user_id, p.updated_by_user_id, p.created_at, p.updated_at
            FROM products p
            LEFT JOIN product_categories c ON c.id = p.category_id AND c.is_active = 1
            WHERE p.id IN ({placeholders})
            """,
            normalized_ids,
        ).fetchall()
    products = {
        int(product["id"]): product
        for row in rows
        if (product := _product_from_row(row)) is not None
    }
    return {
        product_id: products[product_id]
        for product_id in normalized_ids
        if product_id in products
    }


def get_product_by_keycode(db_path: Path, keycode: str) -> dict[str, Any] | None:
    ensure_store(db_path)
    normalized = _as_text(keycode, label="keycode", required=True, limit=120)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material, p.price, p.lifecycle_status,
                   p.category_id, p.category_source, c.name AS category_name,
                   p.public_token, p.public_fields_json, p.is_active,
                   p.created_by_user_id, p.updated_by_user_id, p.created_at, p.updated_at
            FROM products p
            LEFT JOIN product_categories c ON c.id = p.category_id AND c.is_active = 1
            WHERE p.keycode = ?
            """,
            (normalized,),
        ).fetchone()
    return _product_from_row(row)


def get_product_by_public_token(db_path: Path, public_token: str) -> dict[str, Any] | None:
    ensure_store(db_path)
    token = _as_text(public_token, label="公开资料 token", required=True, limit=80)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material, p.price, p.lifecycle_status,
                   p.category_id, p.category_source, c.name AS category_name,
                   p.public_token, p.public_fields_json, p.is_active,
                   p.created_by_user_id, p.updated_by_user_id, p.created_at, p.updated_at
            FROM products p
            LEFT JOIN product_categories c ON c.id = p.category_id AND c.is_active = 1
            WHERE p.public_token = ?
            """,
            (token,),
        ).fetchone()
    return _product_from_row(row)


def upsert_product(
    db_path: Path,
    *,
    keycode: str,
    barcode: str | None = "",
    name_zh: str = "",
    name_en: str = "",
    material: str = "",
    price: str = "",
    lifecycle_status: str | None = None,
    category_id: int | None = None,
    category_source: str = "",
    public_fields: list[str] | None = None,
    user_id: int | None = None,
) -> tuple[dict[str, Any], bool]:
    ensure_store(db_path)
    code = _as_text(keycode, label="keycode", required=True, limit=120)
    barcode_text = None if barcode is None else _as_text(barcode, label="产品条码", limit=120)
    zh = _as_text(name_zh, label="中文品名", limit=240)
    en = _as_text(name_en, label="英文品名", limit=240)
    material_text = _as_text(material, label="材质", limit=240)
    price_text = _as_text(price, label="售价", limit=120)
    status = _writable_lifecycle_status(lifecycle_status) if lifecycle_status is not None else None
    normalized_category_id = int(category_id) if category_id not in (None, "") else None
    normalized_category_source = _category_source(category_source) if normalized_category_id is not None else ""
    fields_json = _public_fields_json(public_fields)
    now = time.time()
    existing = get_product_by_keycode(db_path, code)
    with _connect(db_path) as connection:
        if existing is None:
            cursor = connection.execute(
                """
                INSERT INTO products (
                    keycode, barcode, name_zh, name_en, material, price, lifecycle_status,
                    category_id, category_source, public_token, public_fields_json, is_active,
                    created_by_user_id, updated_by_user_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (code, barcode_text or "", zh, en, material_text, price_text, status or DEFAULT_PRODUCT_LIFECYCLE_STATUS, normalized_category_id, normalized_category_source, _new_public_token(connection), fields_json, user_id, user_id, now, now),
            )
            product_id = int(cursor.lastrowid)
            created = True
        else:
            product_id = int(existing["id"])
            connection.execute(
                """
                UPDATE products
                SET barcode = ?, name_zh = ?, name_en = ?, material = ?, price = ?, lifecycle_status = ?,
                    category_id = COALESCE(?, category_id),
                    category_source = CASE WHEN ? IS NULL THEN category_source ELSE ? END,
                    public_fields_json = ?, is_active = 1,
                    updated_by_user_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (str(existing.get("barcode") or "") if barcode_text is None else barcode_text, zh, en, material_text, price_text, status or str(existing.get("lifecycle_status") or DEFAULT_PRODUCT_LIFECYCLE_STATUS), normalized_category_id, normalized_category_id, normalized_category_source, fields_json, user_id, now, product_id),
            )
            created = False
        _mark_product_search_pending(connection, product_id)
    product = get_product(db_path, product_id)
    if product is None:
        raise RuntimeError("产品保存后读取失败。")
    return product, created


def update_product(
    db_path: Path,
    product_id: int,
    *,
    keycode: str,
    barcode: str = "",
    name_zh: str = "",
    name_en: str = "",
    material: str = "",
    price: str = "",
    lifecycle_status: str | None = None,
    category_id: int | None = None,
    category_source: str = "manual",
    public_fields: list[str] | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    code = _as_text(keycode, label="keycode", required=True, limit=120)
    barcode_text = _as_text(barcode, label="产品条码", limit=120)
    zh = _as_text(name_zh, label="中文品名", limit=240)
    en = _as_text(name_en, label="英文品名", limit=240)
    material_text = _as_text(material, label="材质", limit=240)
    price_text = _as_text(price, label="售价", limit=120)
    existing = get_product(db_path, int(product_id))
    if existing is None:
        raise ValueError("产品不存在。")
    status = _writable_lifecycle_status(lifecycle_status) if lifecycle_status is not None else str(existing.get("lifecycle_status") or DEFAULT_PRODUCT_LIFECYCLE_STATUS)
    normalized_category_id = int(category_id) if category_id not in (None, "") else None
    normalized_category_source = _category_source(category_source) if normalized_category_id is not None else ""
    fields_json = _public_fields_json(public_fields)
    now = time.time()
    try:
        with _connect(db_path) as connection:
            connection.execute(
                """
                UPDATE products
                SET keycode = ?, barcode = ?, name_zh = ?, name_en = ?, material = ?, price = ?, lifecycle_status = ?,
                    category_id = ?, category_source = ?, public_fields_json = ?,
                    updated_by_user_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (code, barcode_text, zh, en, material_text, price_text, status, normalized_category_id, normalized_category_source, fields_json, user_id, now, int(product_id)),
            )
            _mark_product_search_pending(connection, int(product_id))
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个 keycode 已经存在。") from exc
    product = get_product(db_path, int(product_id))
    if product is None:
        raise ValueError("产品不存在。")
    return product


def update_all_public_fields(
    db_path: Path,
    *,
    public_fields: list[str] | None = None,
    user_id: int | None = None,
    include_inactive: bool = False,
) -> int:
    ensure_store(db_path)
    fields_json = _public_fields_json(public_fields)
    now = time.time()
    where_sql = "" if include_inactive else "WHERE is_active = 1"
    with _connect(db_path) as connection:
        cursor = connection.execute(
            f"""
            UPDATE products
            SET public_fields_json = ?, updated_by_user_id = ?, updated_at = ?
            {where_sql}
            """,
            (fields_json, user_id, now),
        )
    return max(int(cursor.rowcount or 0), 0)


def soft_delete_product(db_path: Path, product_id: int, *, user_id: int | None = None) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE products
            SET is_active = 0, updated_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (user_id, now, int(product_id)),
        )
    product = get_product(db_path, int(product_id))
    if product is None:
        raise ValueError("产品不存在。")
    return product


def add_asset(
    db_path: Path,
    *,
    product_id: int,
    asset_type: str,
    original_name: str,
    stored_relpath: str,
    mimetype: str = "",
    size_bytes: int = 0,
    sha256: str = "",
    import_batch_id: int | None = None,
    uploaded_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_type = str(asset_type or "").strip().lower()
    if normalized_type not in {"image", "cad", "model3d", "stp"}:
        raise ValueError("附件类型无效。")
    if get_product(db_path, int(product_id)) is None:
        raise ValueError("产品不存在。")
    normalized_sha256 = _sha256(sha256, label="附件 SHA-256")
    normalized_batch_id = int(import_batch_id) if import_batch_id not in (None, "") else None
    if normalized_batch_id is not None and normalized_batch_id < 1:
        raise ValueError("导入批次无效。")
    now = time.time()
    with _connect(db_path) as connection:
        if normalized_batch_id is not None:
            _require_writable_import_batch(connection, normalized_batch_id)
        if normalized_sha256:
            existing = connection.execute(
                """
                SELECT id, product_id, asset_type, original_name, stored_relpath,
                       mimetype, size_bytes, sha256, import_batch_id, sort_order,
                       uploaded_by_user_id, created_at
                FROM product_assets
                WHERE product_id = ? AND asset_type = ? AND sha256 = ?
                """,
                (int(product_id), normalized_type, normalized_sha256),
            ).fetchone()
            if existing is not None:
                reused_asset = dict(existing)
                reused_asset["reused"] = True
                return reused_asset
        row = connection.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 1 AS next_order FROM product_assets WHERE product_id = ? AND asset_type = ?",
            (int(product_id), normalized_type),
        ).fetchone()
        row_item = dict(row) if row is not None else {}
        sort_order = int(row_item.get("next_order") or 1)
        try:
            cursor = connection.execute(
                """
                INSERT INTO product_assets (
                    product_id, asset_type, original_name, stored_relpath,
                    mimetype, size_bytes, sha256, import_batch_id, sort_order,
                    uploaded_by_user_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(product_id),
                    normalized_type,
                    _as_text(original_name, label="原文件名", limit=255),
                    _as_text(stored_relpath, label="存储路径", required=True, limit=500),
                    _as_text(mimetype, label="MIME", limit=160),
                    max(int(size_bytes or 0), 0),
                    normalized_sha256,
                    normalized_batch_id,
                    sort_order,
                    uploaded_by_user_id,
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            existing = (
                connection.execute(
                    """
                    SELECT id, product_id, asset_type, original_name, stored_relpath,
                           mimetype, size_bytes, sha256, import_batch_id, sort_order,
                           uploaded_by_user_id, created_at
                    FROM product_assets
                    WHERE product_id = ? AND asset_type = ? AND sha256 = ?
                    """,
                    (int(product_id), normalized_type, normalized_sha256),
                ).fetchone()
                if normalized_sha256
                else None
            )
            if existing is None:
                raise
            reused_asset = dict(existing)
            reused_asset["reused"] = True
            return reused_asset
        asset_id = int(cursor.lastrowid)
        connection.execute(
            "UPDATE products SET updated_by_user_id = ?, updated_at = ? WHERE id = ?",
            (uploaded_by_user_id, now, int(product_id)),
        )
        _mark_product_search_pending(connection, int(product_id))
    asset = get_asset(db_path, asset_id)
    if asset is None:
        raise RuntimeError("附件保存后读取失败。")
    asset["reused"] = False
    return asset


def list_assets(db_path: Path, *, product_id: int | None = None) -> list[dict[str, Any]]:
    ensure_store(db_path)
    params: list[object] = []
    where = ""
    if product_id is not None:
        where = "WHERE product_id = ?"
        params.append(int(product_id))
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, product_id, asset_type, original_name, stored_relpath,
                   mimetype, size_bytes, sha256, import_batch_id, sort_order,
                   uploaded_by_user_id, created_at
            FROM product_assets
            {where}
            ORDER BY product_id, asset_type, sort_order, id
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def list_assets_by_product_ids(
    db_path: Path,
    product_ids: Sequence[object],
) -> dict[int, list[dict[str, Any]]]:
    """Read assets for at most 200 products with one SELECT."""

    normalized_ids = _bulk_product_ids(product_ids)
    assets_by_product_id = {product_id: [] for product_id in normalized_ids}
    if not normalized_ids:
        return assets_by_product_id
    placeholders = ",".join("?" for _value in normalized_ids)
    with _connect_readonly(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, product_id, asset_type, original_name, stored_relpath,
                   mimetype, size_bytes, sha256, import_batch_id, sort_order,
                   uploaded_by_user_id, created_at
            FROM product_assets
            WHERE product_id IN ({placeholders})
            ORDER BY product_id, asset_type, sort_order, id
            """,
            normalized_ids,
        ).fetchall()
    for row in rows:
        asset = dict(row)
        assets_by_product_id[int(asset["product_id"])].append(asset)
    return assets_by_product_id


def get_asset(db_path: Path, asset_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, product_id, asset_type, original_name, stored_relpath,
                   mimetype, size_bytes, sha256, import_batch_id, sort_order,
                   uploaded_by_user_id, created_at
            FROM product_assets
            WHERE id = ?
            """,
            (int(asset_id),),
        ).fetchone()
    return _row_to_dict(row)


def delete_asset(db_path: Path, asset_id: int, *, user_id: int | None = None) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, product_id, asset_type, original_name, stored_relpath,
                   mimetype, size_bytes, sha256, import_batch_id, sort_order,
                   uploaded_by_user_id, created_at
            FROM product_assets
            WHERE id = ?
            """,
            (int(asset_id),),
        ).fetchone()
        asset = _row_to_dict(row)
        if asset is None:
            raise ValueError("附件不存在。")
        product_id = int(asset["product_id"])
        connection.execute("DELETE FROM product_assets WHERE id = ?", (int(asset_id),))
        connection.execute(
            "UPDATE products SET updated_by_user_id = ?, updated_at = ? WHERE id = ?",
            (user_id, now, product_id),
        )
        _mark_product_search_pending(connection, product_id)
    return asset


def list_import_batches(db_path: Path, *, limit: int = 20) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, batch_token, batch_kind, source_workbook_name, source_zip_name,
                   inbox_relpath, status, created_by_user_id, created_at, summary_json, log_text
            FROM product_import_batches
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["summary"] = json.loads(str(item.get("summary_json") or "{}"))
        except Exception:
            item["summary"] = {}
        result.append(item)
    return result


def create_import_batch(
    db_path: Path,
    *,
    batch_token: str,
    batch_kind: str = "import",
    source_workbook_name: str = "",
    source_zip_name: str = "",
    inbox_relpath: str = "",
    status: str = "started",
    created_by_user_id: int | None = None,
    summary: dict[str, Any] | None = None,
    log_text: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in PRODUCT_IMPORT_BATCH_STATUSES:
        raise ValueError("导入批次状态无效。")
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO product_import_batches (
                batch_token, batch_kind, source_workbook_name, source_zip_name,
                inbox_relpath, status, created_by_user_id, created_at, summary_json, log_text
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _as_text(batch_token, label="批次编号", required=True, limit=80),
                _as_text(batch_kind, label="批次类型", limit=40),
                _as_text(source_workbook_name, label="Excel 文件名", limit=255),
                _as_text(source_zip_name, label="ZIP 文件名", limit=255),
                _as_text(inbox_relpath, label="原始资料路径", limit=500),
                normalized_status,
                created_by_user_id,
                now,
                json.dumps(summary or {}, ensure_ascii=False),
                str(log_text or ""),
            ),
        )
        batch_id = int(cursor.lastrowid)
    return get_import_batch(db_path, batch_id) or {}


def update_import_batch(
    db_path: Path,
    batch_id: int,
    *,
    status: str,
    summary: dict[str, Any] | None = None,
    log_text: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in PRODUCT_IMPORT_BATCH_STATUSES:
        raise ValueError("导入批次状态无效。")
    with _connect(db_path) as connection:
        existing = connection.execute(
            "SELECT status FROM product_import_batches WHERE id = ?",
            (int(batch_id),),
        ).fetchone()
        if existing is None:
            raise ValueError("导入批次不存在。")
        prior_status = str(existing["status"] or "").strip().lower()
        allowed = PRODUCT_IMPORT_BATCH_TRANSITIONS.get(prior_status, {prior_status})
        if normalized_status not in allowed:
            raise ValueError(f"导入批次不能从 {prior_status or 'unknown'} 变更为 {normalized_status}。")
        connection.execute(
            """
            UPDATE product_import_batches
            SET status = ?, summary_json = ?, log_text = ?
            WHERE id = ?
            """,
            (
                normalized_status,
                json.dumps(summary or {}, ensure_ascii=False),
                str(log_text or ""),
                int(batch_id),
            ),
        )
    return get_import_batch(db_path, int(batch_id)) or {}


def get_import_batch(db_path: Path, batch_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, batch_token, batch_kind, source_workbook_name, source_zip_name,
                   inbox_relpath, status, created_by_user_id, created_at, summary_json, log_text
            FROM product_import_batches
            WHERE id = ?
            """,
            (int(batch_id),),
        ).fetchone()
    item = _row_to_dict(row)
    if item is None:
        return None
    try:
        item["summary"] = json.loads(str(item.get("summary_json") or "{}"))
    except Exception:
        item["summary"] = {}
    return item


def _require_writable_import_batch(
    connection: sqlite3.Connection,
    import_batch_id: int,
) -> sqlite3.Row:
    batch = connection.execute(
        "SELECT id, status, created_at FROM product_import_batches WHERE id = ?",
        (int(import_batch_id),),
    ).fetchone()
    if batch is None:
        raise ValueError("导入批次不存在。")
    status = str(batch["status"] or "").strip().lower()
    if status not in {"started", "processing"}:
        raise ValueError(
            f"导入批次状态 {status or 'unknown'} 不允许继续写入。"
        )
    return batch


def _archive_import_item(
    connection: sqlite3.Connection,
    item: sqlite3.Row | dict[str, Any],
    *,
    reason: str,
) -> None:
    value = dict(item)
    connection.execute(
        """
        INSERT INTO product_import_item_history (
            original_import_item_id, import_batch_id, manifest_id,
            source_item_id, item_kind, product_id, asset_id, action,
            source_sha256, target_snapshot_json, archived_reason, archived_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(value["id"]), int(value["import_batch_id"]),
            str(value.get("manifest_id") or ""), str(value.get("source_item_id") or ""),
            str(value.get("item_kind") or ""), value.get("product_id"), value.get("asset_id"),
            str(value.get("action") or ""), str(value.get("source_sha256") or ""),
            str(value.get("target_snapshot_json") or "{}"), reason, time.time(),
        ),
    )


def _rolled_back_identity_is_recyclable(
    connection: sqlite3.Connection,
    item: sqlite3.Row,
    *,
    expected_sha256: str,
) -> bool:
    batch = connection.execute(
        "SELECT status FROM product_import_batches WHERE id = ?",
        (int(item["import_batch_id"]),),
    ).fetchone()
    if batch is None or str(batch["status"] or "").strip().lower() != "rolled_back":
        return False
    if str(item["source_sha256"] or "") != expected_sha256:
        return False
    if item["product_id"] is not None and connection.execute(
        "SELECT 1 FROM products WHERE id = ?", (int(item["product_id"]),)
    ).fetchone() is not None:
        return False
    if item["asset_id"] is not None and connection.execute(
        "SELECT 1 FROM product_assets WHERE id = ?", (int(item["asset_id"]),)
    ).fetchone() is not None:
        return False
    active_reuse = connection.execute(
        """
        SELECT 1
        FROM product_import_item_reuses r
        JOIN product_import_batches b ON b.id = r.import_batch_id
        WHERE r.import_item_id = ? AND b.status != 'rolled_back'
        LIMIT 1
        """,
        (int(item["id"]),),
    ).fetchone()
    return active_reuse is None


def create_product_for_import(
    db_path: Path,
    *,
    import_batch_id: int,
    manifest_id: str,
    source_item_id: str,
    keycode: str,
    barcode: str = "",
    name_zh: str = "",
    name_en: str = "",
    material: str = "",
    price: str = "",
    lifecycle_status: str | None = None,
    category_id: int | None = None,
    category_source: str = "",
    public_fields: list[str] | None = None,
    source_sha256: str = "",
    user_id: int | None = None,
) -> dict[str, Any]:
    """Atomically create an import-owned product and its provenance row.

    This path is deliberately stricter than :func:`upsert_product`: an existing
    keycode or manifest identity is an error. It never updates or reactivates
    an existing product, and any provenance conflict rolls the product insert
    back in the same transaction.
    """

    ensure_store(db_path)
    normalized_batch_id = int(import_batch_id)
    if normalized_batch_id < 1:
        raise ValueError("导入批次无效。")
    normalized_manifest_id = _as_text(
        manifest_id,
        label="Manifest 编号",
        required=True,
        limit=160,
    )
    normalized_source_item_id = _as_text(
        source_item_id,
        label="来源项目编号",
        required=True,
        limit=240,
    )
    code = _as_text(keycode, label="keycode", required=True, limit=120)
    barcode_text = _as_text(barcode, label="产品条码", limit=120)
    zh = _as_text(name_zh, label="中文品名", limit=240)
    en = _as_text(name_en, label="英文品名", limit=240)
    material_text = _as_text(material, label="材质", limit=240)
    price_text = _as_text(price, label="售价", limit=120)
    status = _writable_lifecycle_status(lifecycle_status)
    normalized_category_id = int(category_id) if category_id not in (None, "") else None
    normalized_category_source = (
        _category_source(category_source) if normalized_category_id is not None else ""
    )
    fields_json = _public_fields_json(public_fields)
    normalized_source_sha256 = _sha256(source_sha256, label="来源 SHA-256")
    now = time.time()

    try:
        with _connect(db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _require_writable_import_batch(connection, normalized_batch_id)
            identity = connection.execute(
                """
                SELECT id, import_batch_id, manifest_id, source_item_id,
                       item_kind, product_id, asset_id, action, source_sha256,
                       target_snapshot_json, created_at
                FROM product_import_items
                WHERE manifest_id = ? AND source_item_id = ? AND item_kind = 'product'
                """,
                (normalized_manifest_id, normalized_source_item_id),
            ).fetchone()
            recycle_identity = identity is not None and _rolled_back_identity_is_recyclable(
                connection,
                identity,
                expected_sha256=normalized_source_sha256,
            )
            if identity is not None and not recycle_identity:
                raise ValueError("同一 Manifest 来源产品已经记录，拒绝重复创建。")
            existing_product = connection.execute(
                "SELECT id, is_active FROM products WHERE keycode = ?",
                (code,),
            ).fetchone()
            if existing_product is not None:
                raise ValueError("这个 keycode 已经存在，导入不会覆盖或重新启用现有产品。")
            if normalized_category_id is not None:
                category = connection.execute(
                    "SELECT id FROM product_categories WHERE id = ? AND is_active = 1",
                    (normalized_category_id,),
                ).fetchone()
                if category is None:
                    raise ValueError("产品品类不存在。")

            cursor = connection.execute(
                """
                INSERT INTO products (
                    keycode, barcode, name_zh, name_en, material, price,
                    lifecycle_status, category_id, category_source, public_token,
                    public_fields_json, is_active, created_by_user_id,
                    updated_by_user_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    code,
                    barcode_text,
                    zh,
                    en,
                    material_text,
                    price_text,
                    status,
                    normalized_category_id,
                    normalized_category_source,
                    _new_public_token(connection),
                    fields_json,
                    user_id,
                    user_id,
                    now,
                    now,
                ),
            )
            product_id = int(cursor.lastrowid)
            _mark_product_search_pending(connection, product_id)
            product_row = connection.execute(
                """
                SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en,
                       p.material, p.price, p.lifecycle_status, p.category_id,
                       p.category_source, c.name AS category_name,
                       p.public_token, p.public_fields_json, p.is_active,
                       p.created_by_user_id, p.updated_by_user_id,
                       p.created_at, p.updated_at
                FROM products p
                LEFT JOIN product_categories c
                  ON c.id = p.category_id AND c.is_active = 1
                WHERE p.id = ?
                """,
                (product_id,),
            ).fetchone()
            if product_row is None:
                raise RuntimeError("导入产品保存后读取失败。")
            target_snapshot = _product_import_snapshot(product_row)
            if recycle_identity:
                assert identity is not None
                _archive_import_item(connection, identity, reason="rolled_back_identity_recycled")
                connection.execute(
                    "DELETE FROM product_import_item_reuses WHERE import_item_id = ?",
                    (int(identity["id"]),),
                )
                connection.execute(
                    """
                    UPDATE product_import_items
                    SET import_batch_id = ?, product_id = ?, asset_id = NULL,
                        action = 'created', source_sha256 = ?,
                        target_snapshot_json = ?, created_at = ?
                    WHERE id = ?
                    """,
                    (
                        normalized_batch_id, product_id, normalized_source_sha256,
                        target_snapshot, now, int(identity["id"]),
                    ),
                )
                import_item_id = int(identity["id"])
            else:
                item_cursor = connection.execute(
                    """
                    INSERT INTO product_import_items (
                        import_batch_id, manifest_id, source_item_id, item_kind,
                        product_id, asset_id, action, source_sha256,
                        target_snapshot_json, created_at
                    )
                    VALUES (?, ?, ?, 'product', ?, NULL, 'created', ?, ?, ?)
                    """,
                    (
                        normalized_batch_id, normalized_manifest_id,
                        normalized_source_item_id, product_id,
                        normalized_source_sha256, target_snapshot, now,
                    ),
                )
                import_item_id = int(item_cursor.lastrowid)
            item_row = connection.execute(
                """
                SELECT id, import_batch_id, manifest_id, source_item_id,
                       item_kind, product_id, asset_id, action, source_sha256,
                       target_snapshot_json, created_at
                FROM product_import_items
                WHERE id = ?
                """,
                (import_item_id,),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ValueError("导入产品与现有 keycode 或 Manifest 来源冲突。") from exc

    product = _product_from_row(product_row)
    if product is None or item_row is None:
        raise RuntimeError("导入产品保存后读取失败。")
    product["created"] = True
    product["reused"] = False
    product["import_item"] = dict(item_row)
    return product


def add_asset_for_import(
    db_path: Path,
    *,
    import_batch_id: int,
    manifest_id: str,
    source_item_id: str,
    product_id: int,
    asset_type: str,
    original_name: str,
    stored_relpath: str,
    sha256: str,
    mimetype: str = "",
    size_bytes: int = 0,
    uploaded_by_user_id: int | None = None,
) -> dict[str, Any]:
    """Atomically create/reuse an asset and record its manifest provenance.

    The caller remains responsible for copying and, on a raised exception or a
    ``reused`` result, removing any unreferenced staged file.
    """

    ensure_store(db_path)
    normalized_batch_id = int(import_batch_id)
    if normalized_batch_id < 1:
        raise ValueError("导入批次无效。")
    normalized_manifest_id = _as_text(
        manifest_id,
        label="Manifest 编号",
        required=True,
        limit=160,
    )
    normalized_source_item_id = _as_text(
        source_item_id,
        label="来源项目编号",
        required=True,
        limit=240,
    )
    normalized_product_id = int(product_id)
    if normalized_product_id < 1:
        raise ValueError("产品编号无效。")
    normalized_type = str(asset_type or "").strip().lower()
    if normalized_type not in {"image", "cad", "model3d", "stp"}:
        raise ValueError("附件类型无效。")
    normalized_original_name = _as_text(original_name, label="原文件名", limit=255)
    normalized_stored_relpath = _as_text(
        stored_relpath,
        label="存储路径",
        required=True,
        limit=500,
    )
    normalized_mimetype = _as_text(mimetype, label="MIME", limit=160)
    normalized_size_bytes = max(int(size_bytes or 0), 0)
    normalized_sha256 = _sha256(sha256, label="附件 SHA-256")
    if not normalized_sha256:
        raise ValueError("导入附件必须提供 SHA-256。")
    now = time.time()

    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        _require_writable_import_batch(connection, normalized_batch_id)
        product = connection.execute(
            "SELECT id FROM products WHERE id = ?",
            (normalized_product_id,),
        ).fetchone()
        if product is None:
            raise ValueError("产品不存在。")

        existing_item = connection.execute(
            """
            SELECT id, import_batch_id, manifest_id, source_item_id,
                   item_kind, product_id, asset_id, action, source_sha256,
                   target_snapshot_json, created_at
            FROM product_import_items
            WHERE manifest_id = ? AND source_item_id = ? AND item_kind = 'asset'
            """,
            (normalized_manifest_id, normalized_source_item_id),
        ).fetchone()
        recycle_identity = existing_item is not None and _rolled_back_identity_is_recyclable(
            connection,
            existing_item,
            expected_sha256=normalized_sha256,
        )
        if existing_item is not None and not recycle_identity:
            item = dict(existing_item)
            if (
                int(item.get("product_id") or 0) != normalized_product_id
                or str(item.get("source_sha256") or "") != normalized_sha256
                or item.get("asset_id") is None
            ):
                raise ValueError("同一 Manifest 来源附件已经映射到其他产品或文件。")
            asset_row = connection.execute(
                """
                SELECT id, product_id, asset_type, original_name, stored_relpath,
                       mimetype, size_bytes, sha256, import_batch_id, sort_order,
                       uploaded_by_user_id, created_at
                FROM product_assets
                WHERE id = ?
                """,
                (int(item["asset_id"]),),
            ).fetchone()
            if asset_row is None:
                raise ValueError("同一 Manifest 来源附件的原记录已不存在。")
            if (
                int(asset_row["product_id"]) != normalized_product_id
                or str(asset_row["asset_type"] or "") != normalized_type
                or str(asset_row["sha256"] or "") != normalized_sha256
            ):
                raise ValueError("同一 Manifest 来源附件的类型或哈希冲突。")
            if int(item["import_batch_id"]) != normalized_batch_id:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO product_import_item_reuses (
                        import_item_id, import_batch_id, created_at
                    )
                    VALUES (?, ?, ?)
                    """,
                    (int(item["id"]), normalized_batch_id, now),
                )
            result = dict(asset_row)
            result["created"] = False
            result["reused"] = True
            result["import_item"] = item
            result["requested_import_batch_id"] = normalized_batch_id
            return result

        asset_row = connection.execute(
            """
            SELECT id, product_id, asset_type, original_name, stored_relpath,
                   mimetype, size_bytes, sha256, import_batch_id, sort_order,
                   uploaded_by_user_id, created_at
            FROM product_assets
            WHERE product_id = ? AND asset_type = ? AND sha256 = ?
            """,
            (normalized_product_id, normalized_type, normalized_sha256),
        ).fetchone()
        reused = asset_row is not None
        if asset_row is None:
            sort_row = connection.execute(
                """
                SELECT COALESCE(MAX(sort_order), 0) + 1 AS next_order
                FROM product_assets
                WHERE product_id = ? AND asset_type = ?
                """,
                (normalized_product_id, normalized_type),
            ).fetchone()
            sort_order = int(sort_row["next_order"] or 1)
            cursor = connection.execute(
                """
                INSERT INTO product_assets (
                    product_id, asset_type, original_name, stored_relpath,
                    mimetype, size_bytes, sha256, import_batch_id, sort_order,
                    uploaded_by_user_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_product_id,
                    normalized_type,
                    normalized_original_name,
                    normalized_stored_relpath,
                    normalized_mimetype,
                    normalized_size_bytes,
                    normalized_sha256,
                    normalized_batch_id,
                    sort_order,
                    uploaded_by_user_id,
                    now,
                ),
            )
            asset_id = int(cursor.lastrowid)
            asset_row = connection.execute(
                """
                SELECT id, product_id, asset_type, original_name, stored_relpath,
                       mimetype, size_bytes, sha256, import_batch_id, sort_order,
                       uploaded_by_user_id, created_at
                FROM product_assets
                WHERE id = ?
                """,
                (asset_id,),
            ).fetchone()
        if asset_row is None:
            raise RuntimeError("导入附件保存后读取失败。")

        action = "reused" if reused else "created"
        target_snapshot = _asset_import_snapshot(asset_row)
        if recycle_identity:
            assert existing_item is not None
            _archive_import_item(connection, existing_item, reason="rolled_back_identity_recycled")
            connection.execute(
                "DELETE FROM product_import_item_reuses WHERE import_item_id = ?",
                (int(existing_item["id"]),),
            )
            connection.execute(
                """
                UPDATE product_import_items
                SET import_batch_id = ?, product_id = ?, asset_id = ?,
                    action = ?, source_sha256 = ?, target_snapshot_json = ?,
                    created_at = ?
                WHERE id = ?
                """,
                (
                    normalized_batch_id, normalized_product_id, int(asset_row["id"]),
                    action, normalized_sha256, target_snapshot, now,
                    int(existing_item["id"]),
                ),
            )
            import_item_id = int(existing_item["id"])
        else:
            item_cursor = connection.execute(
                """
                INSERT INTO product_import_items (
                    import_batch_id, manifest_id, source_item_id, item_kind,
                    product_id, asset_id, action, source_sha256,
                    target_snapshot_json, created_at
                )
                VALUES (?, ?, ?, 'asset', ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_batch_id, normalized_manifest_id,
                    normalized_source_item_id, normalized_product_id,
                    int(asset_row["id"]), action, normalized_sha256,
                    target_snapshot, now,
                ),
            )
            import_item_id = int(item_cursor.lastrowid)
        if not reused:
            connection.execute(
                """
                UPDATE products
                SET updated_by_user_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (uploaded_by_user_id, now, normalized_product_id),
            )
            _mark_product_search_pending(connection, normalized_product_id)
        item_row = connection.execute(
            """
            SELECT id, import_batch_id, manifest_id, source_item_id,
                   item_kind, product_id, asset_id, action, source_sha256,
                   target_snapshot_json, created_at
            FROM product_import_items
            WHERE id = ?
            """,
            (import_item_id,),
        ).fetchone()

    result = dict(asset_row)
    result["created"] = not reused
    result["reused"] = reused
    result["import_item"] = dict(item_row) if item_row is not None else {}
    return result


def record_import_item(
    db_path: Path,
    *,
    import_batch_id: int,
    manifest_id: str,
    source_item_id: str,
    item_kind: str,
    product_id: int,
    asset_id: int | None = None,
    action: str,
    source_sha256: str = "",
) -> dict[str, Any]:
    """Record one immutable manifest identity and its batch provenance.

    Replaying the same manifest item returns its original record.  When that
    replay comes from another batch, a separate reuse reference is retained so
    rolling back the creating batch cannot delete an item still used elsewhere.
    """

    ensure_store(db_path)
    normalized_batch_id = int(import_batch_id)
    if normalized_batch_id < 1:
        raise ValueError("导入批次无效。")
    normalized_manifest_id = _as_text(
        manifest_id,
        label="Manifest 编号",
        required=True,
        limit=160,
    )
    normalized_source_item_id = _as_text(
        source_item_id,
        label="来源项目编号",
        required=True,
        limit=240,
    )
    normalized_kind = str(item_kind or "").strip().lower()
    if normalized_kind not in {"product", "asset"}:
        raise ValueError("导入项目类型只能是 product 或 asset。")
    normalized_action = str(action or "").strip().lower()
    if normalized_action not in {"created", "reused"}:
        raise ValueError("导入项目动作只能是 created 或 reused。")
    normalized_product_id = int(product_id)
    if normalized_product_id < 1:
        raise ValueError("产品编号无效。")
    normalized_asset_id = int(asset_id) if asset_id not in (None, "") else None
    if normalized_kind == "product" and normalized_asset_id is not None:
        raise ValueError("产品导入项目不能指定附件编号。")
    if normalized_kind == "asset" and normalized_asset_id is None:
        raise ValueError("附件导入项目必须指定附件编号。")
    normalized_source_sha256 = _sha256(source_sha256, label="来源 SHA-256")
    now = time.time()

    with _connect(db_path) as connection:
        _require_writable_import_batch(connection, normalized_batch_id)
        product = connection.execute(
            "SELECT id FROM products WHERE id = ?",
            (normalized_product_id,),
        ).fetchone()
        if product is None:
            raise ValueError("产品不存在。")
        if normalized_asset_id is not None:
            asset = connection.execute(
                "SELECT id, product_id FROM product_assets WHERE id = ?",
                (normalized_asset_id,),
            ).fetchone()
            if asset is None:
                raise ValueError("附件不存在。")
            if int(asset["product_id"]) != normalized_product_id:
                raise ValueError("附件不属于指定产品。")

        existing = connection.execute(
            """
            SELECT id, import_batch_id, manifest_id, source_item_id, item_kind,
                   product_id, asset_id, action, source_sha256, created_at
            FROM product_import_items
            WHERE manifest_id = ? AND source_item_id = ? AND item_kind = ?
            """,
            (
                normalized_manifest_id,
                normalized_source_item_id,
                normalized_kind,
            ),
        ).fetchone()
        if existing is not None:
            item = dict(existing)
            same_target = (
                int(item.get("product_id") or 0) == normalized_product_id
                and (
                    int(item.get("asset_id") or 0)
                    == int(normalized_asset_id or 0)
                )
                and str(item.get("source_sha256") or "")
                == normalized_source_sha256
            )
            if not same_target:
                raise ValueError("同一 Manifest 来源项目已经映射到其他产品或附件。")
            if int(item["import_batch_id"]) != normalized_batch_id:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO product_import_item_reuses (
                        import_item_id, import_batch_id, created_at
                    )
                    VALUES (?, ?, ?)
                    """,
                    (int(item["id"]), normalized_batch_id, now),
                )
            item["reused"] = True
            item["requested_import_batch_id"] = normalized_batch_id
            return item

        cursor = connection.execute(
            """
            INSERT INTO product_import_items (
                import_batch_id, manifest_id, source_item_id, item_kind,
                product_id, asset_id, action, source_sha256, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalized_batch_id,
                normalized_manifest_id,
                normalized_source_item_id,
                normalized_kind,
                normalized_product_id,
                normalized_asset_id,
                normalized_action,
                normalized_source_sha256,
                now,
            ),
        )
        item_id = int(cursor.lastrowid)
        row = connection.execute(
            """
            SELECT id, import_batch_id, manifest_id, source_item_id, item_kind,
                   product_id, asset_id, action, source_sha256, created_at
            FROM product_import_items
            WHERE id = ?
            """,
            (item_id,),
        ).fetchone()
    item = dict(row) if row is not None else {}
    if not item:
        raise RuntimeError("导入项目保存后读取失败。")
    item["reused"] = False
    return item


def list_import_items(
    db_path: Path,
    *,
    import_batch_id: int | None = None,
    manifest_id: str = "",
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    normalized_manifest_id = str(manifest_id or "").strip()
    with _connect(db_path) as connection:
        if import_batch_id is not None:
            rows = connection.execute(
                """
                SELECT ii.id, ii.import_batch_id, ii.manifest_id,
                       ii.source_item_id, ii.item_kind, ii.product_id,
                       ii.asset_id, ii.action, ii.source_sha256, ii.created_at,
                       0 AS cross_batch_reuse
                FROM product_import_items ii
                WHERE ii.import_batch_id = ?
                UNION ALL
                SELECT ii.id, r.import_batch_id, ii.manifest_id,
                       ii.source_item_id, ii.item_kind, ii.product_id,
                       ii.asset_id, 'reused' AS action, ii.source_sha256,
                       r.created_at, 1 AS cross_batch_reuse
                FROM product_import_item_reuses r
                JOIN product_import_items ii ON ii.id = r.import_item_id
                WHERE r.import_batch_id = ?
                ORDER BY created_at, id
                """,
                (int(import_batch_id), int(import_batch_id)),
            ).fetchall()
        elif normalized_manifest_id:
            rows = connection.execute(
                """
                SELECT id, import_batch_id, manifest_id, source_item_id,
                       item_kind, product_id, asset_id, action, source_sha256,
                       created_at, 0 AS cross_batch_reuse
                FROM product_import_items
                WHERE manifest_id = ?
                ORDER BY created_at, id
                """,
                (normalized_manifest_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT id, import_batch_id, manifest_id, source_item_id,
                       item_kind, product_id, asset_id, action, source_sha256,
                       created_at, 0 AS cross_batch_reuse
                FROM product_import_items
                ORDER BY created_at, id
                """
            ).fetchall()
    return [dict(row) for row in rows]


def rollback_import_batch(
    db_path: Path,
    batch_id: int,
    *,
    asset_unchanged: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Rollback only records that can still be proven safe to remove.

    Files are intentionally left to the caller.  The returned relative paths
    are the exact files whose database rows were deleted and may be removed
    only after the database transaction commits successfully.
    """

    ensure_store(db_path)
    normalized_batch_id = int(batch_id)
    empty_result = {
        "batch_id": normalized_batch_id,
        "status": "missing",
        "unknown_batch": True,
        "already_rolled_back": False,
        "assets_deleted": 0,
        "products_deleted": 0,
        "assets_preserved": 0,
        "products_preserved": 0,
        "asset_relpaths": [],
    }
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        batch = connection.execute(
            """
            SELECT id, status, created_at, summary_json, log_text
            FROM product_import_batches
            WHERE id = ?
            """,
            (normalized_batch_id,),
        ).fetchone()
        if batch is None:
            return empty_result
        if str(batch["status"] or "") == "rolled_back":
            return {
                **empty_result,
                "status": "rolled_back",
                "unknown_batch": False,
                "already_rolled_back": True,
            }

        items = connection.execute(
            """
            SELECT id, import_batch_id, manifest_id, source_item_id, item_kind,
                   product_id, asset_id, action, source_sha256,
                   target_snapshot_json, created_at
            FROM product_import_items
            WHERE import_batch_id = ?
            ORDER BY id
            """,
            (normalized_batch_id,),
        ).fetchall()
        created_asset_ids = {
            int(item["asset_id"])
            for item in items
            if str(item["item_kind"]) == "asset"
            and str(item["action"]) == "created"
            and item["asset_id"] is not None
        }
        created_product_ids = {
            int(item["product_id"])
            for item in items
            if str(item["item_kind"]) == "product"
            and str(item["action"]) == "created"
            and item["product_id"] is not None
        }

        deleted_asset_paths: list[str] = []
        affected_product_ids: set[int] = set()
        changed_product_ids: set[int] = set()
        batch_created_at = float(batch["created_at"] or 0)
        for product_id in sorted(created_product_ids):
            product_item = next(
                (
                    candidate for candidate in items
                    if candidate["product_id"] is not None
                    and int(candidate["product_id"]) == product_id
                    and str(candidate["item_kind"]) == "product"
                    and str(candidate["action"]) == "created"
                ),
                None,
            )
            product_row = connection.execute(
                """
                SELECT id, keycode, barcode, name_zh, name_en, material, price,
                       lifecycle_status, category_id, category_source,
                       public_fields_json, is_active, created_at
                FROM products WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            external_product_reference = connection.execute(
                """
                SELECT 1
                FROM product_import_items ii
                JOIN product_import_batches b ON b.id = ii.import_batch_id
                WHERE ii.product_id = ? AND ii.import_batch_id != ?
                  AND b.status != 'rolled_back'
                UNION ALL
                SELECT 1
                FROM product_import_item_reuses r
                JOIN product_import_items ii ON ii.id = r.import_item_id
                JOIN product_import_batches b ON b.id = r.import_batch_id
                WHERE ii.product_id = ? AND r.import_batch_id != ?
                  AND b.status != 'rolled_back'
                LIMIT 1
                """,
                (product_id, normalized_batch_id, product_id, normalized_batch_id),
            ).fetchone()
            product_asset_ids = {
                int(row["id"])
                for row in connection.execute(
                    "SELECT id FROM product_assets WHERE product_id = ?",
                    (product_id,),
                ).fetchall()
            }
            if (
                product_row is None
                or product_item is None
                or str(product_item["target_snapshot_json"] or "")
                != _product_import_snapshot(product_row)
                or float(product_row["created_at"] or 0) < batch_created_at
                or external_product_reference is not None
                or bool(product_asset_ids - created_asset_ids)
            ):
                changed_product_ids.add(product_id)
        assets_preserved = 0
        deletable_assets: list[tuple[int, sqlite3.Row]] = []
        for asset_id in sorted(created_asset_ids):
            asset = connection.execute(
                """
                SELECT id, product_id, asset_type, original_name, stored_relpath,
                       mimetype, size_bytes, sha256, import_batch_id, sort_order,
                       uploaded_by_user_id, created_at
                FROM product_assets
                WHERE id = ?
                """,
                (asset_id,),
            ).fetchone()
            if asset is None:
                assets_preserved += 1
                missing_item = next(
                    (
                        candidate for candidate in items
                        if candidate["asset_id"] is not None
                        and int(candidate["asset_id"]) == asset_id
                        and str(candidate["item_kind"]) == "asset"
                        and str(candidate["action"]) == "created"
                    ),
                    None,
                )
                if missing_item is not None and missing_item["product_id"] is not None:
                    changed_product_ids.add(int(missing_item["product_id"]))
                continue
            item = next(
                (
                    candidate for candidate in items
                    if candidate["asset_id"] is not None
                    and int(candidate["asset_id"]) == asset_id
                    and str(candidate["item_kind"]) == "asset"
                    and str(candidate["action"]) == "created"
                ),
                None,
            )
            snapshot_matches = (
                item is not None
                and str(item["target_snapshot_json"] or "") == _asset_import_snapshot(asset)
            )
            file_matches = True
            if asset_unchanged is not None:
                try:
                    file_matches = bool(asset_unchanged(dict(asset)))
                except Exception:
                    file_matches = False
            external_reference = connection.execute(
                """
                SELECT 1
                FROM product_import_items ii
                JOIN product_import_batches b ON b.id = ii.import_batch_id
                WHERE ii.asset_id = ? AND ii.import_batch_id != ?
                  AND b.status != 'rolled_back'
                UNION ALL
                SELECT 1
                FROM product_import_item_reuses r
                JOIN product_import_items ii ON ii.id = r.import_item_id
                JOIN product_import_batches b ON b.id = r.import_batch_id
                WHERE ii.asset_id = ? AND r.import_batch_id != ?
                  AND b.status != 'rolled_back'
                LIMIT 1
                """,
                (asset_id, normalized_batch_id, asset_id, normalized_batch_id),
            ).fetchone()
            if (
                int(asset["import_batch_id"] or 0) != normalized_batch_id
                or external_reference is not None
                or not snapshot_matches
                or not file_matches
            ):
                assets_preserved += 1
                changed_product_ids.add(int(asset["product_id"]))
                continue
            deletable_assets.append((asset_id, asset))

        for asset_id, asset in deletable_assets:
            if int(asset["product_id"]) in changed_product_ids:
                assets_preserved += 1
                continue
            affected_product_ids.add(int(asset["product_id"]))
            deleted_asset_paths.append(str(asset["stored_relpath"] or ""))
            connection.execute("DELETE FROM product_assets WHERE id = ?", (asset_id,))

        products_deleted = 0
        products_preserved = 0
        deleted_product_ids: set[int] = set()
        for product_id in sorted(created_product_ids):
            product = connection.execute(
                """
                SELECT id, keycode, barcode, name_zh, name_en, material, price,
                       lifecycle_status, category_id, category_source,
                       public_fields_json, is_active, created_at
                FROM products WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            if product is None:
                products_preserved += 1
                continue
            item = next(
                (
                    candidate for candidate in items
                    if candidate["product_id"] is not None
                    and int(candidate["product_id"]) == product_id
                    and str(candidate["item_kind"]) == "product"
                    and str(candidate["action"]) == "created"
                ),
                None,
            )
            snapshot_matches = (
                item is not None
                and str(item["target_snapshot_json"] or "") == _product_import_snapshot(product)
            )
            external_reference = connection.execute(
                """
                SELECT 1
                FROM product_import_items ii
                JOIN product_import_batches b ON b.id = ii.import_batch_id
                WHERE ii.product_id = ? AND ii.import_batch_id != ?
                  AND b.status != 'rolled_back'
                UNION ALL
                SELECT 1
                FROM product_import_item_reuses r
                JOIN product_import_items ii ON ii.id = r.import_item_id
                JOIN product_import_batches b ON b.id = r.import_batch_id
                WHERE ii.product_id = ? AND r.import_batch_id != ?
                  AND b.status != 'rolled_back'
                LIMIT 1
                """,
                (product_id, normalized_batch_id, product_id, normalized_batch_id),
            ).fetchone()
            remaining_asset = connection.execute(
                "SELECT 1 FROM product_assets WHERE product_id = ? LIMIT 1",
                (product_id,),
            ).fetchone()
            if (
                float(product["created_at"] or 0) < batch_created_at
                or product_id in changed_product_ids
                or external_reference is not None
                or remaining_asset is not None
                or not snapshot_matches
            ):
                products_preserved += 1
                continue
            connection.execute("DELETE FROM products WHERE id = ?", (product_id,))
            deleted_product_ids.add(product_id)
            products_deleted += 1

        for product_id in sorted(affected_product_ids - deleted_product_ids):
            still_exists = connection.execute(
                "SELECT 1 FROM products WHERE id = ?",
                (product_id,),
            ).fetchone()
            if still_exists is not None:
                _mark_product_search_pending(connection, product_id)

        reuse_rows = connection.execute(
            """
            SELECT ii.id, r.import_batch_id, ii.manifest_id, ii.source_item_id,
                   ii.item_kind, ii.product_id, ii.asset_id, 'reused' AS action,
                   ii.source_sha256, ii.target_snapshot_json, r.created_at
            FROM product_import_item_reuses r
            JOIN product_import_items ii ON ii.id = r.import_item_id
            WHERE r.import_batch_id = ?
            """,
            (normalized_batch_id,),
        ).fetchall()
        for reuse_row in reuse_rows:
            _archive_import_item(connection, reuse_row, reason="reuse_batch_rolled_back")
        connection.execute(
            "DELETE FROM product_import_item_reuses WHERE import_batch_id = ?",
            (normalized_batch_id,),
        )

        remaining_created_assets = connection.execute(
            """
            SELECT COUNT(DISTINCT ii.asset_id) AS total
            FROM product_import_items ii
            JOIN product_assets a ON a.id = ii.asset_id
            WHERE ii.import_batch_id = ? AND ii.item_kind = 'asset'
              AND ii.action = 'created'
            """,
            (normalized_batch_id,),
        ).fetchone()
        remaining_created_products = connection.execute(
            """
            SELECT COUNT(DISTINCT ii.product_id) AS total
            FROM product_import_items ii
            JOIN products p ON p.id = ii.product_id
            WHERE ii.import_batch_id = ? AND ii.item_kind = 'product'
              AND ii.action = 'created'
            """,
            (normalized_batch_id,),
        ).fetchone()
        remaining_total = int(remaining_created_assets["total"] or 0) + int(
            remaining_created_products["total"] or 0
        )
        status = (
            "rolled_back"
            if remaining_total == 0 and assets_preserved == 0 and products_preserved == 0
            else "rollback_partial"
        )
        result = {
            "batch_id": normalized_batch_id,
            "status": status,
            "unknown_batch": False,
            "already_rolled_back": False,
            "assets_deleted": len(deleted_asset_paths),
            "products_deleted": products_deleted,
            "assets_preserved": assets_preserved,
            "products_preserved": products_preserved,
            "asset_relpaths": deleted_asset_paths,
        }
        try:
            summary = json.loads(str(batch["summary_json"] or "{}"))
        except Exception:
            summary = {}
        if not isinstance(summary, dict):
            summary = {}
        summary["rollback"] = {
            key: value for key, value in result.items() if key != "asset_relpaths"
        }
        prior_log = str(batch["log_text"] or "").rstrip()
        rollback_log = (
            f"回滚结果：状态 {status}，删除产品 {products_deleted} 条，"
            f"删除附件记录 {len(deleted_asset_paths)} 条，保留产品 {products_preserved} 条，"
            f"保留附件 {assets_preserved} 条。"
        )
        connection.execute(
            """
            UPDATE product_import_batches
            SET status = ?, summary_json = ?, log_text = ?
            WHERE id = ?
            """,
            (
                status,
                json.dumps(summary, ensure_ascii=False),
                f"{prior_log}\n{rollback_log}".strip(),
                normalized_batch_id,
            ),
        )
    return result


def list_categories(
    db_path: Path,
    *,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    where = "" if include_inactive else "WHERE c.is_active = 1"
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT c.id, c.name, c.aliases_json, c.merged_into_id, c.is_active,
                   c.created_by_user_id, c.updated_by_user_id, c.created_at, c.updated_at,
                   COUNT(CASE WHEN p.is_active = 1 THEN 1 END) AS product_count
            FROM product_categories c
            LEFT JOIN products p ON p.category_id = c.id
            {where}
            GROUP BY c.id
            ORDER BY c.is_active DESC, lower(c.name), c.id
            """
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        category = _category_from_row(row)
        if category is not None:
            category["product_count"] = int(category.get("product_count") or 0)
            result.append(category)
    return result


def get_category(db_path: Path, category_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, name, aliases_json, merged_into_id, is_active,
                   created_by_user_id, updated_by_user_id, created_at, updated_at
            FROM product_categories
            WHERE id = ?
            """,
            (int(category_id),),
        ).fetchone()
    return _category_from_row(row)


def resolve_category(db_path: Path, value: object) -> dict[str, Any] | None:
    ensure_store(db_path)
    needle = str(value or "").strip().casefold()
    if not needle:
        return None
    for category in list_categories(db_path):
        names = [str(category.get("name") or ""), *category.get("aliases", [])]
        if needle in {name.strip().casefold() for name in names if name.strip()}:
            return category
    return None


def create_category(
    db_path: Path,
    *,
    name: str,
    aliases: object = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_name = _as_text(name, label="产品品类", required=True, limit=120)
    normalized_aliases = _normalized_aliases(aliases, exclude=normalized_name)
    proposed = {
        item.casefold() for item in [normalized_name, *normalized_aliases]
    }
    for category in list_categories(db_path):
        occupied = {
            item.strip().casefold()
            for item in [str(category.get("name") or ""), *category.get("aliases", [])]
            if item.strip()
        }
        if proposed & occupied:
            raise ValueError("这个产品品类或别名已经存在。")
    now = time.time()
    try:
        with _connect(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO product_categories (
                    name, aliases_json, is_active, created_by_user_id,
                    updated_by_user_id, created_at, updated_at
                )
                VALUES (?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    normalized_name,
                    json.dumps(normalized_aliases, ensure_ascii=False),
                    user_id,
                    user_id,
                    now,
                    now,
                ),
            )
            category_id = int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个产品品类已经存在。") from exc
    category = get_category(db_path, category_id)
    if category is None:
        raise RuntimeError("产品品类保存后读取失败。")
    return category


def update_category(
    db_path: Path,
    category_id: int,
    *,
    name: str,
    aliases: object = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    existing = get_category(db_path, int(category_id))
    if existing is None or not existing.get("is_active"):
        raise ValueError("产品品类不存在。")
    normalized_name = _as_text(name, label="产品品类", required=True, limit=120)
    normalized_aliases = _normalized_aliases(aliases, exclude=normalized_name)
    for category in list_categories(db_path):
        if int(category["id"]) == int(category_id):
            continue
        occupied = [str(category.get("name") or ""), *category.get("aliases", [])]
        proposed = [normalized_name, *normalized_aliases]
        if {item.casefold() for item in occupied} & {item.casefold() for item in proposed}:
            raise ValueError("产品品类名称或别名与现有品类冲突。")
    now = time.time()
    try:
        with _connect(db_path) as connection:
            connection.execute(
                """
                UPDATE product_categories
                SET name = ?, aliases_json = ?, updated_by_user_id = ?, updated_at = ?
                WHERE id = ? AND is_active = 1
                """,
                (
                    normalized_name,
                    json.dumps(normalized_aliases, ensure_ascii=False),
                    user_id,
                    now,
                    int(category_id),
                ),
            )
            connection.execute(
                """
                UPDATE product_search_profiles
                SET index_status = 'pending', error_message = ''
                WHERE product_id IN (SELECT id FROM products WHERE category_id = ?)
                """,
                (int(category_id),),
            )
            _mark_candidate_category_search_pending(
                connection,
                category_id=int(category_id),
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个产品品类已经存在。") from exc
    category = get_category(db_path, int(category_id))
    if category is None:
        raise RuntimeError("产品品类更新后读取失败。")
    return category


def merge_category(
    db_path: Path,
    source_category_id: int,
    target_category_id: int,
    *,
    user_id: int | None = None,
) -> dict[str, Any]:
    if int(source_category_id) == int(target_category_id):
        raise ValueError("不能把产品品类合并到自身。")
    source = get_category(db_path, int(source_category_id))
    target = get_category(db_path, int(target_category_id))
    if source is None or target is None or not source.get("is_active") or not target.get("is_active"):
        raise ValueError("待合并的产品品类不存在。")
    merged_aliases = _normalized_aliases(
        [
            *target.get("aliases", []),
            source.get("name", ""),
            *source.get("aliases", []),
        ],
        exclude=str(target.get("name") or ""),
    )
    proposed = {
        item.casefold()
        for item in [str(target.get("name") or ""), *merged_aliases]
    }
    for category in list_categories(db_path):
        if int(category["id"]) in {int(source_category_id), int(target_category_id)}:
            continue
        occupied = {
            item.strip().casefold()
            for item in [str(category.get("name") or ""), *category.get("aliases", [])]
            if item.strip()
        }
        if proposed & occupied:
            raise ValueError("合并后的产品品类名称或别名与现有品类冲突。")
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE products
            SET category_id = ?, updated_by_user_id = ?, updated_at = ?
            WHERE category_id = ?
            """,
            (int(target_category_id), user_id, now, int(source_category_id)),
        )
        if _candidate_pool_tables_available(connection):
            connection.execute(
                """
                UPDATE candidate_items
                SET category_id = ?, updated_by_user_id = ?, updated_at = ?
                WHERE category_id = ?
                """,
                (int(target_category_id), user_id, now, int(source_category_id)),
            )
        connection.execute(
            """
            UPDATE product_categories
            SET aliases_json = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                json.dumps(merged_aliases, ensure_ascii=False),
                user_id,
                now,
                int(target_category_id),
            ),
        )
        connection.execute(
            """
            UPDATE product_categories
            SET is_active = 0, merged_into_id = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (int(target_category_id), user_id, now, int(source_category_id)),
        )
        connection.execute(
            """
            UPDATE product_search_profiles
            SET index_status = 'pending', error_message = ''
            WHERE product_id IN (SELECT id FROM products WHERE category_id = ?)
            """,
            (int(target_category_id),),
        )
        _mark_candidate_category_search_pending(
            connection,
            category_id=int(target_category_id),
        )
    merged = get_category(db_path, int(target_category_id))
    if merged is None:
        raise RuntimeError("产品品类合并后读取失败。")
    return merged


def set_product_category(
    db_path: Path,
    product_id: int,
    *,
    category_id: int | None,
    source: str = "manual",
    user_id: int | None = None,
    preserve_manual: bool = False,
) -> dict[str, Any]:
    ensure_store(db_path)
    product = get_product(db_path, int(product_id))
    if product is None:
        raise ValueError("产品不存在。")
    normalized_category_id = int(category_id) if category_id not in (None, "") else None
    normalized_source = _category_source(source) if normalized_category_id is not None else ""
    if preserve_manual and str(product.get("category_source") or "") == "manual":
        return product
    if normalized_category_id is not None:
        category = get_category(db_path, normalized_category_id)
        if category is None or not category.get("is_active"):
            raise ValueError("产品品类不存在。")
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE products
            SET category_id = ?, category_source = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (normalized_category_id, normalized_source, user_id, now, int(product_id)),
        )
        _mark_product_search_pending(connection, int(product_id))
    updated = get_product(db_path, int(product_id))
    if updated is None:
        raise RuntimeError("产品品类保存后读取失败。")
    return updated


def list_editor_permissions(db_path: Path) -> dict[int, dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT user_id, can_edit, updated_by_user_id, updated_at
            FROM product_library_editors
            """
        ).fetchall()
    result = {}
    for row in rows:
        item = dict(row)
        item["can_edit"] = bool(item.get("can_edit"))
        result[int(item["user_id"])] = item
    return result


def set_editor_permission(
    db_path: Path,
    *,
    user_id: int,
    can_edit: bool,
    updated_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO product_library_editors (user_id, can_edit, updated_by_user_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                can_edit = excluded.can_edit,
                updated_by_user_id = excluded.updated_by_user_id,
                updated_at = excluded.updated_at
            """,
            (int(user_id), 1 if can_edit else 0, updated_by_user_id, now),
        )
        row = connection.execute(
            """
            SELECT user_id, can_edit, updated_by_user_id, updated_at
            FROM product_library_editors
            WHERE user_id = ?
            """,
            (int(user_id),),
        ).fetchone()
    item = _row_to_dict(row)
    if item is None:
        raise RuntimeError("授权保存后读取失败。")
    item["can_edit"] = bool(item.get("can_edit"))
    return item
