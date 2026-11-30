"""First-party Orientgrow page views, separate from Action and tool usage data."""
from __future__ import annotations

import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .corporate_context import attribution, region_label

TZ = ZoneInfo("Asia/Shanghai")
RETENTION_DAYS = 366
CONTEXT_FIELDS = ('source_tag', 'country', 'region', 'city', 'geo_status', 'browser', 'os', 'device_name', 'consent_version')


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=3000")
    db.execute('PRAGMA foreign_keys=ON')
    return db


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS tracking_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS views (
                event_id TEXT PRIMARY KEY, created_at REAL NOT NULL, day TEXT NOT NULL,
                path TEXT NOT NULL, language TEXT NOT NULL, product TEXT NOT NULL,
                visitor TEXT NOT NULL, device TEXT NOT NULL, source TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS views_time ON views(created_at);
            CREATE INDEX IF NOT EXISTS views_visitor_time ON views(visitor, created_at);
            CREATE INDEX IF NOT EXISTS views_day ON views(day);
        """)
        # Keep the original table shape so a previous release can still write
        # page views after rollback. Detail rows belong to the same transaction.
        columns = ', '.join(f"{field} TEXT NOT NULL DEFAULT ''" for field in CONTEXT_FIELDS)
        db.execute(f'''CREATE TABLE IF NOT EXISTS view_context (
            event_id TEXT PRIMARY KEY REFERENCES views(event_id) ON DELETE CASCADE, {columns})''')


def record(path: Path, event: dict, *, now: float | None = None) -> str:
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now, TZ).date()
    with connect(path) as db:
        # The transaction makes deduplication and throttling work across workers.
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM views WHERE event_id=?", (event["event_id"],)).fetchone():
            return "duplicate"
        count = db.execute("SELECT COUNT(*) FROM views WHERE visitor=? AND created_at>=?",
                           (event["visitor"], now - 60)).fetchone()[0]
        if count >= 60:
            return "limited"
        cleanup = db.execute("SELECT value FROM tracking_meta WHERE key='cleanup_day'").fetchone()
        if cleanup is None or cleanup[0] != day.isoformat():
            db.execute("DELETE FROM views WHERE day<?", ((day - timedelta(days=RETENTION_DAYS - 1)).isoformat(),))
            db.execute('DELETE FROM view_context WHERE event_id NOT IN (SELECT event_id FROM views)')
            db.execute("INSERT OR REPLACE INTO tracking_meta VALUES ('cleanup_day', ?)", (day.isoformat(),))
        db.execute("INSERT OR IGNORE INTO tracking_meta VALUES ('started_at', ?)", (str(now),))
        if event.get('consent_version'):
            db.execute("INSERT OR IGNORE INTO tracking_meta VALUES ('details_started_at', ?)", (str(now),))
        db.execute('INSERT INTO views VALUES (?,?,?,?,?,?,?,?,?)', (
            event["event_id"], now, day.isoformat(), event["path"], event["language"],
            event["product"], event["visitor"], event["device"], event["source"],
        ))
        if event.get('consent_version'):
            db.execute(f"INSERT INTO view_context VALUES ({','.join('?' for _ in range(1 + len(CONTEXT_FIELDS)))})",
                       (event['event_id'], *(event.get(field, '') for field in CONTEXT_FIELDS)))
    return "recorded"


def date_range(args, *, today: date | None = None) -> tuple[date, date]:
    today = today or datetime.now(TZ).date()
    if args.get("start") or args.get("end"):
        start, end = date.fromisoformat(args.get("start", "")), date.fromisoformat(args.get("end", ""))
    else:
        days = int(args.get("days", "30"))
        if days not in (7, 30, 90):
            raise ValueError("请选择近 7、30、90 天，或自定义日期。")
        start, end = today - timedelta(days=days - 1), today
    if start > end or end > today or start < today - timedelta(days=RETENTION_DAYS - 1):
        raise ValueError("日期范围须在最近 366 天内，且开始日期不能晚于结束日期。")
    return start, end


def report(path: Path, start: date, end: date, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, TZ).date()
    lower = datetime.combine(start, datetime.min.time(), TZ).timestamp()
    upper = datetime.combine(end + timedelta(days=1), datetime.min.time(), TZ).timestamp()
    result = dict(available=False, start=start.isoformat(), end=end.isoformat(),
                  generated_at=datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d %H:%M"),
                  started_at=None, has_coverage=False, views=0, visitor_days=0, product_views=0,
                  details_started_at=None, detail_views=0, geo_views=0,
                  daily=[], pages=[], products=[], sources=[], channels=[], regions=[], browsers=[], systems=[],
                  device_names=[], devices=[], languages=[], recent=[])
    if not path.is_file():
        return result
    try:
        with connect(path) as db:
            db.execute("BEGIN")
            meta = db.execute("SELECT value FROM tracking_meta WHERE key='started_at'").fetchone()
            started = datetime.fromtimestamp(float(meta[0]), TZ) if meta else None
            details_meta = db.execute("SELECT value FROM tracking_meta WHERE key='details_started_at'").fetchone()
            result['details_started_at'] = datetime.fromtimestamp(float(details_meta[0]), TZ).strftime('%Y-%m-%d %H:%M') if details_meta else None
            where = "created_at>=? AND created_at<? AND created_at<=?"
            values = (lower, upper, now)
            context_columns = ', '.join(f"COALESCE(c.{field}, '') AS {field}" for field in CONTEXT_FIELDS)
            view_rows = f'(SELECT v.*, {context_columns} FROM views v LEFT JOIN view_context c ON v.event_id=c.event_id)'
            metrics = db.execute(f"""SELECT COUNT(*) AS views,
                COUNT(DISTINCT day || ':' || visitor) AS visitor_days,
                COALESCE(SUM(product!=''), 0) AS product_views
                , COALESCE(SUM(consent_version!=''), 0) AS detail_views
                , COALESCE(SUM(geo_status='matched'), 0) AS geo_views
                FROM {view_rows} WHERE {where}""", values).fetchone()
            daily = {r["day"]: dict(r) for r in db.execute(f"""SELECT day, COUNT(*) AS views,
                COUNT(DISTINCT visitor) AS visitors FROM views WHERE {where} GROUP BY day""", values)}
            for key, field, extra, limit in [
                ("pages", "path", "", 10), ("products", "product", " AND product!=''", 10),
                ("devices", "device", "", 10),
                ("languages", "language", "", 10),
                ('browsers', 'browser', " AND consent_version!=''", 10),
                ('systems', 'os', " AND consent_version!=''", 10),
                ('device_names', 'device_name', " AND consent_version!=''", 10),
            ]:
                result[key] = [dict(r) for r in db.execute(f"""SELECT {field} AS name, COUNT(*) AS views
                    FROM {view_rows} WHERE {where}{extra} GROUP BY {field}
                    ORDER BY views DESC, {field} LIMIT {limit}""", values)]
            channels = {}
            for row in db.execute(f'''SELECT source, source_tag, COUNT(*) AS views FROM {view_rows}
                    WHERE {where} GROUP BY source, source_tag ORDER BY views DESC, source, source_tag''', values):
                item = dict(row)
                item.update(attribution(item['source'], item['source_tag']))
                item['name'] = item['source_label']
                result['sources'].append(item)
                channels[item['channel']] = channels.get(item['channel'], 0) + item['views']
            result['channels'] = [dict(name=name, views=count) for name, count in sorted(channels.items(), key=lambda x: (-x[1], x[0]))]
            for row in db.execute(f'''SELECT country, region, city, geo_status, COUNT(*) AS views FROM {view_rows}
                    WHERE {where} AND consent_version!='' GROUP BY country, region, city, geo_status
                    ORDER BY views DESC, country, region, city LIMIT 10''', values):
                item = dict(row)
                item['name'] = region_label(item)
                result['regions'].append(item)
            result["recent"] = [dict(r) for r in db.execute(f"""SELECT created_at, path, device, source, {', '.join(CONTEXT_FIELDS)}
                FROM {view_rows} WHERE {where} ORDER BY created_at DESC LIMIT 30""", values)]
            result.update(dict(metrics))
    except (OSError, sqlite3.Error):
        return result
    coverage = max(started.date(), today - timedelta(days=RETENTION_DAYS - 1)) if started else None
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        covered = coverage is not None and day >= coverage
        row = daily.get(day.isoformat(), {})
        result["daily"].append(dict(day=day.isoformat(), covered=covered,
            views=int(row.get("views", 0)) if covered else None,
            visitors=int(row.get("visitors", 0)) if covered else None))
    for row in result["recent"]:
        row["time"] = datetime.fromtimestamp(row.pop("created_at"), TZ).strftime("%m-%d %H:%M:%S")
        row.update(attribution(row['source'], row['source_tag']))
        row['location'] = region_label(row)
    result.update(available=True, has_coverage=any(row["covered"] for row in result["daily"]), started_at=started.strftime("%Y-%m-%d %H:%M") if started else None)
    return result
