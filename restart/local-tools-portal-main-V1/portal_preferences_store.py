from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    return connection


def ensure_store(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS user_tool_preferences (
                user_id INTEGER NOT NULL,
                catalog_key TEXT NOT NULL,
                is_favorite INTEGER NOT NULL DEFAULT 0,
                pinned_order INTEGER,
                updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, catalog_key)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tool_catalog_overrides (
                catalog_key TEXT PRIMARY KEY,
                display_name TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                department_id TEXT NOT NULL DEFAULT '',
                subsection_id TEXT NOT NULL DEFAULT '',
                is_hidden INTEGER NOT NULL DEFAULT 0,
                is_featured INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER,
                updated_by_user_id INTEGER,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS feature_access_permissions (
                feature_key TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                can_access INTEGER NOT NULL DEFAULT 0,
                updated_by_user_id INTEGER,
                updated_at REAL NOT NULL,
                PRIMARY KEY (feature_key, user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_user_tool_preferences_user
            ON user_tool_preferences(user_id, is_favorite, pinned_order)
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_tool_catalog_overrides_flags
            ON tool_catalog_overrides(is_hidden, is_featured, sort_order)
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_feature_access_permissions_user
            ON feature_access_permissions(user_id, can_access)
            """
        )
    return db_path


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    item = dict(row)
    for key in ("is_favorite", "is_hidden", "is_featured", "can_access"):
        if key in item:
            item[key] = bool(item[key])
    if "is_favorite" in item:
        item["is_pinned"] = bool(item["is_favorite"])
    return item


def list_user_tool_preferences(db_path: Path, user_id: int) -> dict[str, dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT user_id, catalog_key, is_favorite, pinned_order, updated_at
            FROM user_tool_preferences
            WHERE user_id = ?
            """,
            (int(user_id),),
        ).fetchall()
    return {
        str(row["catalog_key"]): dict(_row_to_dict(row) or {})
        for row in rows
    }


def _next_pinned_order(connection: sqlite3.Connection, user_id: int) -> int:
    row = connection.execute(
        """
        SELECT COALESCE(MAX(pinned_order), 0) + 1 AS next_order
        FROM user_tool_preferences
        WHERE user_id = ? AND is_favorite = 1
        """,
        (int(user_id),),
    ).fetchone()
    return int((row or {})["next_order"] or 1)


def set_tool_pinned(
    db_path: Path,
    *,
    user_id: int,
    catalog_key: str,
    is_pinned: bool,
) -> dict[str, Any]:
    ensure_store(db_path)
    key = str(catalog_key or "").strip()
    if not key:
        raise ValueError("工具目录键不能为空。")

    now = time.time()
    with _connect(db_path) as connection:
        pinned_order = None
        if is_pinned:
            current = connection.execute(
                """
                SELECT pinned_order
                FROM user_tool_preferences
                WHERE user_id = ? AND catalog_key = ?
                """,
                (int(user_id), key),
            ).fetchone()
            if current is not None and current["pinned_order"] is not None:
                pinned_order = int(current["pinned_order"])
            else:
                pinned_order = _next_pinned_order(connection, int(user_id))

        connection.execute(
            """
            INSERT INTO user_tool_preferences (
                user_id, catalog_key, is_favorite, pinned_order, updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, catalog_key) DO UPDATE SET
                is_favorite = excluded.is_favorite,
                pinned_order = excluded.pinned_order,
                updated_at = excluded.updated_at
            """,
            (int(user_id), key, 1 if is_pinned else 0, pinned_order, now),
        )
        row = connection.execute(
            """
            SELECT user_id, catalog_key, is_favorite, pinned_order, updated_at
            FROM user_tool_preferences
            WHERE user_id = ? AND catalog_key = ?
            """,
            (int(user_id), key),
        ).fetchone()
    result = _row_to_dict(row)
    if result is None:
        raise RuntimeError("置顶偏好保存后读取失败。")
    return result


def set_tool_favorite(
    db_path: Path,
    *,
    user_id: int,
    catalog_key: str,
    is_favorite: bool,
) -> dict[str, Any]:
    return set_tool_pinned(
        db_path,
        user_id=user_id,
        catalog_key=catalog_key,
        is_pinned=is_favorite,
    )


def list_tool_catalog_overrides(db_path: Path) -> dict[str, dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT catalog_key, display_name, summary, department_id, subsection_id,
                   is_hidden, is_featured, sort_order, updated_by_user_id, updated_at
            FROM tool_catalog_overrides
            """
        ).fetchall()
    return {
        str(row["catalog_key"]): dict(_row_to_dict(row) or {})
        for row in rows
    }


def upsert_tool_catalog_override(
    db_path: Path,
    *,
    catalog_key: str,
    display_name: str = "",
    summary: str = "",
    department_id: str = "",
    subsection_id: str = "",
    is_hidden: bool = False,
    is_featured: bool = False,
    sort_order: int | None = None,
    updated_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    key = str(catalog_key or "").strip()
    if not key:
        raise ValueError("工具目录键不能为空。")

    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO tool_catalog_overrides (
                catalog_key, display_name, summary, department_id, subsection_id,
                is_hidden, is_featured, sort_order, updated_by_user_id, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(catalog_key) DO UPDATE SET
                display_name = excluded.display_name,
                summary = excluded.summary,
                department_id = excluded.department_id,
                subsection_id = excluded.subsection_id,
                is_hidden = excluded.is_hidden,
                is_featured = excluded.is_featured,
                sort_order = excluded.sort_order,
                updated_by_user_id = excluded.updated_by_user_id,
                updated_at = excluded.updated_at
            """,
            (
                key,
                str(display_name or "").strip(),
                str(summary or "").strip(),
                str(department_id or "").strip().lower(),
                str(subsection_id or "").strip().lower(),
                1 if is_hidden else 0,
                1 if is_featured else 0,
                sort_order if sort_order is None else int(sort_order),
                updated_by_user_id if updated_by_user_id is None else int(updated_by_user_id),
                now,
            ),
        )
        row = connection.execute(
            """
            SELECT catalog_key, display_name, summary, department_id, subsection_id,
                   is_hidden, is_featured, sort_order, updated_by_user_id, updated_at
            FROM tool_catalog_overrides
            WHERE catalog_key = ?
            """,
            (key,),
        ).fetchone()
    result = _row_to_dict(row)
    if result is None:
        raise RuntimeError("工具治理配置保存后读取失败。")
    return result


def list_feature_access_permissions(
    db_path: Path,
    feature_keys: list[str] | tuple[str, ...] | None = None,
) -> dict[str, dict[int, dict[str, Any]]]:
    ensure_store(db_path)
    keys = [str(key or "").strip() for key in (feature_keys or []) if str(key or "").strip()]
    with _connect(db_path) as connection:
        if keys:
            placeholders = ", ".join("?" for _ in keys)
            rows = connection.execute(
                f"""
                SELECT feature_key, user_id, can_access, updated_by_user_id, updated_at
                FROM feature_access_permissions
                WHERE feature_key IN ({placeholders})
                """,
                tuple(keys),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT feature_key, user_id, can_access, updated_by_user_id, updated_at
                FROM feature_access_permissions
                """
            ).fetchall()

    result: dict[str, dict[int, dict[str, Any]]] = {}
    for row in rows:
        item = _row_to_dict(row) or {}
        feature_key = str(item.get("feature_key") or "").strip()
        if not feature_key:
            continue
        result.setdefault(feature_key, {})[int(item["user_id"])] = item
    return result


def set_feature_access_permission(
    db_path: Path,
    *,
    feature_key: str,
    user_id: int,
    can_access: bool,
    updated_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    key = str(feature_key or "").strip()
    if not key:
        raise ValueError("功能授权键不能为空。")

    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO feature_access_permissions (
                feature_key, user_id, can_access, updated_by_user_id, updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(feature_key, user_id) DO UPDATE SET
                can_access = excluded.can_access,
                updated_by_user_id = excluded.updated_by_user_id,
                updated_at = excluded.updated_at
            """,
            (key, int(user_id), 1 if can_access else 0, updated_by_user_id, now),
        )
        row = connection.execute(
            """
            SELECT feature_key, user_id, can_access, updated_by_user_id, updated_at
            FROM feature_access_permissions
            WHERE feature_key = ? AND user_id = ?
            """,
            (key, int(user_id)),
        ).fetchone()
    result = _row_to_dict(row)
    if result is None:
        raise RuntimeError("功能授权保存后读取失败。")
    return result
