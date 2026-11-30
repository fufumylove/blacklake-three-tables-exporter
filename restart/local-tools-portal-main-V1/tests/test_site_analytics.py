from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask

from portal_tools.site_analytics.service import (
    ACTION_PAGE_NAMES,
    SiteAnalyticsTrackingDeps,
    register_site_analytics_tracking,
)
from portal_tools.site_analytics.store import (
    build_site_analytics_summary,
    ensure_store,
    record_page_view,
)


class SiteAnalyticsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="site-analytics-test-")
        self.db_path = Path(self.temp_dir.name) / "site_analytics.db"
        ensure_store(self.db_path)
        self.timezone = ZoneInfo("Asia/Shanghai")
        self.now = datetime(2026, 7, 30, 12, 0, tzinfo=self.timezone).timestamp()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _record(
        self,
        *,
        path: str,
        page_name: str,
        visitor_hash: str,
        created_at: float | None = None,
        device_kind: str = "电脑",
        referrer_host: str = "直接访问",
    ) -> None:
        record_page_view(
            self.db_path,
            created_at=self.now if created_at is None else created_at,
            day="2026-07-30",
            path=path,
            page_name=page_name,
            visitor_hash=visitor_hash,
            device_kind=device_kind,
            referrer_host=referrer_host,
        )

    def test_summary_counts_page_views_daily_visitors_and_top_pages(self) -> None:
        self._record(path="index.html", page_name="研究总览", visitor_hash="visitor-a")
        self._record(path="index.html", page_name="研究总览", visitor_hash="visitor-a")
        self._record(
            path="matching/index.html",
            page_name="一一对照",
            visitor_hash="visitor-b",
            device_kind="手机",
            referrer_host="example.com",
        )

        summary = build_site_analytics_summary(self.db_path, now=self.now)

        self.assertTrue(summary["available"])
        self.assertEqual(summary["total_views"], 3)
        self.assertEqual(summary["today_views"], 3)
        self.assertEqual(summary["last_7d_views"], 3)
        self.assertEqual(summary["last_30d_views"], 3)
        self.assertEqual(summary["today_unique_visitors"], 2)
        self.assertEqual(len(summary["daily_rows"]), 5)
        self.assertEqual(summary["daily_rows"][0]["day"], "2026-07-26")
        self.assertEqual(summary["daily_rows"][-1]["day"], "2026-07-30")
        self.assertEqual(summary["top_pages"][0]["page_name"], "研究总览")
        self.assertEqual(summary["top_pages"][0]["views"], 2)
        self.assertEqual(
            {row["device_kind"]: row["views"] for row in summary["device_rows"]},
            {"电脑": 2, "手机": 1},
        )

    def test_missing_database_returns_unavailable_zero_summary_without_creating_it(self) -> None:
        missing = Path(self.temp_dir.name) / "missing.db"

        summary = build_site_analytics_summary(missing, now=self.now)

        self.assertFalse(summary["available"])
        self.assertEqual(summary["total_views"], 0)
        self.assertEqual(len(summary["daily_rows"]), 5)
        self.assertFalse(missing.exists())


class SiteAnalyticsTrackingTests(unittest.TestCase):
    def test_tracked_pages_match_the_published_site(self) -> None:
        site_root = (
            Path(__file__).resolve().parents[1]
            / "static"
            / "action-product-recommendation"
        )
        published_pages = {
            path.relative_to(site_root).as_posix()
            for path in site_root.rglob("index.html")
        }

        self.assertEqual(set(ACTION_PAGE_NAMES), published_pages)

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="site-tracking-test-")
        self.db_path = Path(self.temp_dir.name) / "site_analytics.db"
        ensure_store(self.db_path)
        self.app = Flask(__name__, static_folder=None)

        @self.app.get("/static/action-product-recommendation/index.html")
        def action_home():
            return "<!doctype html><title>Action</title>", 200, {"Content-Type": "text/html"}

        @self.app.get("/static/action-product-recommendation/assets/site.css")
        def action_css():
            return "body{}", 200, {"Content-Type": "text/css"}

        register_site_analytics_tracking(
            self.app,
            SiteAnalyticsTrackingDeps(
                db_path=self.db_path,
                visitor_secret="unit-test-visitor-secret",
            ),
        )
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_only_real_html_page_requests_are_recorded(self) -> None:
        desktop_user_agent = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
        )
        request_headers = {
            "User-Agent": desktop_user_agent,
            "Referer": "https://example.com/share",
        }
        for _ in range(2):
            response = self.client.get(
                "/static/action-product-recommendation/index.html",
                headers=request_headers,
                environ_base={"REMOTE_ADDR": "203.0.113.19"},
            )
            self.assertEqual(response.status_code, 200)

        self.client.get(
            "/static/action-product-recommendation/assets/site.css",
            headers=request_headers,
            environ_base={"REMOTE_ADDR": "203.0.113.19"},
        )
        self.client.get(
            "/static/action-product-recommendation/index.html",
            headers={"User-Agent": "ExampleCrawler/1.0"},
            environ_base={"REMOTE_ADDR": "203.0.113.20"},
        )
        self.client.get(
            "/static/action-product-recommendation/index.html",
            headers={**request_headers, "Sec-Purpose": "prefetch"},
            environ_base={"REMOTE_ADDR": "203.0.113.21"},
        )

        summary = build_site_analytics_summary(self.db_path)

        self.assertEqual(summary["total_views"], 2)
        self.assertEqual(summary["today_unique_visitors"], 1)
        self.assertEqual(summary["top_pages"][0]["page_name"], "研究总览")
        raw_database = self.db_path.read_bytes()
        self.assertNotIn(b"203.0.113.19", raw_database)
        self.assertNotIn(desktop_user_agent.encode("utf-8"), raw_database)


if __name__ == "__main__":
    unittest.main()
