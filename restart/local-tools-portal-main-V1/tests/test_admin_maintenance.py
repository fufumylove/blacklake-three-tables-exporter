from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from flask import Flask

from portal_tools.admin_console.routes import AdminManagementRouteDeps, _admin_maintenance_context


class AdminMaintenanceTests(unittest.TestCase):
    def test_storage_controls_use_theme_safe_button_and_non_overlapping_labels(self) -> None:
        template = (Path(__file__).resolve().parents[1] / "templates/admin_maintenance.html").read_text()
        self.assertIn('class="ops-mode-toggle" type="button" data-maintenance-storage-retry hidden', template)
        self.assertNotIn('class="tool-link ghost-link" type="button" data-maintenance-storage-retry', template)
        self.assertIn('[data-maintenance-storage-retry][hidden] {\n        display: none;', template)
        self.assertIn('[data-maintenance-storage-donut] {\n        display: flex;', template)
        self.assertIn('flex-direction: column;', template)
        self.assertIn('[data-maintenance-storage-donut] small {\n        margin-top: 0;', template)
        self.assertIn('data-maintenance-storage-field="runtime_total_label"', template)

    def test_first_and_repeat_views_never_scan_storage_and_keep_operational_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deps = Mock(spec=list(AdminManagementRouteDeps.__dataclass_fields__))
            for name in (
                "runtime_dir", "analytics_db_path", "packaging_approval_state_dir",
                "upload_archive_dir", "generated_file_archive_dir", "product_library_state_dir",
                "packaging_approval_dingtalk_log_path",
            ):
                setattr(deps, name, root / name)
            deps.ensure_analytics_db.return_value = deps.analytics_db_path
            deps.ensure_packaging_approval_db.return_value = root / "packaging.db"
            deps.storage_status_context.side_effect = AssertionError("first paint waited for full disk scan")
            deps.safe_directory_size.side_effect = AssertionError("first paint recursively walked runtime")
            event = {"status": "success", "created_at": time.time(), "catalog_key": "example", "tool_name": "示例工具"}
            deps.list_tool_run_events.return_value = [event]
            deps.events_with_catalog_keys.side_effect = lambda events: events
            deps.script_directory.return_value = {"summary": {"total": 1}}
            deps.catalog_entries.return_value = []
            deps.catalog_usage_stats.return_value = {}
            deps.count_upload_events.return_value = 3
            deps.count_generated_file_events.return_value = 2
            deps.count_ai_events.return_value = 0
            deps.safe_error_summary.side_effect = lambda value: str(value)
            deps.list_packaging_approval_projects.return_value = []
            deps.department_name_by_id.return_value = "采购"
            deps.tool_catalog = []
            deps.departments = []
            deps.port = 8765
            app = Flask(__name__)
            for endpoint in ("admin_usage", "admin_tools"):
                app.add_url_rule("/" + endpoint, endpoint=endpoint, view_func=lambda: "")
            with app.test_request_context("/"):
                for _ in range(2):
                    context = _admin_maintenance_context(deps)
                    self.assertEqual(context["storage_total_label"], "统计中…")
                    self.assertEqual(context["recent_runs"][0]["display_tool_name"], "示例工具")
                    self.assertFalse(any("畅想同步" in row["title"] for row in context["alerts"]))
                    self.assertEqual(context["metrics"][2]["value"], "3")
                    self.assertEqual(len(context["run_trend_rows"]), 30)
                    self.assertEqual(len(context["runtime_folders"]), 6)
                    self.assertTrue(all(row["size_label"] == "统计中…" for row in context["runtime_folders"]))
            deps.storage_status_context.assert_not_called()
            deps.safe_directory_size.assert_not_called()
