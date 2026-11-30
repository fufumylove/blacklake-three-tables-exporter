from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _as_text(value: object, *, label: str, required: bool = False, limit: int = 240) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{label}不能为空。")
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符。")
    return text


def _json_dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_loads(value: object, fallback: object) -> object:
    try:
        payload = json.loads(str(value or ""))
    except Exception:
        return fallback
    return payload


def _category_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row_to_dict(row)
    if item is None:
        return None
    item["required"] = bool(item.get("required"))
    item["is_core"] = bool(item.get("is_core"))
    item["is_active"] = bool(item.get("is_active"))
    return item


def _prompt_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row_to_dict(row)
    if item is None:
        return None
    item["is_active"] = bool(item.get("is_active"))
    item["tags"] = _json_loads(item.get("tags_json"), [])
    if not isinstance(item["tags"], list):
        item["tags"] = []
    return item


def _generation_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row_to_dict(row)
    if item is None:
        return None
    item["used_ai"] = bool(item.get("used_ai"))
    item["is_favorite"] = bool(item.get("is_favorite"))
    item["selected_prompts"] = _json_loads(item.get("selected_prompts_json"), [])
    item["reference_products"] = _json_loads(item.get("reference_products_json"), [])
    if not isinstance(item["selected_prompts"], list):
        item["selected_prompts"] = []
    if not isinstance(item["reference_products"], list):
        item["reference_products"] = []
    return item


def ensure_store(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS brainstorm_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_key TEXT NOT NULL COLLATE NOCASE UNIQUE,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                pick_count INTEGER NOT NULL DEFAULT 1,
                required INTEGER NOT NULL DEFAULT 0,
                is_core INTEGER NOT NULL DEFAULT 0,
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
            CREATE TABLE IF NOT EXISTS brainstorm_prompts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL REFERENCES brainstorm_categories(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                source TEXT NOT NULL DEFAULT 'manual',
                weight REAL NOT NULL DEFAULT 1,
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
            CREATE TABLE IF NOT EXISTS brainstorm_generations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL DEFAULT '',
                definition_text TEXT NOT NULL,
                local_draft_text TEXT NOT NULL DEFAULT '',
                ai_polished_text TEXT NOT NULL DEFAULT '',
                selected_prompts_json TEXT NOT NULL DEFAULT '[]',
                reference_products_json TEXT NOT NULL DEFAULT '[]',
                style TEXT NOT NULL DEFAULT '',
                used_ai INTEGER NOT NULL DEFAULT 0,
                ai_provider TEXT NOT NULL DEFAULT '',
                ai_model TEXT NOT NULL DEFAULT '',
                ai_status TEXT NOT NULL DEFAULT '',
                ai_error TEXT NOT NULL DEFAULT '',
                is_favorite INTEGER NOT NULL DEFAULT 0,
                created_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_brainstorm_categories_order ON brainstorm_categories(is_active, sort_order, id)")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_brainstorm_prompts_unique ON brainstorm_prompts(category_id, text)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_brainstorm_prompts_category ON brainstorm_prompts(category_id, is_active, weight DESC, id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_brainstorm_generations_created ON brainstorm_generations(created_at DESC, id DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_brainstorm_generations_favorite ON brainstorm_generations(is_favorite, created_at DESC)")
    return db_path


def upsert_category(
    db_path: Path,
    *,
    category_key: str,
    name: str,
    description: str = "",
    sort_order: int = 0,
    pick_count: int = 1,
    required: bool = False,
    is_core: bool = False,
    is_active: bool = True,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    key = _as_text(category_key, label="大类标识", required=True, limit=80)
    label = _as_text(name, label="大类名称", required=True, limit=80)
    desc = _as_text(description, label="大类说明", limit=500)
    now = time.time()
    with _connect(db_path) as connection:
        row = connection.execute("SELECT id FROM brainstorm_categories WHERE category_key = ?", (key,)).fetchone()
        if row is None:
            cursor = connection.execute(
                """
                INSERT INTO brainstorm_categories (
                    category_key, name, description, sort_order, pick_count, required, is_core, is_active,
                    created_by_user_id, updated_by_user_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    label,
                    desc,
                    int(sort_order),
                    max(int(pick_count or 1), 1),
                    1 if required else 0,
                    1 if is_core else 0,
                    1 if is_active else 0,
                    user_id,
                    user_id,
                    now,
                    now,
                ),
            )
            category_id = int(cursor.lastrowid)
        else:
            category_id = int(row["id"])
            connection.execute(
                """
                UPDATE brainstorm_categories
                SET name = ?, description = ?, sort_order = ?, pick_count = ?, required = ?, is_core = ?,
                    is_active = ?, updated_by_user_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    label,
                    desc,
                    int(sort_order),
                    max(int(pick_count or 1), 1),
                    1 if required else 0,
                    1 if is_core else 0,
                    1 if is_active else 0,
                    user_id,
                    now,
                    category_id,
                ),
            )
    category = get_category(db_path, category_id)
    if category is None:
        raise RuntimeError("大类保存后读取失败。")
    return category


def update_category(
    db_path: Path,
    category_id: int,
    *,
    name: str,
    description: str = "",
    sort_order: int = 0,
    pick_count: int = 1,
    required: bool = False,
    is_core: bool = False,
    is_active: bool = True,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE brainstorm_categories
            SET name = ?, description = ?, sort_order = ?, pick_count = ?, required = ?, is_core = ?,
                is_active = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                _as_text(name, label="大类名称", required=True, limit=80),
                _as_text(description, label="大类说明", limit=500),
                int(sort_order),
                max(int(pick_count or 1), 1),
                1 if required else 0,
                1 if is_core else 0,
                1 if is_active else 0,
                user_id,
                now,
                int(category_id),
            ),
        )
    category = get_category(db_path, int(category_id))
    if category is None:
        raise ValueError("大类不存在。")
    return category


def get_category(db_path: Path, category_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, category_key, name, description, sort_order, pick_count, required, is_core, is_active,
                   created_by_user_id, updated_by_user_id, created_at, updated_at
            FROM brainstorm_categories
            WHERE id = ?
            """,
            (int(category_id),),
        ).fetchone()
    return _category_from_row(row)


def list_categories(db_path: Path, *, include_inactive: bool = False) -> list[dict[str, Any]]:
    ensure_store(db_path)
    where = "" if include_inactive else "WHERE is_active = 1"
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, category_key, name, description, sort_order, pick_count, required, is_core, is_active,
                   created_by_user_id, updated_by_user_id, created_at, updated_at
            FROM brainstorm_categories
            {where}
            ORDER BY sort_order, id
            """
        ).fetchall()
    return [item for row in rows if (item := _category_from_row(row)) is not None]


def upsert_prompt(
    db_path: Path,
    *,
    category_id: int,
    text: str,
    detail: str = "",
    tags: list[str] | None = None,
    source: str = "manual",
    weight: float = 1,
    is_active: bool = True,
    user_id: int | None = None,
) -> tuple[dict[str, Any], bool]:
    ensure_store(db_path)
    normalized_text = _as_text(text, label="提示词", required=True, limit=160)
    normalized_detail = _as_text(detail, label="提示词说明", limit=500)
    normalized_source = _as_text(source, label="来源", limit=80) or "manual"
    tag_values = [str(tag or "").strip()[:80] for tag in (tags or []) if str(tag or "").strip()]
    now = time.time()
    try:
        normalized_weight = float(weight or 1)
    except Exception:
        normalized_weight = 1.0
    normalized_weight = max(normalized_weight, 0.1)
    with _connect(db_path) as connection:
        category_row = connection.execute("SELECT id FROM brainstorm_categories WHERE id = ?", (int(category_id),)).fetchone()
        if category_row is None:
            raise ValueError("大类不存在。")
        row = connection.execute(
            "SELECT id FROM brainstorm_prompts WHERE category_id = ? AND text = ?",
            (int(category_id), normalized_text),
        ).fetchone()
        if row is None:
            cursor = connection.execute(
                """
                INSERT INTO brainstorm_prompts (
                    category_id, text, detail, tags_json, source, weight, is_active,
                    created_by_user_id, updated_by_user_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(category_id),
                    normalized_text,
                    normalized_detail,
                    _json_dumps(tag_values),
                    normalized_source,
                    normalized_weight,
                    1 if is_active else 0,
                    user_id,
                    user_id,
                    now,
                    now,
                ),
            )
            prompt_id = int(cursor.lastrowid)
            created = True
        else:
            prompt_id = int(row["id"])
            connection.execute(
                """
                UPDATE brainstorm_prompts
                SET detail = ?, tags_json = ?, source = ?, weight = ?, is_active = ?,
                    updated_by_user_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    normalized_detail,
                    _json_dumps(tag_values),
                    normalized_source,
                    normalized_weight,
                    1 if is_active else 0,
                    user_id,
                    now,
                    prompt_id,
                ),
            )
            created = False
    prompt = get_prompt(db_path, prompt_id)
    if prompt is None:
        raise RuntimeError("提示词保存后读取失败。")
    return prompt, created


def update_prompt(
    db_path: Path,
    prompt_id: int,
    *,
    text: str,
    detail: str = "",
    weight: float = 1,
    is_active: bool = True,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    try:
        normalized_weight = float(weight or 1)
    except Exception:
        normalized_weight = 1.0
    normalized_weight = max(normalized_weight, 0.1)
    now = time.time()
    try:
        with _connect(db_path) as connection:
            connection.execute(
                """
                UPDATE brainstorm_prompts
                SET text = ?, detail = ?, weight = ?, is_active = ?, updated_by_user_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    _as_text(text, label="提示词", required=True, limit=160),
                    _as_text(detail, label="提示词说明", limit=500),
                    normalized_weight,
                    1 if is_active else 0,
                    user_id,
                    now,
                    int(prompt_id),
                ),
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个大类下已经有同名提示词。") from exc
    prompt = get_prompt(db_path, int(prompt_id))
    if prompt is None:
        raise ValueError("提示词不存在。")
    return prompt


def set_prompt_active(db_path: Path, prompt_id: int, *, is_active: bool, user_id: int | None = None) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE brainstorm_prompts
            SET is_active = ?, updated_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (1 if is_active else 0, user_id, now, int(prompt_id)),
        )
    prompt = get_prompt(db_path, int(prompt_id))
    if prompt is None:
        raise ValueError("提示词不存在。")
    return prompt


def get_prompt(db_path: Path, prompt_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT p.id, p.category_id, c.category_key, c.name AS category_name,
                   p.text, p.detail, p.tags_json, p.source, p.weight, p.is_active,
                   p.created_by_user_id, p.updated_by_user_id, p.created_at, p.updated_at
            FROM brainstorm_prompts p
            JOIN brainstorm_categories c ON c.id = p.category_id
            WHERE p.id = ?
            """,
            (int(prompt_id),),
        ).fetchone()
    return _prompt_from_row(row)


def list_prompts(
    db_path: Path,
    *,
    category_id: int | None = None,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    where = []
    params: list[object] = []
    if category_id is not None:
        where.append("p.category_id = ?")
        params.append(int(category_id))
    if not include_inactive:
        where.append("p.is_active = 1")
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT p.id, p.category_id, c.category_key, c.name AS category_name,
                   p.text, p.detail, p.tags_json, p.source, p.weight, p.is_active,
                   p.created_by_user_id, p.updated_by_user_id, p.created_at, p.updated_at
            FROM brainstorm_prompts p
            JOIN brainstorm_categories c ON c.id = p.category_id
            {where_sql}
            ORDER BY c.sort_order, p.is_active DESC, p.weight DESC, p.id
            """,
            params,
        ).fetchall()
    return [item for row in rows if (item := _prompt_from_row(row)) is not None]


def create_generation(
    db_path: Path,
    *,
    title: str,
    definition_text: str,
    local_draft_text: str = "",
    ai_polished_text: str = "",
    selected_prompts: list[dict[str, Any]] | None = None,
    reference_products: list[dict[str, Any]] | None = None,
    style: str = "",
    used_ai: bool = False,
    ai_provider: str = "",
    ai_model: str = "",
    ai_status: str = "",
    ai_error: str = "",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    final_text = str(definition_text or "").strip()
    if not final_text:
        raise ValueError("生成内容不能为空。")
    now = time.time()
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO brainstorm_generations (
                title, definition_text, local_draft_text, ai_polished_text,
                selected_prompts_json, reference_products_json, style, used_ai,
                ai_provider, ai_model, ai_status, ai_error, is_favorite,
                created_by_user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                _as_text(title, label="标题", limit=160),
                final_text,
                str(local_draft_text or "").strip(),
                str(ai_polished_text or "").strip(),
                _json_dumps(selected_prompts or []),
                _json_dumps(reference_products or []),
                _as_text(style, label="生成风格", limit=80),
                1 if used_ai else 0,
                _as_text(ai_provider, label="AI 服务", limit=80),
                _as_text(ai_model, label="AI 模型", limit=120),
                _as_text(ai_status, label="AI 状态", limit=80),
                _as_text(ai_error, label="AI 错误", limit=500),
                created_by_user_id,
                now,
            ),
        )
        generation_id = int(cursor.lastrowid)
    generation = get_generation(db_path, generation_id)
    if generation is None:
        raise RuntimeError("生成记录保存后读取失败。")
    return generation


def get_generation(db_path: Path, generation_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, title, definition_text, local_draft_text, ai_polished_text,
                   selected_prompts_json, reference_products_json, style, used_ai,
                   ai_provider, ai_model, ai_status, ai_error, is_favorite,
                   created_by_user_id, created_at
            FROM brainstorm_generations
            WHERE id = ?
            """,
            (int(generation_id),),
        ).fetchone()
    return _generation_from_row(row)


def list_generations(
    db_path: Path,
    *,
    limit: int = 30,
    favorites_only: bool = False,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    where = "WHERE is_favorite = 1" if favorites_only else ""
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, title, definition_text, local_draft_text, ai_polished_text,
                   selected_prompts_json, reference_products_json, style, used_ai,
                   ai_provider, ai_model, ai_status, ai_error, is_favorite,
                   created_by_user_id, created_at
            FROM brainstorm_generations
            {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    return [item for row in rows if (item := _generation_from_row(row)) is not None]


def set_generation_favorite(
    db_path: Path,
    generation_id: int,
    *,
    is_favorite: bool,
) -> dict[str, Any]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        connection.execute(
            "UPDATE brainstorm_generations SET is_favorite = ? WHERE id = ?",
            (1 if is_favorite else 0, int(generation_id)),
        )
    generation = get_generation(db_path, int(generation_id))
    if generation is None:
        raise ValueError("生成记录不存在。")
    return generation


def store_stats(db_path: Path) -> dict[str, int]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        category_row = connection.execute("SELECT COUNT(*) AS total FROM brainstorm_categories WHERE is_active = 1").fetchone()
        prompt_row = connection.execute("SELECT COUNT(*) AS total FROM brainstorm_prompts WHERE is_active = 1").fetchone()
        generation_row = connection.execute("SELECT COUNT(*) AS total FROM brainstorm_generations").fetchone()
        favorite_row = connection.execute("SELECT COUNT(*) AS total FROM brainstorm_generations WHERE is_favorite = 1").fetchone()
    return {
        "category_total": int(category_row["total"] if category_row is not None else 0),
        "prompt_total": int(prompt_row["total"] if prompt_row is not None else 0),
        "generation_total": int(generation_row["total"] if generation_row is not None else 0),
        "favorite_total": int(favorite_row["total"] if favorite_row is not None else 0),
    }
