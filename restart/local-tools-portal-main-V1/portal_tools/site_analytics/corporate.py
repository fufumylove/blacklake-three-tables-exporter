"""Bounded public collector and administrator-only company website report."""
from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from flask import Response, abort, g, render_template, request

from .corporate_store import TZ, date_range, record, report
from .service import _device_kind, _is_bot, _visitor_hash
from .corporate_context import SOURCE_TAGS, device_details, locate_ip

COLLECT_ENDPOINT = "orientgrow_page_view"
COLLECT_PATH = "/api/public/orientgrow/page-view"
HOSTS = {"orientgrow.com", "www.orientgrow.com"}
PAGE_NAMES = {"": "首页", "products/": "产品系列", "about/": "关于我们",
              "showroom/": "我们的展厅", "contact/": "联系我们"}
PRODUCTS = json.loads(Path(__file__).with_name("corporate_products.json").read_text())


def canonical_page(path):
    if not isinstance(path, str) or len(path) > 160:
        return None
    if path == "/":
        return "/zh/", "zh", ""
    match = re.fullmatch(r"/(zh|en)(?:/(.*))?", path)
    if not match:
        return None
    language, tail = match.groups()
    tail = (tail or "").rstrip("/")
    tail = tail + "/" if tail else ""
    product = tail[len("products/"):-1] if tail.startswith("products/") else ""
    if tail not in PAGE_NAMES and product not in PRODUCTS:
        return None
    return f"/{language}/{tail}", language, product


def page_name(path):
    parsed = canonical_page(path)
    if not parsed:
        return path
    _, lang, product = parsed
    name = PRODUCTS[product]["name"] if product else PAGE_NAMES[path[4:]]
    return name + (" · EN" if lang == "en" else " · 中文")


def source_host(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Invalid referrer")
    if not value:
        return "直接访问 / 来源未提供"
    if re.search(r'[\s\x00-\x1f\x7f]', value):
        raise ValueError('Invalid referrer')
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if parsed.scheme not in {"http", "https"} or not host or len(host) > 253:
        raise ValueError("Invalid referrer")
    return "站内入口" if host.lower() in HOSTS else host.lower()


def register_corporate_analytics(app, *, db_path: Path, secret: str, admin_path: str, is_admin):
    @app.context_processor
    def _corporate_context():
        return {"corporate_analytics_enabled": True}

    def collect():
        # Only same-origin HTTPS website requests can enter this anonymous endpoint.
        host = request.host
        if host not in HOSTS or request.headers.get("Origin") != f"https://{host}":
            abort(403)
        if request.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
            abort(403)
        if request.content_length is None or request.content_length > 2048:
            abort(413)
        if request.mimetype != "application/json":
            abort(415)
        user_agent = str(request.user_agent.string or "")
        if _is_bot(user_agent) or request.headers.get("DNT") == "1" or request.headers.get("Sec-GPC") == "1":
            return Response(status=204, headers={"Cache-Control": "no-store"})
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not {'path', 'event_id', 'referrer'} <= set(body) or set(body) - {'path', 'event_id', 'referrer', 'consent', 'source_tag'}:
            abort(400)
        # Cached pre-consent clients may still call this endpoint; do not record them.
        if body.get('consent') != 'statistics-v1':
            return Response(status=204, headers={'Cache-Control':'no-store'})
        tag = body.get('source_tag', '')
        if not isinstance(tag, str) or (tag and tag not in SOURCE_TAGS):
            abort(400)
        parsed = canonical_page(body["path"])
        if not parsed or not isinstance(body["event_id"], str) or not re.fullmatch(r"[a-f0-9-]{36}", body["event_id"]):
            abort(400)
        try:
            source = source_host(body["referrer"])
        except ValueError:
            abort(400)
        now = time.time()
        day = datetime.fromtimestamp(now, TZ).date().isoformat()
        path, language, product = parsed
        event = dict(event_id=body["event_id"], path=path, language=language, product=product,
            source=source, device=_device_kind(user_agent), visitor=_visitor_hash(
                secret=secret, day=day, remote_addr=request.remote_addr or "", user_agent=user_agent))
        event.update(source_tag=tag, consent_version='statistics-v1', **device_details(user_agent),
                     **locate_ip(db_path.parent / 'geoip' / 'city.sqlite', request.remote_addr or ''))
        try:
            state = record(db_path, event, now=now)
        except (OSError, sqlite3.Error):
            app.logger.warning("Orientgrow analytics storage unavailable")
            return Response(status=503, headers={"Cache-Control": "no-store"})
        return Response(status=429 if state == "limited" else 204,
                        headers={"Cache-Control": "no-store"})

    def dashboard():
        if not is_admin(getattr(g, "auth_user", None)):
            abort(403)
        error = ""
        try:
            start, end = date_range(request.args)
        except (ValueError, TypeError):
            if request.args.get("format") == "csv":
                abort(400)
            start, end = date_range({})
            error = "请选择有效日期：最近 366 天内，开始日期不晚于结束日期。"
        data = report(db_path, start, end)
        if request.args.get("format") == "csv":
            if not data["available"]:
                abort(503)
            output = io.StringIO()
            writer = csv.writer(output)
            source_export = request.args.get('report') == 'sources'
            if source_export:
                writer.writerow(['来源渠道', '来源名称', '来源域名', '识别依据', '浏览量 PV', '占比'])
                for row in data['sources']:
                    # Spreadsheet formula injection is also blocked for historical domains.
                    safe = lambda value: "'" + value if value and value[:1] in '=+-@\t\r' else value
                    writer.writerow([safe(row['channel']), safe(row['name']), safe(row['source']),
                                     row['source_method'], row['views'], f"{100 * row['views'] / data['views']:.1f}%"])
            else:
                writer.writerow(["日期（北京时间）", "浏览量 PV", "匿名访客估算（当日去重）", "覆盖情况"])
                for row in data["daily"]:
                    writer.writerow([row["day"], row["views"], row["visitors"], "已接入" if row["covered"] else "未采集"])
            response = Response("\ufeff" + output.getvalue(), mimetype="text/csv; charset=utf-8")
            response.headers["Content-Disposition"] = f'attachment; filename="orientgrow-{"sources-" if source_export else ""}{start}-{end}.csv"'
        else:
            maximum = max([row["views"] or 0 for row in data["daily"]] or [0]) or 1
            response = Response(render_template("admin_website_analytics.html", analytics=data,
                page_name=page_name, products=PRODUCTS, maximum=maximum, error=error,
                today=datetime.now(TZ).date().isoformat()))
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    app.add_url_rule(COLLECT_PATH, endpoint=COLLECT_ENDPOINT, view_func=collect, methods=["POST"])
    app.add_url_rule(f"{admin_path}/website", endpoint="admin_website_analytics", view_func=dashboard)
