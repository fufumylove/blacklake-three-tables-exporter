from __future__ import annotations

import unittest
from pathlib import Path

from flask import Flask, render_template


ROOT = Path(__file__).resolve().parents[1]


def _usage() -> dict[str, object]:
    return {
        "scene": "整理一批业务文件。",
        "inputs": ["上传正确格式的源文件。"],
        "steps": ["选择文件。", "开始运行。"],
        "outputs": ["下载生成结果。"],
        "notes": ["必要时核对结果。"],
    }


def _base_tool() -> dict[str, object]:
    return {
        "id": "customs",
        "name": "海关单汇总",
        "status": "已上线",
        "summary": "上传一批海关单 PDF，生成 Excel 汇总。",
        "department_id": "finance",
        "department_name": "财务类",
        "route": "/tools/customs",
        "run_route": "/run/customs",
        "button_label": "生成海关单汇总",
        "output_tags": ["汇总", "PDF -> Excel"],
    }


def _template_context(tool: dict[str, object]) -> dict[str, object]:
    return {
        "tool": tool,
        "tool_usage": _usage(),
        "tool_nav_items": [
            {
                "order": "01",
                "name": "海关单汇总",
                "status": "已上线",
                "route": "/tools/customs",
                "department_id": "finance",
            },
            {
                "order": "02",
                "name": "国内发票汇总",
                "status": "已上线",
                "route": "/tools/domestic",
                "department_id": "finance",
            },
            {
                "order": "03",
                "name": "订单导入",
                "status": "已上线",
                "route": "/tools/order-import",
                "department_id": "data",
            },
        ],
        "company_name": "阿拉秀",
        "portal_title": "工具站",
        "auth_user": None,
        "auth_is_admin": False,
    }


class StandardToolTemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        app = Flask(
            __name__,
            template_folder=str(ROOT / "templates"),
            static_folder=str(ROOT / "static"),
            static_url_path="/static",
        )
        app.config.update(TESTING=True, SECRET_KEY="standard-tool-template-test")

        app.add_url_rule("/", endpoint="index", view_func=lambda: "index")
        app.add_url_rule(
            "/departments/<department_id>",
            endpoint="department_page",
            view_func=lambda department_id: department_id,
        )
        app.add_url_rule("/favicon.ico", endpoint="favicon", view_func=lambda: "favicon")
        for endpoint in (
            "account_workbench",
            "account_history",
            "admin_users",
            "account_password",
            "logout",
            "login",
        ):
            app.add_url_rule(
                f"/_stub/{endpoint}",
                endpoint=endpoint,
                view_func=lambda endpoint=endpoint: endpoint,
                methods=["GET", "POST"],
            )

        @app.get("/preview/<variant>")
        def preview(variant: str):
            tool = _base_tool()
            if variant == "official":
                tool.update(
                    {
                        "source_kind": "official",
                        "input_label": "选择海关单 PDF 文件或整批文件夹",
                        "input_tip": "支持一次选择多个 PDF。",
                    }
                )
            elif variant == "single-file":
                tool.update(
                    {
                        "id": "script-tool-bom",
                        "name": "BOM转换",
                        "route": "/script-tools/bom",
                        "run_route": "/run-script/bom",
                        "source_kind": "script_tool",
                        "button_label": "开始转换",
                        "fields": [
                            {
                                "kind": "file",
                                "name": "source_file",
                                "label": "BOM 文件",
                                "accept": ".xlsx",
                                "required": True,
                            }
                        ],
                    }
                )
            elif variant == "multi-field":
                tool.update(
                    {
                        "id": "script-tool-order-update",
                        "name": "订单更新（快速版）",
                        "route": "/script-tools/order-update",
                        "run_route": "/run-script/order-update",
                        "source_kind": "script_tool",
                        "button_label": "开始更新",
                        "fields": [
                            {
                                "kind": "file",
                                "name": "purchase_file",
                                "label": "订单文件",
                                "accept": ".xlsx",
                                "required": True,
                            },
                            {
                                "kind": "files",
                                "name": "shipment_files",
                                "label": "出货文件",
                                "accept": ".xlsx",
                                "required": True,
                            },
                            {
                                "kind": "text",
                                "name": "purchasers",
                                "label": "采购员",
                                "default": "Jack",
                                "placeholder": "多个采购员用逗号分隔",
                            },
                            {
                                "kind": "text_multiline",
                                "name": "notes",
                                "label": "补充说明",
                                "default": "",
                                "placeholder": "可选",
                            },
                        ],
                    }
                )
            else:
                return "unknown variant", 404
            return render_template("tool.html", **_template_context(tool))

        cls.app = app
        cls.client = app.test_client()

    def test_official_upload_keeps_route_and_upload_contract(self) -> None:
        response = self.client.get("/preview/official")
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('<body class="standard-tool-page">', html)
        self.assertIn('action="/run/customs"', html)
        self.assertIn('name="files"', html)
        self.assertIn('name="folder_name"', html)
        self.assertIn("data-download-progress-form", html)
        self.assertIn("data-progress-file-input", html)
        self.assertIn("选择海关单 PDF 文件或整批文件夹", html)
        self.assertIn("支持一次选择多个 PDF。", html)

    def test_primary_form_precedes_collapsed_help_and_global_sidebar_is_visible(self) -> None:
        html = self.client.get("/preview/official").get_data(as_text=True)

        self.assertLess(html.index("standard-tool-form"), html.index("standard-tool-usage"))
        self.assertIn('class="tool-sidebar tool-sidebar-compact tool-directory-sidebar"', html)
        self.assertIn('aria-label="工具页面导航"', html)
        self.assertIn('href="/departments/finance"', html)
        self.assertIn("返回财务类工具", html)
        self.assertIn("工作台首页", html)
        self.assertIn('aria-label="全部工具"', html)
        self.assertIn('href="/#section-all-tools"', html)
        self.assertIn("查看全部工具", html)
        self.assertIn("订单导入", html)
        self.assertIn('aria-current="page"', html)
        self.assertIn('<details class="usage-card usage-card-collapsible standard-tool-usage">', html)
        self.assertNotIn('class="hero hero-compact', html)
        self.assertNotIn('class="standard-tool-switcher', html)

    def test_single_file_script_keeps_required_file_field(self) -> None:
        html = self.client.get("/preview/single-file").get_data(as_text=True)

        self.assertIn('action="/run-script/bom"', html)
        self.assertIn('type="file" name="source_file"', html)
        self.assertIn('accept=".xlsx"', html)
        self.assertIn("required", html)
        self.assertIn("standard-tool-fields", html)

    def test_multi_field_script_keeps_file_text_and_multiline_fields(self) -> None:
        html = self.client.get("/preview/multi-field").get_data(as_text=True)

        self.assertIn('action="/run-script/order-update"', html)
        self.assertIn('name="purchase_file"', html)
        self.assertIn('name="shipment_files"', html)
        self.assertIn("multiple", html)
        self.assertIn('type="text" name="purchasers" value="Jack"', html)
        self.assertIn('name="notes" placeholder="可选"', html)
        self.assertLess(html.index("standard-tool-form"), html.index("standard-tool-usage"))

    def test_styles_are_scoped_and_include_responsive_breakpoints(self) -> None:
        styles = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")

        self.assertIn(".standard-tool-page .page-shell", styles)
        self.assertIn(".standard-tool-fields", styles)
        self.assertIn(".tool-context-nav", styles)
        self.assertIn(".tool-directory-sidebar__all", styles)
        self.assertIn("@media (max-width: 920px)", styles)
        self.assertIn("@media (max-width: 640px)", styles)

    def test_nonstandard_tool_pages_use_the_same_directory_sidebar(self) -> None:
        for template_name in (
            "assistant.html",
            "design_brainstorm.html",
            "excel_compressor.html",
            "formula_simplifier.html",
            "paper_grid_transfer.html",
            "salary_reconcile.html",
        ):
            with self.subTest(template=template_name):
                template = (ROOT / "templates" / template_name).read_text(encoding="utf-8")
                self.assertIn("tool_directory_sidebar(tool, tool_nav_items)", template)
                self.assertIn("20260902-tool-sidebar-", template)

    def test_full_workspace_pages_use_docked_directory_sidebar(self) -> None:
        for template_name in (
            "ai_sales_development.html",
        ):
            with self.subTest(template=template_name):
                template = (ROOT / "templates" / template_name).read_text(encoding="utf-8")
                self.assertIn("tool_directory_sidebar(", template)
                self.assertIn("tool-directory-docked-page", template)
                self.assertIn("tool-app-directory-sidebar", template)
                self.assertIn("20260902-tool-sidebar-", template)

        macro = (ROOT / "templates" / "_tool_macros.html").read_text(encoding="utf-8")
        self.assertIn("current_tool.route|default(request.path, true)", macro)

        styles = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertIn("body.tool-directory-docked-page", styles)

    def test_packaging_approval_keeps_its_own_navigation_without_global_directory_sidebar(self) -> None:
        template = (ROOT / "templates" / "packaging_approval.html").read_text(encoding="utf-8")

        self.assertNotIn("tool_directory_sidebar", template)
        self.assertNotIn("tool-directory-docked-page", template)
        self.assertNotIn("tool-app-directory-sidebar", template)
        self.assertIn('class="proof-home-rail"', template)

    def test_active_directory_item_is_revealed_inside_the_sidebar(self) -> None:
        script = (ROOT / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('querySelectorAll(".tool-directory-sidebar, .tool-layout > .tool-sidebar")', script)
        self.assertIn("list.scrollLeft +=", script)
        self.assertIn("list.scrollTop +=", script)

    def test_mobile_gate_fails_on_console_errors_and_clipped_actions(self) -> None:
        script = (ROOT / "tests" / "visual_baseline" / "capture_mobile_usability.mjs").read_text(encoding="utf-8")

        self.assertIn("result.clippedActionCount > 0", script)
        self.assertIn("result.consoleErrors.length > 0", script)


if __name__ == "__main__":
    unittest.main()
