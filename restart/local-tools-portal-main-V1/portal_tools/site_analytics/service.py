from __future__ import annotations

import hashlib
import hmac
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Flask, request

from .store import record_page_view


ACTION_SITE_PREFIX = "/static/action-product-recommendation/"
ACTION_PAGE_NAMES = {
    "index.html": "研究总览",
    "cups/index.html": "杯子",
    "lunch-boxes/index.html": "饭盒",
    "lunch-bags/index.html": "午餐包",
    "recommendations/index.html": "我司推荐",
    "sources/index.html": "证据与来源",
}
BOT_MARKERS = (
    "bot",
    "crawler",
    "spider",
    "slurp",
    "facebookexternalhit",
    "whatsapp",
    "preview",
    "curl/",
    "wget/",
    "python-requests",
)


@dataclass(frozen=True, slots=True)
class SiteAnalyticsTrackingDeps:
    db_path: Path
    visitor_secret: str
    timezone_name: str = "Asia/Shanghai"
    page_prefix: str = ACTION_SITE_PREFIX


def _tracked_page(path: str, prefix: str) -> tuple[str, str] | None:
    if not path.startswith(prefix):
        return None
    relative_path = path[len(prefix) :].lstrip("/")
    page_name = ACTION_PAGE_NAMES.get(relative_path)
    if page_name is None:
        return None
    return relative_path, page_name


def _is_bot(user_agent: str) -> bool:
    normalized = user_agent.lower()
    return not normalized or any(marker in normalized for marker in BOT_MARKERS)


def _device_kind(user_agent: str) -> str:
    normalized = user_agent.lower()
    if "ipad" in normalized or "tablet" in normalized:
        return "平板"
    if "mobile" in normalized or "iphone" in normalized or "android" in normalized:
        return "手机"
    return "电脑"


def _referrer_host(referrer: str) -> str:
    if not referrer.strip():
        return "直接访问"
    try:
        return str(urlsplit(referrer).hostname or "站内跳转").lower()
    except ValueError:
        return "未知来源"


def _visitor_hash(
    *,
    secret: str,
    day: str,
    remote_addr: str,
    user_agent: str,
) -> str:
    payload = f"{day}|{remote_addr}|{user_agent}".encode("utf-8", errors="ignore")
    return hmac.new(
        secret.encode("utf-8", errors="ignore"),
        payload,
        hashlib.sha256,
    ).hexdigest()


def register_site_analytics_tracking(
    app: Flask,
    deps: SiteAnalyticsTrackingDeps,
) -> None:
    timezone = ZoneInfo(deps.timezone_name)

    @app.after_request
    def _track_action_site_page_view(response):
        if request.method != "GET" or response.status_code not in {200, 304}:
            return response
        tracked = _tracked_page(request.path, deps.page_prefix)
        if tracked is None:
            return response

        user_agent = str(request.user_agent.string or "")
        if _is_bot(user_agent):
            return response
        purpose = str(
            request.headers.get("Purpose")
            or request.headers.get("Sec-Purpose")
            or ""
        ).lower()
        if "prefetch" in purpose:
            return response

        created_at = time.time()
        day = datetime.fromtimestamp(created_at, timezone).date().isoformat()
        relative_path, page_name = tracked
        try:
            record_page_view(
                deps.db_path,
                created_at=created_at,
                day=day,
                path=relative_path,
                page_name=page_name,
                visitor_hash=_visitor_hash(
                    secret=deps.visitor_secret,
                    day=day,
                    remote_addr=str(request.remote_addr or ""),
                    user_agent=user_agent,
                ),
                device_kind=_device_kind(user_agent),
                referrer_host=_referrer_host(str(request.referrer or "")),
            )
        except (OSError, sqlite3.Error):
            app.logger.warning("Action site page-view tracking is temporarily unavailable")
        return response
