from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from portal_tools.run_events import ERROR_CATEGORIES, safe_error_text


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    return connection


def ensure_store(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS upload_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                username TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                department_id TEXT NOT NULL DEFAULT '',
                route TEXT NOT NULL DEFAULT '',
                tool_key TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                source_kind TEXT NOT NULL DEFAULT '',
                field_name TEXT NOT NULL DEFAULT '',
                original_name TEXT NOT NULL DEFAULT '',
                stored_name TEXT NOT NULL DEFAULT '',
                archive_relpath TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tool_run_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                username TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                department_id TEXT NOT NULL DEFAULT '',
                route TEXT NOT NULL DEFAULT '',
                tool_key TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                source_kind TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                duration_ms INTEGER NOT NULL DEFAULT 0,
                upload_count INTEGER NOT NULL DEFAULT 0,
                output_count INTEGER NOT NULL DEFAULT 0,
                output_names_json TEXT NOT NULL DEFAULT '[]',
                error_message TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                username TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                department_id TEXT NOT NULL DEFAULT '',
                channel TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                provider_ready INTEGER NOT NULL DEFAULT 0,
                prompt_text TEXT NOT NULL DEFAULT '',
                answer_text TEXT NOT NULL DEFAULT '',
                response_id TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS generated_file_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                username TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                department_id TEXT NOT NULL DEFAULT '',
                route TEXT NOT NULL DEFAULT '',
                tool_key TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                source_kind TEXT NOT NULL DEFAULT '',
                output_name TEXT NOT NULL DEFAULT '',
                stored_name TEXT NOT NULL DEFAULT '',
                archive_relpath TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                mimetype TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_upload_events_created_at ON upload_events(created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_upload_events_user_id ON upload_events(user_id, created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tool_run_events_created_at ON tool_run_events(created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tool_run_events_user_id ON tool_run_events(user_id, created_at DESC)"
        )
        # Additive migration: old rows retain unknown release/acceptance values.
        additions = {"error_code": "TEXT NOT NULL DEFAULT ''", "error_category": "TEXT NOT NULL DEFAULT ''",
                     "release_id": "TEXT NOT NULL DEFAULT ''", "is_acceptance": "INTEGER"}
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tool_run_events)")}
        for name, declaration in additions.items():
            if name not in columns:
                try:
                    connection.execute(f"ALTER TABLE tool_run_events ADD COLUMN {name} {declaration}")
                except sqlite3.OperationalError:
                    # A second worker may have completed the same migration.
                    if name not in {row[1] for row in connection.execute("PRAGMA table_info(tool_run_events)")}:
                        raise
        connection.execute("CREATE INDEX IF NOT EXISTS idx_tool_run_events_release ON tool_run_events(release_id, created_at DESC)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_events_created_at ON ai_events(created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_events_user_id ON ai_events(user_id, created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_generated_file_events_created_at ON generated_file_events(created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_generated_file_events_user_id ON generated_file_events(user_id, created_at DESC)"
        )
    return db_path


def _normalize_actor(actor: dict[str, Any] | None) -> dict[str, Any]:
    actor = actor or {}
    return {
        "user_id": actor.get("id"),
        "username": str(actor.get("username") or ""),
        "display_name": str(actor.get("display_name") or ""),
        "department_id": str(actor.get("department_id") or ""),
    }


def log_upload(
    db_path: Path,
    *,
    actor: dict[str, Any] | None,
    route: str,
    tool_key: str,
    tool_name: str,
    source_kind: str,
    field_name: str,
    original_name: str,
    stored_name: str,
    archive_relpath: str,
    size_bytes: int,
) -> None:
    ensure_store(db_path)
    normalized = _normalize_actor(actor)
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO upload_events (
                created_at, user_id, username, display_name, department_id,
                route, tool_key, tool_name, source_kind, field_name,
                original_name, stored_name, archive_relpath, size_bytes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                normalized["user_id"],
                normalized["username"],
                normalized["display_name"],
                normalized["department_id"],
                route,
                tool_key,
                tool_name,
                source_kind,
                field_name,
                original_name,
                stored_name,
                archive_relpath,
                int(size_bytes or 0),
            ),
        )


def log_tool_run(
    db_path: Path,
    *,
    actor: dict[str, Any] | None,
    route: str,
    tool_key: str,
    tool_name: str,
    source_kind: str,
    status: str,
    duration_ms: int,
    upload_count: int,
    output_names: list[str],
    error_message: str = "",
    metadata: dict[str, Any] | None = None,
    error_code: str = "",
    error_category: str = "",
    release_id: str = "",
    is_acceptance: bool = False,
) -> None:
    ensure_store(db_path)
    normalized = _normalize_actor(actor)
    output_names = [str(name) for name in output_names if str(name).strip()]
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO tool_run_events (
                created_at, user_id, username, display_name, department_id,
                route, tool_key, tool_name, source_kind, status,
                duration_ms, upload_count, output_count, output_names_json,
                error_message, metadata_json, error_code, error_category, release_id, is_acceptance
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                normalized["user_id"],
                normalized["username"],
                normalized["display_name"],
                normalized["department_id"],
                route,
                tool_key,
                tool_name,
                source_kind,
                status,
                int(duration_ms or 0),
                int(upload_count or 0),
                len(output_names),
                json.dumps(output_names, ensure_ascii=False),
                safe_error_text(error_message),
                json.dumps(metadata or {}, ensure_ascii=False),
                str(error_code or "")[:80],
                error_category if error_category in ERROR_CATEGORIES else ("" if status == "success" else "unknown"),
                str(release_id or "")[:100],
                int(bool(is_acceptance)),
            ),
        )


def log_ai_event(
    db_path: Path,
    *,
    actor: dict[str, Any] | None,
    channel: str,
    model: str,
    provider_ready: bool,
    prompt_text: str,
    answer_text: str,
    response_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> None:
    ensure_store(db_path)
    normalized = _normalize_actor(actor)
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO ai_events (
                created_at, user_id, username, display_name, department_id,
                channel, model, provider_ready, prompt_text, answer_text,
                response_id, metadata_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                normalized["user_id"],
                normalized["username"],
                normalized["display_name"],
                normalized["department_id"],
                str(channel or ""),
                str(model or ""),
                1 if provider_ready else 0,
                str(prompt_text or ""),
                str(answer_text or ""),
                str(response_id or ""),
                json.dumps(metadata or {}, ensure_ascii=False),
            ),
        )


def log_generated_file(
    db_path: Path,
    *,
    actor: dict[str, Any] | None,
    route: str,
    tool_key: str,
    tool_name: str,
    source_kind: str,
    output_name: str,
    stored_name: str,
    archive_relpath: str,
    size_bytes: int,
    mimetype: str,
    metadata: dict[str, Any] | None = None,
) -> int:
    ensure_store(db_path)
    normalized = _normalize_actor(actor)
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO generated_file_events (
                created_at, user_id, username, display_name, department_id,
                route, tool_key, tool_name, source_kind, output_name,
                stored_name, archive_relpath, size_bytes, mimetype, metadata_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                normalized["user_id"],
                normalized["username"],
                normalized["display_name"],
                normalized["department_id"],
                route,
                tool_key,
                tool_name,
                source_kind,
                str(output_name or ""),
                str(stored_name or ""),
                str(archive_relpath or ""),
                int(size_bytes or 0),
                str(mimetype or ""),
                json.dumps(metadata or {}, ensure_ascii=False),
            ),
        )

        return int(cursor.lastrowid)


def count_upload_events(db_path: Path, *, user_id: int | None = None) -> int:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        if user_id is None:
            row = connection.execute("SELECT COUNT(*) AS total FROM upload_events").fetchone()
        else:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM upload_events WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
    return int(row["total"] if row is not None else 0)


def list_upload_events(
    db_path: Path,
    *,
    limit: int = 200,
    offset: int = 0,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    safe_limit = max(int(limit), 0)
    safe_offset = max(int(offset), 0)
    with _connect(db_path) as connection:
        if user_id is None:
            rows = connection.execute(
                """
                SELECT *
                FROM upload_events
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (safe_limit, safe_offset),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT *
                FROM upload_events
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (int(user_id), safe_limit, safe_offset),
            ).fetchall()
    return [dict(row) for row in rows]


def get_upload_event(db_path: Path, upload_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT *
            FROM upload_events
            WHERE id = ?
            """,
            (int(upload_id),),
        ).fetchone()
    return dict(row) if row is not None else None


def count_generated_file_events(db_path: Path, *, user_id: int | None = None) -> int:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        if user_id is None:
            row = connection.execute("SELECT COUNT(*) AS total FROM generated_file_events").fetchone()
        else:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM generated_file_events WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
    return int(row["total"] if row is not None else 0)


def list_generated_file_events(
    db_path: Path,
    *,
    limit: int = 200,
    offset: int = 0,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    safe_limit = max(int(limit), 0)
    safe_offset = max(int(offset), 0)
    with _connect(db_path) as connection:
        if user_id is None:
            rows = connection.execute(
                """
                SELECT *
                FROM generated_file_events
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (safe_limit, safe_offset),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT *
                FROM generated_file_events
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (int(user_id), safe_limit, safe_offset),
            ).fetchall()
    return [dict(row) for row in rows]


def get_generated_file_event(db_path: Path, file_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT *
            FROM generated_file_events
            WHERE id = ?
            """,
            (int(file_id),),
        ).fetchone()
    return dict(row) if row is not None else None


def list_tool_run_events(
    db_path: Path,
    *,
    limit: int = 200,
    user_id: int | None = None,
    tool_key: str | None = None,
    department_id: str | None = None,
    status: str | None = None,
    created_since: float | None = None,
    created_before: float | None = None,
    release_id: str | None = None,
    error_category: str | None = None,
    acceptance: str | None = None,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    conditions = []
    parameters: list[Any] = []
    if user_id is not None:
        conditions.append("user_id = ?")
        parameters.append(int(user_id))
    if tool_key:
        conditions.append("tool_key = ?")
        parameters.append(str(tool_key))
    if department_id:
        conditions.append("department_id = ?")
        parameters.append(str(department_id))
    if status:
        conditions.append("status = ?")
        parameters.append(str(status))
    if created_since is not None:
        conditions.append("created_at >= ?")
        parameters.append(float(created_since))
    if created_before is not None:
        conditions.append("created_at < ?")
        parameters.append(float(created_before))
    if release_id:
        conditions.append("release_id = ?")
        parameters.append(str(release_id))
    if error_category:
        conditions.append("status != 'success'")
        conditions.append("COALESCE(NULLIF(error_category, ''), 'unknown') = ?")
        parameters.append(str(error_category))
    if acceptance == "only":
        conditions.append("is_acceptance = 1")
    elif acceptance == "exclude":
        conditions.append("(is_acceptance IS NULL OR is_acceptance = 0)")

    where_sql = ""
    if conditions:
        where_sql = "WHERE " + " AND ".join(conditions)

    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT *
            FROM tool_run_events
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (*parameters, int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def user_tool_usage_summary(
    db_path: Path,
    *,
    user_id: int,
    limit: int = 50,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT
                tool_key,
                tool_name,
                source_kind,
                COUNT(*) AS total_runs,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success_runs,
                SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END) AS failed_runs,
                MAX(created_at) AS last_used_at
            FROM tool_run_events
            WHERE user_id = ?
            GROUP BY tool_key, tool_name, source_kind
            ORDER BY total_runs DESC, last_used_at DESC
            LIMIT ?
            """,
            (int(user_id), int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def user_tool_usage_matrix(
    db_path: Path,
    *,
    recent_since: float | None = None,
) -> list[dict[str, Any]]:
    """Aggregate full-history tool usage by stable user and tool identity."""
    ensure_store(db_path)
    threshold = (
        float(recent_since)
        if recent_since is not None
        else time.time() - 7 * 24 * 60 * 60
    )
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            WITH grouped AS (
                SELECT
                    CASE
                        WHEN user_id IS NOT NULL THEN 'id:' || CAST(user_id AS TEXT)
                        ELSE 'username:' || username
                    END AS actor_key,
                    tool_key,
                    source_kind,
                    COUNT(*) AS total_runs,
                    SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success_runs,
                    SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END) AS failed_runs,
                    SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS recent_runs,
                    MAX(created_at) AS last_used_at,
                    MAX(id) AS latest_event_id
                FROM tool_run_events
                WHERE user_id IS NOT NULL OR username != ''
                GROUP BY actor_key, tool_key, source_kind
            )
            SELECT
                grouped.actor_key,
                latest.user_id,
                latest.username,
                latest.display_name,
                latest.department_id,
                grouped.tool_key,
                latest.tool_name,
                grouped.source_kind,
                grouped.total_runs,
                grouped.success_runs,
                grouped.failed_runs,
                grouped.recent_runs,
                grouped.last_used_at
            FROM grouped
            JOIN tool_run_events AS latest ON latest.id = grouped.latest_event_id
            ORDER BY
                COALESCE(NULLIF(latest.display_name, ''), latest.username),
                grouped.total_runs DESC,
                latest.tool_name
            """,
            (threshold,),
        ).fetchall()
    return [dict(row) for row in rows]


def _normalize_ai_channels(channels: list[str] | tuple[str, ...] | None) -> list[str]:
    normalized: list[str] = []
    if channels is None:
        return normalized
    for item in channels:
        text = str(item or "").strip()
        if text or item == "":
            normalized.append(text)
    return normalized


def _ai_events_where_sql(
    *,
    user_id: int | None = None,
    channels: list[str] | tuple[str, ...] | None = None,
    exclude_channels: list[str] | tuple[str, ...] | None = None,
) -> tuple[str, list[object]]:
    where: list[str] = []
    parameters: list[object] = []
    if user_id is not None:
        where.append("user_id = ?")
        parameters.append(int(user_id))

    normalized_channels = _normalize_ai_channels(channels)
    if normalized_channels:
        placeholders = ", ".join("?" for _ in normalized_channels)
        where.append(f"channel IN ({placeholders})")
        parameters.extend(normalized_channels)

    normalized_excluded = _normalize_ai_channels(exclude_channels)
    if normalized_excluded:
        placeholders = ", ".join("?" for _ in normalized_excluded)
        where.append(f"channel NOT IN ({placeholders})")
        parameters.extend(normalized_excluded)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    return where_sql, parameters


def count_ai_events(
    db_path: Path,
    *,
    user_id: int | None = None,
    channels: list[str] | tuple[str, ...] | None = None,
    exclude_channels: list[str] | tuple[str, ...] | None = None,
) -> int:
    ensure_store(db_path)
    where_sql, parameters = _ai_events_where_sql(
        user_id=user_id,
        channels=channels,
        exclude_channels=exclude_channels,
    )
    with _connect(db_path) as connection:
        row = connection.execute(
            f"""
            SELECT COUNT(*) AS total
            FROM ai_events
            {where_sql}
            """,
            tuple(parameters),
        ).fetchone()
    return int(row["total"] if row is not None else 0)


def list_ai_events(
    db_path: Path,
    *,
    limit: int = 200,
    offset: int = 0,
    user_id: int | None = None,
    channels: list[str] | tuple[str, ...] | None = None,
    exclude_channels: list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    safe_limit = max(int(limit), 0)
    safe_offset = max(int(offset), 0)
    where_sql, parameters = _ai_events_where_sql(
        user_id=user_id,
        channels=channels,
        exclude_channels=exclude_channels,
    )
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT *
            FROM ai_events
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (*parameters, safe_limit, safe_offset),
        ).fetchall()
    return [dict(row) for row in rows]


def tool_usage_summary(db_path: Path) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT
                tool_key,
                tool_name,
                source_kind,
                COUNT(*) AS total_runs,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success_runs,
                SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END) AS failed_runs,
                MAX(created_at) AS last_used_at
            FROM tool_run_events
            GROUP BY tool_key, tool_name, source_kind
            ORDER BY total_runs DESC, last_used_at DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def user_usage_summary(db_path: Path) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT
                username,
                display_name,
                department_id,
                COUNT(*) AS total_runs,
                MAX(created_at) AS last_used_at
            FROM tool_run_events
            WHERE username != ''
            GROUP BY username, display_name, department_id
            ORDER BY total_runs DESC, last_used_at DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]
