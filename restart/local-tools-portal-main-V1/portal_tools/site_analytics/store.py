from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


TREND_DAYS = 5


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path), timeout=3.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 3000")
    return connection


def ensure_store(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS page_view_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                day TEXT NOT NULL,
                path TEXT NOT NULL,
                page_name TEXT NOT NULL,
                visitor_hash TEXT NOT NULL,
                device_kind TEXT NOT NULL DEFAULT '',
                referrer_host TEXT NOT NULL DEFAULT ''
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_page_view_created_at "
            "ON page_view_events(created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_page_view_day "
            "ON page_view_events(day, created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_page_view_path "
            "ON page_view_events(path, created_at DESC)"
        )
    return db_path


def record_page_view(
    db_path: Path,
    *,
    created_at: float,
    day: str,
    path: str,
    page_name: str,
    visitor_hash: str,
    device_kind: str,
    referrer_host: str,
) -> None:
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO page_view_events (
                created_at, day, path, page_name, visitor_hash,
                device_kind, referrer_host
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                float(created_at),
                str(day)[:10],
                str(path)[:240],
                str(page_name)[:80],
                str(visitor_hash)[:64],
                str(device_kind)[:24],
                str(referrer_host)[:160],
            ),
        )


def _empty_summary(
    *,
    now: float,
    timezone: ZoneInfo,
    available: bool,
) -> dict[str, object]:
    today = datetime.fromtimestamp(now, timezone).date()
    daily_rows = [
        {
            "day": (today - timedelta(days=offset)).isoformat(),
            "views": 0,
            "unique_visitors": 0,
        }
        for offset in range(TREND_DAYS - 1, -1, -1)
    ]
    return {
        "available": available,
        "total_views": 0,
        "today_views": 0,
        "last_7d_views": 0,
        "last_30d_views": 0,
        "today_unique_visitors": 0,
        "daily_rows": daily_rows,
        "top_pages": [],
        "device_rows": [],
        "referrer_rows": [],
        "latest_at": None,
        "tracking_started_at": None,
    }


def build_site_analytics_summary(
    db_path: Path,
    *,
    now: float | None = None,
    timezone_name: str = "Asia/Shanghai",
) -> dict[str, object]:
    current_timestamp = float(time.time() if now is None else now)
    timezone = ZoneInfo(timezone_name)
    if not db_path.is_file():
        return _empty_summary(
            now=current_timestamp,
            timezone=timezone,
            available=False,
        )

    local_now = datetime.fromtimestamp(current_timestamp, timezone)
    today = local_now.date()
    today_start = datetime.combine(today, datetime.min.time(), tzinfo=timezone)
    last_7d_start = today_start - timedelta(days=6)
    last_30d_start = today_start - timedelta(days=29)
    trend_start = today_start - timedelta(days=TREND_DAYS - 1)

    try:
        with _connect(db_path) as connection:
            metrics = connection.execute(
                """
                SELECT
                    COUNT(*) AS total_views,
                    SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS today_views,
                    SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS last_7d_views,
                    SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS last_30d_views,
                    COUNT(DISTINCT CASE WHEN created_at >= ? THEN visitor_hash END)
                        AS today_unique_visitors,
                    MAX(created_at) AS latest_at,
                    MIN(created_at) AS tracking_started_at
                FROM page_view_events
                """,
                (
                    today_start.timestamp(),
                    last_7d_start.timestamp(),
                    last_30d_start.timestamp(),
                    today_start.timestamp(),
                ),
            ).fetchone()
            daily_query_rows = connection.execute(
                """
                SELECT
                    day,
                    COUNT(*) AS views,
                    COUNT(DISTINCT visitor_hash) AS unique_visitors
                FROM page_view_events
                WHERE created_at >= ?
                GROUP BY day
                ORDER BY day ASC
                """,
                (trend_start.timestamp(),),
            ).fetchall()
            top_pages = connection.execute(
                """
                SELECT
                    path,
                    page_name,
                    COUNT(*) AS views,
                    COUNT(DISTINCT day || ':' || visitor_hash)
                        AS daily_unique_visitors,
                    MAX(created_at) AS latest_at
                FROM page_view_events
                WHERE created_at >= ?
                GROUP BY path, page_name
                ORDER BY views DESC, latest_at DESC, page_name ASC
                LIMIT 10
                """,
                (last_30d_start.timestamp(),),
            ).fetchall()
            device_rows = connection.execute(
                """
                SELECT device_kind, COUNT(*) AS views
                FROM page_view_events
                WHERE created_at >= ?
                GROUP BY device_kind
                ORDER BY views DESC, device_kind ASC
                """,
                (last_30d_start.timestamp(),),
            ).fetchall()
            referrer_rows = connection.execute(
                """
                SELECT referrer_host, COUNT(*) AS views
                FROM page_view_events
                WHERE created_at >= ?
                GROUP BY referrer_host
                ORDER BY views DESC, referrer_host ASC
                LIMIT 8
                """,
                (last_30d_start.timestamp(),),
            ).fetchall()
    except (OSError, sqlite3.Error):
        return _empty_summary(
            now=current_timestamp,
            timezone=timezone,
            available=False,
        )

    daily_lookup = {
        str(row["day"]): {
            "views": int(row["views"] or 0),
            "unique_visitors": int(row["unique_visitors"] or 0),
        }
        for row in daily_query_rows
    }
    daily_rows = []
    for offset in range(TREND_DAYS - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        values = daily_lookup.get(day, {})
        daily_rows.append(
            {
                "day": day,
                "views": int(values.get("views") or 0),
                "unique_visitors": int(values.get("unique_visitors") or 0),
            }
        )

    return {
        "available": True,
        "total_views": int(metrics["total_views"] or 0),
        "today_views": int(metrics["today_views"] or 0),
        "last_7d_views": int(metrics["last_7d_views"] or 0),
        "last_30d_views": int(metrics["last_30d_views"] or 0),
        "today_unique_visitors": int(metrics["today_unique_visitors"] or 0),
        "daily_rows": daily_rows,
        "top_pages": [dict(row) for row in top_pages],
        "device_rows": [dict(row) for row in device_rows],
        "referrer_rows": [dict(row) for row in referrer_rows],
        "latest_at": float(metrics["latest_at"]) if metrics["latest_at"] else None,
        "tracking_started_at": (
            float(metrics["tracking_started_at"])
            if metrics["tracking_started_at"]
            else None
        ),
    }
