from __future__ import annotations

import sqlite3
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

from analytics_store import ensure_store, list_tool_run_events, log_tool_run
from portal_tools.admin_console.view_model import events_with_catalog_keys, run_filters
from portal_tools.run_events import NoBusinessResult, classify_error, safe_error_text


class RunEventDiagnosticsTests(unittest.TestCase):
    def test_additive_migration_preserves_historical_rows_without_fabricated_labels(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "events.sqlite3"
            ensure_store(db)
            with sqlite3.connect(db) as connection:
                connection.execute("DROP INDEX idx_tool_run_events_release")
                for column in ("error_code", "error_category", "release_id", "is_acceptance"):
                    connection.execute(f"ALTER TABLE tool_run_events DROP COLUMN {column}")
                connection.execute("INSERT INTO tool_run_events(created_at,status,error_message) VALUES (1,'failed','legacy message')")
            ensure_store(db)
            old = list_tool_run_events(db)[0]
            self.assertEqual(old["error_message"], "legacy message")
            self.assertEqual(old["release_id"], "")
            self.assertIsNone(old["is_acceptance"])
            self.assertEqual(old["error_category"], "")

    def test_filters_apply_before_limit_and_keep_acceptance_separate(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "events.sqlite3"
            for timestamp, release, category, acceptance in [(1, "old", "no_result", False), (2, "new", "input_validation", False), (3, "new", "internal_error", True)]:
                with mock.patch("analytics_store.time.time", return_value=timestamp):
                    log_tool_run(db, actor=None, route="/run/example", tool_key="example", tool_name="Example", source_kind="official", status="failed", duration_ms=1, upload_count=1, output_names=[], error_category=category, release_id=release, is_acceptance=acceptance, error_message="Authorization: Bearer test-diagnostic-credential")
            selected = list_tool_run_events(db, limit=1, release_id="new", acceptance="exclude", created_since=2, created_before=3)
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["error_category"], "input_validation")
            self.assertNotIn("test-diagnostic-credential", selected[0]["error_message"])
            self.assertEqual(list_tool_run_events(db, acceptance="only")[0]["created_at"], 3)
            self.assertEqual(list_tool_run_events(db, error_category="no_result")[0]["release_id"], "old")
            self.assertEqual(list_tool_run_events(db, release_id="' OR 1=1 --"), [])

    def test_date_range_uses_shanghai_inclusive_end_date_and_invalid_is_explicit(self):
        _, query, error = run_filters({"run_from": "2026-09-14", "run_to": "2026-09-14"})
        self.assertEqual(error, "")
        self.assertEqual(query["created_before"] - query["created_since"], 86400)
        self.assertTrue(run_filters({"run_from": "invalid"})[2])
        self.assertTrue(run_filters({"run_from": "2026-09-15", "run_to": "2026-09-14"})[2])
        self.assertTrue(run_filters({"run_to": "9999-12-31"})[2])

    def test_categories_come_from_exception_types(self):
        self.assertEqual(classify_error(NoBusinessResult("none"))[1], "no_result")
        self.assertEqual(classify_error(ValueError("header"))[1], "input_validation")
        self.assertEqual(classify_error(TimeoutError("timeout"))[1], "external_service")
        self.assertEqual(classify_error(RuntimeError("template missing"))[1], "internal_error")
        self.assertEqual(classify_error(None)[1], "unknown")

    def test_redaction_handles_quoted_fields_and_authorization_schemes(self):
        examples = (
            '{"token": "diagnostic-example-value"}',
            "{'password': 'diagnostic example value'}",
            "Authorization: Basic diagnostic-example-value",
            "Authorization: Bearer diagnostic-example-value",
            'password="diagnostic example value',
        )
        for message in examples:
            with self.subTest(message=message):
                redacted = safe_error_text(message)
                self.assertIn("[redacted]", redacted)
                self.assertNotIn("diagnostic", redacted)
                self.assertNotIn("example value", redacted)

    def test_historical_display_is_redacted_without_rewriting_stored_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "events.sqlite3"
            ensure_store(db)
            message = '{"token": "diagnostic-example-value"}'
            with sqlite3.connect(db) as connection:
                connection.execute("INSERT INTO tool_run_events(created_at,status,error_message) VALUES (1,'failed',?)", (message,))
            original = list_tool_run_events(db)
            deps = SimpleNamespace(catalog_key_for_tool_run=lambda *args: "example",
                                   decode_json_text=lambda value, default: json.loads(value),
                                   safe_error_summary=str)
            displayed = events_with_catalog_keys(original, deps)
            self.assertNotIn("diagnostic-example-value", displayed[0]["error_summary"])
            self.assertEqual(list_tool_run_events(db, acceptance="exclude"), original)
            with sqlite3.connect(db) as connection:
                self.assertEqual(connection.execute("SELECT error_message FROM tool_run_events").fetchone()[0], message)

    def test_acceptance_marker_requires_admin_and_binds_current_exception(self):
        from flask import g
        from tests.test_baseline import portal_app
        app = portal_app.app
        for role, expected in (("admin", True), ("user", False)):
            with app.test_request_context("/run/example", headers={"X-Portal-Acceptance": "1"}):
                g.auth_user = {"id": 12, "role": role, "username": "diagnostic"}
                with mock.patch.object(portal_app, "log_tool_run") as log, mock.patch.object(portal_app, "_ensure_analytics_db", return_value=Path("unused")):
                    try:
                        raise NoBusinessResult("no rows")
                    except NoBusinessResult:
                        portal_app._record_tool_run_event(tool_key="example", tool_name="Example", source_kind="official", status="failed", duration_ms=1, upload_count=0, output_names=[])
                    log.assert_called_once()
                    self.assertEqual(log.call_args.kwargs["is_acceptance"], expected)
                    self.assertEqual(log.call_args.kwargs["error_category"], "no_result")
                    self.assertTrue(log.call_args.kwargs["release_id"])
