from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from flask import Flask

from analytics_store import log_tool_run, user_tool_usage_matrix
from portal_tools.admin_console.routes import _admin_usage_context
from portal_tools.admin_console.view_model import build_user_tool_usage_rows


ROOT = Path(__file__).resolve().parents[1]


class _UsageDeps:
    @staticmethod
    def catalog_key_for_tool_run(tool_key: object, source_kind: object) -> str:
        return str(tool_key or "")

    @staticmethod
    def department_name_by_id(department_id: object) -> str:
        return {"purchase": "采购", "quality": "质检"}.get(str(department_id or ""), "待分类")


class AdminUserToolUsageTests(unittest.TestCase):
    def test_admin_usage_collapsible_panel_contract_is_scoped_and_accessible(self) -> None:
        template = (ROOT / "templates" / "admin_usage.html").read_text(encoding="utf-8")

        self.assertEqual(template.count("data-admin-usage-collapsible"), 2)
        self.assertEqual(template.count("data-admin-usage-collapse-toggle"), 2)
        self.assertEqual(template.count("data-admin-usage-collapse-content"), 2)
        self.assertIn('data-admin-usage-preference-scope="{{ g.auth_user.id if g.auth_user else \'anonymous\' }}"', template)
        self.assertIn('data-admin-usage-collapse-key="action-site-analytics"', template)
        self.assertIn('data-admin-usage-collapse-key="dingtalk-usage-dashboard"', template)
        self.assertIn('aria-controls="admin-site-analytics-content"', template)
        self.assertIn('aria-controls="admin-dingtalk-usage-content"', template)

    def test_admin_usage_collapse_script_persists_and_rebinds(self) -> None:
        script = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        styles = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")

        self.assertIn('adminUsageCollapseStoragePrefix = "alashow-admin-usage-collapse-v1"', script)
        self.assertIn("window.localStorage.getItem(adminUsageCollapseStorageKey(root))", script)
        self.assertIn("window.localStorage.setItem(", script)
        self.assertIn("portal.bindAdminUsageCollapsibles = bindAdminUsageCollapsibles", script)
        self.assertIn("window.AlashowPortal?.bindAdminUsageCollapsibles?.(document)", script)
        self.assertIn('window.addEventListener("storage"', script)
        self.assertIn(".admin-panel[data-admin-usage-collapsible].is-collapsed .admin-panel-head", styles)

    def test_matrix_aggregates_full_history_by_stable_user_and_tool(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "analytics.db"
            base = {
                "db_path": db_path,
                "route": "/run/example",
                "source_kind": "official",
                "duration_ms": 10,
                "upload_count": 1,
                "output_names": ["result.xlsx"],
            }
            log_tool_run(
                **base,
                actor={"id": 7, "username": "buyer", "display_name": "采购员", "department_id": "purchase"},
                tool_key="tool-a",
                tool_name="工具 A",
                status="success",
            )
            log_tool_run(
                **base,
                actor={"id": 7, "username": "buyer", "display_name": "采购员新名", "department_id": "purchase"},
                tool_key="tool-a",
                tool_name="工具 A",
                status="failed",
            )
            log_tool_run(
                **base,
                actor={"id": 7, "username": "buyer", "display_name": "采购员新名", "department_id": "purchase"},
                tool_key="tool-b",
                tool_name="工具 B",
                status="success",
            )
            log_tool_run(
                **base,
                actor={"id": 8, "username": "quality", "display_name": "质检员", "department_id": "quality"},
                tool_key="tool-a",
                tool_name="工具 A",
                status="success",
            )

            rows = user_tool_usage_matrix(db_path, recent_since=0)

        self.assertEqual(len(rows), 3)
        buyer_tool_a = next(row for row in rows if row["user_id"] == 7 and row["tool_key"] == "tool-a")
        self.assertEqual(buyer_tool_a["display_name"], "采购员新名")
        self.assertEqual(buyer_tool_a["total_runs"], 2)
        self.assertEqual(buyer_tool_a["success_runs"], 1)
        self.assertEqual(buyer_tool_a["failed_runs"], 1)
        self.assertEqual(buyer_tool_a["recent_runs"], 2)

    def test_selected_user_or_tool_includes_zero_usage_rows(self) -> None:
        deps = _UsageDeps()
        raw_rows = [
            {
                "user_id": 7,
                "username": "buyer",
                "display_name": "旧名字",
                "department_id": "purchase",
                "tool_key": "tool-a",
                "tool_name": "旧工具名",
                "source_kind": "official",
                "total_runs": 3,
                "success_runs": 2,
                "failed_runs": 1,
                "recent_runs": 1,
                "last_used_at": 100,
            }
        ]
        users = [
            {"id": 7, "username": "buyer", "display_name": "采购员", "department_id": "purchase"},
            {"id": 8, "username": "quality", "display_name": "质检员", "department_id": "quality"},
        ]
        tool_lookup = {
            "tool-a": {"catalog_key": "tool-a", "name": "工具 A"},
            "tool-b": {"catalog_key": "tool-b", "name": "工具 B"},
        }

        selected_user_rows = build_user_tool_usage_rows(
            raw_rows,
            tool_lookup=tool_lookup,
            users=users,
            deps=deps,
            selected_user="7",
        )
        self.assertEqual({row["catalog_key"] for row in selected_user_rows}, {"tool-a", "tool-b"})
        self.assertEqual(next(row for row in selected_user_rows if row["catalog_key"] == "tool-b")["total_runs"], 0)
        self.assertEqual(next(row for row in selected_user_rows if row["catalog_key"] == "tool-a")["user_name"], "采购员")

        selected_tool_rows = build_user_tool_usage_rows(
            raw_rows,
            tool_lookup=tool_lookup,
            users=users,
            deps=deps,
            selected_tool="tool-a",
        )
        self.assertEqual({row["user_filter_key"] for row in selected_tool_rows}, {"7", "8"})
        self.assertEqual(next(row for row in selected_tool_rows if row["user_filter_key"] == "8")["total_runs"], 0)

    def test_admin_usage_context_exposes_filtered_matrix_and_pagination(self) -> None:
        app = Flask(__name__)
        app.add_url_rule("/admin/usage", endpoint="admin_usage", view_func=lambda: "")
        app.add_url_rule(
            "/admin/usage/dingtalk-dashboard",
            endpoint="admin_dingtalk_usage_dashboard",
            view_func=lambda: "",
        )
        app.add_url_rule(
            "/admin/usage/dingtalk-dashboard.json",
            endpoint="admin_dingtalk_usage_dashboard_api",
            view_func=lambda: "",
        )
        app.add_url_rule(
            "/admin/usage/dingtalk-dashboard/send",
            endpoint="admin_send_dingtalk_usage_dashboard",
            view_func=lambda: "",
        )
        users = [{"id": 7, "username": "buyer", "display_name": "采购员", "department_id": "purchase"}]
        tools = [
            {"catalog_key": "tool-a", "name": "工具 A", "department_id": "purchase", "department_name": "采购"},
            {"catalog_key": "tool-b", "name": "工具 B", "department_id": "quality", "department_name": "质检"},
        ]
        deps = SimpleNamespace(
            ensure_analytics_db=lambda: Path("/unused/analytics.db"),
            ensure_auth_store=lambda: Path("/unused/users.db"),
            list_tool_run_events=lambda *args, **kwargs: [],
            script_directory=lambda: {},
            catalog_entries=lambda *args, **kwargs: tools,
            catalog_key_for_tool_run=lambda tool_key, source_kind: str(tool_key or ""),
            decode_json_text=lambda value, fallback: fallback,
            safe_error_summary=lambda value: str(value or ""),
            department_name_by_id=_UsageDeps.department_name_by_id,
            catalog_usage_stats=lambda events: {},
            user_usage_summary=lambda db_path: [],
            user_tool_usage_matrix=lambda *args, **kwargs: [],
            list_users=lambda db_path: users,
            departments=[{"id": "purchase", "name": "采购"}],
            dingtalk_usage_bot_config=lambda: SimpleNamespace(ready=False, webhook="", enabled=False),
            dingtalk_usage_dashboard_log_path=Path("/unused/usage-dashboard.jsonl"),
            external_url_for=lambda endpoint: f"https://tools.example/{endpoint}",
            site_analytics_summary=lambda: {},
        )

        with app.test_request_context("/admin/usage?usage_user=7"):
            context = _admin_usage_context(deps)

        self.assertEqual(context["selected_usage_user"], "7")
        self.assertEqual(context["user_tool_usage_total"], 2)
        self.assertEqual(context["user_tool_usage_pagination"]["total"], 2)
        self.assertEqual({row["catalog_key"] for row in context["user_tool_usage"]}, {"tool-a", "tool-b"})
        self.assertTrue(all(row["total_runs"] == 0 for row in context["user_tool_usage"]))


if __name__ == "__main__":
    unittest.main()
