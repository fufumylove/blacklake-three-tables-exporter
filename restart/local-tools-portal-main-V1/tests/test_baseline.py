from __future__ import annotations

import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill


from tests import ISOLATED_ROOT

import app as portal_app  # noqa: E402
from auth_store import ROLE_ADMIN, ROLE_USER, create_user  # noqa: E402
from catalog.official_tools import TOOL_CATALOG as OFFICIAL_TOOL_CATALOG  # noqa: E402
from catalog.renderers import TOOL_RENDERERS  # noqa: E402
from portal_tools.admin_console.routes import (  # noqa: E402
    AdminManagementRouteDeps,
    AdminObservationRouteDeps,
    register_admin_management_routes,
    register_admin_observation_routes,
)
from portal_tools.assistant_guidance import guess_file_guides  # noqa: E402
from portal_tools.ai_sales_development.routes import (  # noqa: E402
    AiSalesDevelopmentDeps,
    create_ai_sales_development_blueprint,
)
from portal_tools.ai_sales_development.store import (  # noqa: E402
    ensure_store as ensure_ai_sales_development_store,
)
from portal_tools.changxiang_sales_import.routes import (  # noqa: E402
    ChangxiangSalesImportRouteDeps,
    register_changxiang_sales_import_routes,
)
from portal_tools.changxiang_sales_import.service import (  # noqa: E402
    ChangxiangSalesImportRuntimeDeps,
    ChangxiangSalesImportViewModelDeps,
    build_changxiang_customer_map_view_model,
    build_changxiang_sales_import_view_model,
    build_changxiang_target_map_view_model,
)
from portal_tools.design_brainstorm.routes import (  # noqa: E402
    DesignBrainstormDeps,
    create_design_brainstorm_blueprint,
)
from portal_tools.design_brainstorm.store import ensure_store as ensure_design_brainstorm_store  # noqa: E402
from portal_tools.dingtalk.control import (  # noqa: E402
    read_dingtalk_bot_runtime_state,
    write_dingtalk_bot_runtime_state,
)
from portal_tools.dingtalk.notifier import DingTalkBotConfig  # noqa: E402
from portal_tools.dingtalk.todo import DingTalkTodoConfig  # noqa: E402
from portal_tools.packaging_approval.notifications import (  # noqa: E402
    _ensure_packaging_approval_reminder_scheduler_started,
    _packaging_approval_notify_dingtalk,
    _packaging_approval_sync_dingtalk_todos,
)
from portal_tools.packaging_approval.routes import register_packaging_approval_workflow_routes  # noqa: E402
from portal_tools.packaging_approval.workflow import (  # noqa: E402
    PackagingApprovalWorkflowPorts,
    PackagingApprovalWorkflowService,
)
from portal_tools.packaging_approval.view_model import (  # noqa: E402
    _packaging_approval_personal_todo_home_view,
    _packaging_approval_project_view,
    _packaging_approval_view_model,
)
from portal_tools.ecosurety_components.routes import (  # noqa: E402
    EcosuretyComponentsRouteDeps,
    register_ecosurety_components_routes,
)
from portal_tools.finance.routes import FinanceToolRouteDeps, register_finance_tool_routes  # noqa: E402
from portal_tools.miscellaneous.routes import (  # noqa: E402
    MiscellaneousRouteDeps,
    register_miscellaneous_routes,
)
from portal_tools.label_splitter.routes import (  # noqa: E402
    LabelSplitterRouteDeps,
    register_label_splitter_routes,
)
from portal_tools.label_splitter.service import (  # noqa: E402
    LabelSplitterRuntimeDeps,
    LabelSplitterViewModelDeps,
    build_label_splitter_view_model,
)
from portal_tools.materials_erp.routes import (  # noqa: E402
    MaterialsErpRouteDeps,
    register_materials_erp_routes,
)
from portal_tools.materials_erp.service import (  # noqa: E402
    MaterialsErpOperationDeps,
    record_materials_erp_operation,
)
from portal_tools.materials_erp.view_model import (  # noqa: E402
    MaterialsErpViewModelDeps,
    build_materials_erp_view_model,
)
from portal_tools.product_library.routes import (  # noqa: E402
    ProductLibraryRouteDeps,
    register_product_library_routes,
)
from portal_tools.product_library.importer import (  # noqa: E402
    ProductLibraryImportDeps,
    import_product_library_from_workbook,
)
from portal_tools.product_library.inbox import (  # noqa: E402
    ProductLibraryInboxSaveResult,
    save_product_library_inbox_files,
)
from portal_tools.product_library.permissions import (  # noqa: E402
    ProductLibraryPermissionDeps,
    product_library_can_edit,
    product_library_editor_map,
)
from portal_tools.product_library.view_model import (  # noqa: E402
    ProductLibraryViewModelDeps,
    build_product_library_view_model,
)
from portal_tools.purchase.routes import PurchaseToolRouteDeps, register_purchase_tool_routes  # noqa: E402
from portal_tools.purchase.service import (  # noqa: E402
    PurchaseInboundRuntimeDeps,
    PurchaseInboundViewModelDeps,
    build_purchase_inbound_view_model,
    build_purchase_supplier_address_view_model,
    build_purchase_supplier_map_view_model,
)
from portal_tools.salary_reconcile.routes import (  # noqa: E402
    SalaryReconcileRouteDeps,
    build_salary_reconcile_view_model,
    register_salary_reconcile_routes,
)
from portal_tools.quality.routes import (  # noqa: E402
    QualityAiRouteDeps,
    QualityToolRouteDeps,
    register_quality_ai_routes,
    register_quality_tool_routes,
)
from portal_tools.quality.service import (  # noqa: E402
    InspectionSpotRuntimeDeps,
    InspectionSpotViewModelDeps,
    QualityChecklistSpecJobDeps,
    QualityChecklistSpecViewModelDeps,
    QualityChecklistSpecWorkerDeps,
    QualityTranslationJobDeps,
    QualityTranslationViewModelDeps,
    QualityTranslationWorkerDeps,
    build_inspection_spot_auditors_view_model,
    build_inspection_spot_report_view_model,
    build_quality_checklist_spec_agent_view_model,
    build_quality_translation_agent_view_model,
)
from processors import build_inspection_application_merge_workbook_bytes  # noqa: E402


SNAPSHOT_PATH = Path(__file__).with_name("route_snapshot.json")
_TEST_USER_ID: int | None = None


def _route_snapshot() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for rule in portal_app.app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        rows.append(
            {
                "rule": rule.rule,
                "endpoint": rule.endpoint,
                "methods": sorted(method for method in rule.methods if method not in {"HEAD", "OPTIONS"}),
            }
        )
    return sorted(rows, key=lambda item: (str(item["rule"]), str(item["endpoint"]), ",".join(item["methods"])))


def _workbook_upload_buffer(rows: list[list[object]], sheet_name: str = "Sheet1") -> io.BytesIO:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = sheet_name
    for row in rows:
        worksheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    buffer.seek(0)
    return buffer


class PortalBaselineTest(unittest.TestCase):
    def setUp(self) -> None:
        portal_app.initialize_application_runtime()
        portal_app.app.testing = True
        self.client = portal_app.app.test_client()

    def _login_as_admin(self) -> None:
        global _TEST_USER_ID
        if _TEST_USER_ID is None:
            user = create_user(
                portal_app.AUTH_DB_PATH,
                username="baseline_admin",
                password="baseline-password",
                role=ROLE_ADMIN,
                display_name="Baseline Admin",
            )
            _TEST_USER_ID = int(user["id"])
        with self.client.session_transaction() as session:
            session[portal_app.AUTH_SESSION_USER_ID_KEY] = _TEST_USER_ID
            session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

    def test_health_endpoint(self) -> None:
        response = self.client.get("/health")

        # This test imports the receiver app without running the explicit
        # worker bootstrap.  Readiness must therefore fail closed.
        self.assertEqual(response.status_code, 503)
        payload = response.get_json()
        self.assertFalse(payload["ok"])
        self.assertNotIn("changxiang_detail_jobs", payload["workers"])
        self.assertIn("quality_jobs", payload["workers"])

    def test_failed_script_shows_reason_without_downloading_partial_output(self) -> None:
        with tempfile.TemporaryDirectory(prefix="failed-script-download-") as tmpdir:
            run_root = Path(tmpdir)
            partial_output = run_root / "outputs" / "partial.xlsx"
            partial_output.parent.mkdir(parents=True)
            partial_output.write_bytes(b"incomplete workbook")
            script = {
                "filename": "BOM转换.py",
                "relative_path": "BOM转换.py",
                "adapter": {
                    "fields": [
                        {
                            "name": "source_file",
                            "kind": "file",
                            "label": "BOM 文件",
                        }
                    ]
                },
            }
            manifest = {
                "ok": False,
                "stdout": "",
                "stderr": "PermissionError: Permission denied",
                "messages": [],
                "exception": "脚本退出码不为 0: 1",
                "new_files": ["outputs/partial.xlsx"],
            }

            with portal_app.app.test_request_context("/script-tools/bom/run"):
                response = portal_app._build_download_response(script, run_root, manifest)

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.mimetype, "text/html")
            self.assertNotIn("Content-Disposition", response.headers)
            response_text = response.get_data(as_text=True)
            self.assertIn("运行失败", response_text)
            self.assertIn("Permission denied", response_text)
            self.assertNotEqual(response.data, partial_output.read_bytes())

    def test_route_snapshot_matches(self) -> None:
        expected = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))

        self.assertEqual(expected, _route_snapshot())

    def test_script_tool_run_get_returns_to_tool_page_without_execution(self) -> None:
        self._login_as_admin()
        script_id = "script-15f586631619"
        run_path = f"/script-tools/{script_id}/run"
        tool_path = f"/script-tools/{script_id}"
        fallback_message = "运行地址不能直接打开，已返回工具页面。请重新选择文件或填写参数后运行。"

        with (
            patch.object(portal_app, "_set_audit_context") as set_audit_context,
            patch.object(portal_app, "_collect_script_field_values") as collect_fields,
            patch.object(portal_app, "_run_script_entry") as run_script_entry,
        ):
            get_response = self.client.get(run_path, follow_redirects=True)
            head_response = self.client.head(run_path)

        self.assertEqual(get_response.status_code, 200)
        self.assertEqual(len(get_response.history), 1)
        self.assertEqual(get_response.history[0].status_code, 302)
        self.assertEqual(get_response.history[0].headers["Location"], tool_path)
        self.assertIn("KMART订单核对", get_response.get_data(as_text=True))
        self.assertIn(fallback_message, get_response.get_data(as_text=True))
        self.assertEqual(head_response.status_code, 302)
        self.assertEqual(head_response.headers["Location"], tool_path)
        set_audit_context.assert_not_called()
        collect_fields.assert_not_called()
        run_script_entry.assert_not_called()

    def test_script_tool_run_get_still_requires_login(self) -> None:
        self._login_as_admin()
        with self.client.session_transaction() as session:
            session.clear()

        run_path = "/script-tools/script-15f586631619/run"
        response = self.client.get(run_path)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].startswith("/login?next="))
        self.assertIn(run_path, unquote(response.headers["Location"]))

    def test_script_tool_run_post_keeps_execution_path(self) -> None:
        self._login_as_admin()
        script_id = "script-15f586631619"
        expected_response = portal_app.app.response_class("post-ok", status=201)
        collected_fields = {"kmart_order": "input.xlsx"}

        with (
            patch.object(portal_app, "_set_audit_context") as set_audit_context,
            patch.object(portal_app, "_collect_script_field_values", return_value=collected_fields) as collect_fields,
            patch.object(portal_app, "_run_script_entry", return_value=expected_response) as run_script_entry,
        ):
            response = self.client.post(f"/script-tools/{script_id}/run")

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_data(as_text=True), "post-ok")
        set_audit_context.assert_called_once_with(
            tool_key=script_id,
            tool_name="KMART订单核对",
            source_kind="script_tool",
        )
        collect_fields.assert_called_once()
        run_script_entry.assert_called_once()
        self.assertIs(run_script_entry.call_args.args[1], collected_fields)

    def test_feature_packages_collect_related_modules(self) -> None:
        root_files = {
            "changxiang_client.py",
            "changxiang_feature_basic.py",
            "changxiang_feature_business.py",
            "changxiang_feature_reports.py",
            "changxiang_image_importer.py",
            "changxiang_module_specs.py",
            "dingtalk_control.py",
            "dingtalk_notifier.py",
            "dingtalk_todo.py",
            "design_brainstorm_routes.py",
            "design_brainstorm_store.py",
        }
        for filename in root_files:
            with self.subTest(filename=filename):
                self.assertFalse((Path(portal_app.BASE_DIR) / filename).exists())

        self.assertEqual(DingTalkBotConfig.__module__, "portal_tools.dingtalk.notifier")
        self.assertEqual(DingTalkTodoConfig.__module__, "portal_tools.dingtalk.todo")
        self.assertEqual(read_dingtalk_bot_runtime_state.__module__, "portal_tools.dingtalk.control")
        self.assertEqual(write_dingtalk_bot_runtime_state.__module__, "portal_tools.dingtalk.control")
        self.assertEqual(DesignBrainstormDeps.__module__, "portal_tools.design_brainstorm.routes")
        self.assertEqual(create_design_brainstorm_blueprint.__module__, "portal_tools.design_brainstorm.routes")
        self.assertEqual(ensure_design_brainstorm_store.__module__, "portal_tools.design_brainstorm.store")
        self.assertEqual(AiSalesDevelopmentDeps.__module__, "portal_tools.ai_sales_development.routes")
        self.assertEqual(
            create_ai_sales_development_blueprint.__module__,
            "portal_tools.ai_sales_development.routes",
        )
        self.assertEqual(
            ensure_ai_sales_development_store.__module__,
            "portal_tools.ai_sales_development.store",
        )
        self.assertEqual(_packaging_approval_notify_dingtalk.__module__, "portal_tools.packaging_approval.notifications")
        self.assertEqual(_packaging_approval_sync_dingtalk_todos.__module__, "portal_tools.packaging_approval.notifications")
        self.assertEqual(
            _ensure_packaging_approval_reminder_scheduler_started.__module__,
            "portal_tools.packaging_approval.notifications",
        )
        self.assertEqual(_packaging_approval_project_view.__module__, "portal_tools.packaging_approval.view_model")
        self.assertEqual(_packaging_approval_view_model.__module__, "portal_tools.packaging_approval.view_model")
        self.assertEqual(
            _packaging_approval_personal_todo_home_view.__module__,
            "portal_tools.packaging_approval.view_model",
        )
        self.assertEqual(
            register_packaging_approval_workflow_routes.__module__,
            "portal_tools.packaging_approval.routes",
        )
        self.assertTrue(hasattr(PackagingApprovalWorkflowPorts, "__dataclass_fields__"))
        self.assertEqual(
            PackagingApprovalWorkflowService.__module__,
            "portal_tools.packaging_approval.workflow",
        )
        for endpoint in (
            "create_packaging_approval_project_route",
            "add_packaging_approval_version_route",
            "set_packaging_approval_decision_route",
            "archive_packaging_approval_project_route",
            "set_packaging_approval_participants_route",
            "withdraw_packaging_approval_decision_route",
            "send_packaging_approval_to_customer_route",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(
                    portal_app.app.view_functions[endpoint].__module__,
                    "portal_tools.packaging_approval.routes",
                )

    def test_required_endpoints_exist(self) -> None:
        endpoints = {rule.endpoint for rule in portal_app.app.url_map.iter_rules()}

        required = {
            "tool_page",
            "run_customs",
            "run_domestic",
            "run_pdf_to_excel",
            "run_excel_header_merge",
            "run_paper_grid_transfer",
            "run_formula_simplifier",
            "run_process_performance_merge",
            "run_excel_compressor",
            "run_quality_translation_agent",
            "start_quality_translation_job",
            "packaging_approval_home",
            "changxiang_ai_query_standalone",
            "materials_erp_home",
            "design_brainstorm.home",
            "ai_sales_development.home",
        }
        self.assertTrue(required.issubset(endpoints), sorted(required - endpoints))

    def test_tool_catalog_integrity(self) -> None:
        tool_ids = [str(tool.get("id") or "") for tool in portal_app.TOOL_CATALOG]

        self.assertIs(portal_app.TOOL_CATALOG, OFFICIAL_TOOL_CATALOG)
        self.assertEqual(len(tool_ids), 46)
        self.assertEqual(len(tool_ids), len(set(tool_ids)))
        self.assertEqual(set(tool_ids), set(portal_app.TOOL_MAP))
        self.assertEqual(
            portal_app.TOOL_MAP["design_brainstorm"].get("entry_endpoint"),
            "design_brainstorm.home",
        )
        self.assertEqual(
            portal_app.TOOL_MAP["ai_sales_development"].get("entry_endpoint"),
            "ai_sales_development.home",
        )
        self.assertEqual(
            portal_app.TOOL_MAP["ai_sales_development"].get("department"),
            "sales",
        )
        self.assertEqual(
            portal_app.TOOL_MAP["changxiang_ai_query"].get("department"),
            "data",
        )
        self.assertEqual(
            portal_app.TOOL_MAP["changxiang_ai_query"].get("department_id"),
            "data",
        )
        self.assertEqual(
            portal_app.TOOL_MAP["changxiang_ai_query"].get("department_name"),
            "数据",
        )
        self.assertEqual(
            portal_app.TOOL_MAP["changxiang_ai_query"].get("entry_endpoint"),
            "changxiang_ai_query_standalone",
        )
        self.assertEqual(
            portal_app.TOOL_MAP["changxiang_ai_query"].get("department"),
            "data",
        )





    def test_tool_renderer_registry_covers_known_kinds(self) -> None:
        catalog_kinds = {
            str(tool.get("kind") or "")
            for tool in portal_app.TOOL_CATALOG
            if str(tool.get("kind") or "").strip()
        }

        self.assertTrue(catalog_kinds.issubset(set(TOOL_RENDERERS)), sorted(catalog_kinds - set(TOOL_RENDERERS)))

    def test_ai_sales_development_catalog_renderer_and_redirect_closed_loop(self) -> None:
        tool = portal_app.TOOL_MAP["ai_sales_development"]
        renderer = TOOL_RENDERERS["ai_sales_development"]

        self.assertEqual(tool.get("department"), "sales")
        self.assertEqual(tool.get("entry_endpoint"), "ai_sales_development.home")
        self.assertEqual(renderer.redirect_endpoint, "ai_sales_development.home")

        self._login_as_admin()
        page = self.client.get("/tools/ai_sales_development")
        self.assertEqual(page.status_code, 302)
        self.assertEqual(page.headers.get("Location"), "/ai-sales-development")

        home = self.client.get("/ai-sales-development")
        self.assertEqual(home.status_code, 200)
        page_text = home.get_data(as_text=True)
        self.assertIn("AI 外贸开发", page_text)
        self.assertIn("所有外部自动化默认关闭", page_text)
        self.assertIn("ai_sales_development.css", page_text)

    def test_quality_translation_catalog_renderer_and_redirect_closed_loop(self) -> None:
        tool = portal_app.TOOL_MAP["quality_translation_agent"]
        renderer = TOOL_RENDERERS["quality_translation_agent"]

        self.assertEqual(tool.get("department"), "quality")
        self.assertEqual(tool.get("run_endpoint"), "run_quality_translation_agent")
        self.assertEqual(renderer.template, "translation_agent.html")
        self.assertEqual(renderer.context_key, "translation_agent")
        self.assertEqual(renderer.view_model, "quality_translation_agent")

        self._login_as_admin()
        with self.client.session_transaction() as session:
            session.clear()
        anonymous = self.client.get("/tools/quality_translation_agent")
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn("/login", anonymous.headers.get("Location", ""))

        self._login_as_admin()
        page = self.client.get("/tools/quality_translation_agent")
        self.assertEqual(page.status_code, 200)
        page_text = page.get_data(as_text=True)
        self.assertIn("英文 PDF 翻译", page_text)
        self.assertIn('data-start-route="/api/quality-translation/jobs"', page_text)
        self.assertIn('action="/run/quality-translation-agent"', page_text)
        self.assertIn("高级翻译设置（可选）", page_text)
        self.assertLess(page_text.index("data-translation-agent-form"), page_text.index("当前模式"))
        self.assertLess(page_text.index("data-translation-submit"), page_text.index("高级翻译设置（可选）"))
        self.assertIn("translation-readiness", page_text)
        self.assertIn("当前未配置可用翻译模型", page_text)
        self.assertIn('data-translation-submit aria-describedby="translation-readiness" disabled', page_text)
        self.assertIn("20260714-translation-toolbar-2", page_text)

        app_js = (Path(portal_app.__file__).resolve().parent / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('document.body.classList.contains("translation-agent-page")', app_js)

        missing_download = self.client.get("/api/quality-translation/jobs/not-a-job/download")
        self.assertEqual(missing_download.status_code, 302)
        self.assertIn("/tools/quality_translation_agent", missing_download.headers.get("Location", ""))
        redirected_page = self.client.get(missing_download.headers["Location"])
        self.assertEqual(redirected_page.status_code, 200)
        self.assertIn("英文 PDF 翻译", redirected_page.get_data(as_text=True))

    def test_finance_routes_use_module_with_bare_endpoints(self) -> None:
        self.assertTrue(callable(register_finance_tool_routes))
        self.assertTrue(hasattr(FinanceToolRouteDeps, "__dataclass_fields__"))
        self.assertEqual(portal_app.app.view_functions["run_customs"].__module__, "portal_tools.finance.routes")
        self.assertEqual(portal_app.app.view_functions["run_domestic"].__module__, "portal_tools.finance.routes")
        self.assertEqual(portal_app.app.view_functions["run_pdf_to_excel"].__module__, "portal_tools.finance.routes")
        self.assertEqual(portal_app.app.view_functions["run_excel_header_merge"].__module__, "portal_tools.finance.routes")

    def test_miscellaneous_routes_use_module_with_bare_endpoints(self) -> None:
        self.assertTrue(callable(register_miscellaneous_routes))
        self.assertTrue(hasattr(MiscellaneousRouteDeps, "__dataclass_fields__"))
        self.assertEqual(
            portal_app.app.view_functions["run_paper_grid_transfer"].__module__,
            "portal_tools.miscellaneous.routes",
        )
        self.assertEqual(
            portal_app.app.view_functions["run_formula_simplifier"].__module__,
            "portal_tools.miscellaneous.routes",
        )
        self.assertEqual(
            portal_app.app.view_functions["run_process_performance_merge"].__module__,
            "portal_tools.miscellaneous.routes",
        )

        self._login_as_admin()
        department_page = self.client.get("/departments/other")
        self.assertEqual(department_page.status_code, 200)
        department_text = department_page.get_data(as_text=True)
        self.assertIn("其他", department_text)
        self.assertIn("转纸格", department_text)

        tool_page = self.client.get("/tools/paper_grid_transfer")
        self.assertEqual(tool_page.status_code, 200)
        tool_text = tool_page.get_data(as_text=True)
        self.assertIn('action="/run/paper-grid-transfer"', tool_text)
        self.assertIn('name="paper_grid_file"', tool_text)
        self.assertIn("生成新纸格", tool_text)
        self.assertIn("工具列表", tool_text)
        self.assertIn('href="/tools/customs"', tool_text)
        self.assertIn("订单导入", tool_text)

        formula_page = self.client.get("/tools/formula_simplifier")
        self.assertEqual(formula_page.status_code, 200)
        formula_text = formula_page.get_data(as_text=True)
        self.assertIn('action="/run/formula-simplifier"', formula_text)
        self.assertIn('name="formula_template_file"', formula_text)
        self.assertIn("生成简略公式版", formula_text)

        merge_page = self.client.get("/tools/process_performance_merge")
        self.assertEqual(merge_page.status_code, 200)
        merge_text = merge_page.get_data(as_text=True)
        self.assertIn('action="/run/process-performance-merge"', merge_text)
        self.assertIn('name="process_file"', merge_text)
        self.assertIn('name="performance_file"', merge_text)
        self.assertIn("生成合并结果", merge_text)

    def test_ecosurety_routes_use_module_with_bare_endpoints(self) -> None:
        self.assertTrue(callable(register_ecosurety_components_routes))
        self.assertTrue(hasattr(EcosuretyComponentsRouteDeps, "__dataclass_fields__"))
        expected_module = "portal_tools.ecosurety_components.routes"
        for endpoint in {
            "run_ecosurety_components",
            "ecosurety_components_home",
            "download_ecosurety_components_template",
            "import_ecosurety_components",
        }:
            with self.subTest(endpoint=endpoint):
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self._login_as_admin()
        page_response = self.client.get("/tools/ecosurety-components")
        self.assertEqual(page_response.status_code, 200)
        self.assertIn("Ecosurety", page_response.get_data(as_text=True))

        template_response = self.client.get("/tools/ecosurety-components/template")
        self.assertEqual(template_response.status_code, 200)
        self.assertIn("Product Key", template_response.get_data(as_text=True))

    def test_quality_routes_use_module_with_bare_endpoints(self) -> None:
        self.assertTrue(callable(register_quality_tool_routes))
        self.assertTrue(hasattr(QualityToolRouteDeps, "__dataclass_fields__"))
        self.assertTrue(callable(register_quality_ai_routes))
        self.assertTrue(hasattr(QualityAiRouteDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(InspectionSpotRuntimeDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(InspectionSpotViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(callable(build_inspection_spot_auditors_view_model))
        self.assertTrue(callable(build_inspection_spot_report_view_model))
        self.assertTrue(hasattr(QualityTranslationJobDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(QualityTranslationWorkerDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(QualityTranslationViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(QualityChecklistSpecJobDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(QualityChecklistSpecWorkerDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(QualityChecklistSpecViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(callable(build_quality_translation_agent_view_model))
        self.assertTrue(callable(build_quality_checklist_spec_agent_view_model))
        expected_module = "portal_tools.quality.routes"
        for endpoint in {
            "download_inspection_spot_auditors",
            "save_inspection_spot_auditors",
            "download_inspection_spot_template",
            "download_inspection_spot_result",
            "run_excel_compressor",
            "run_inspection_application_merge",
            "run_inspection_spot_report",
            "start_quality_checklist_spec_job",
            "run_quality_checklist_spec_agent",
            "upload_quality_checklist_spec_learning_templates",
            "quality_checklist_spec_job_status",
            "download_quality_checklist_spec_job",
            "cancel_quality_checklist_spec_job",
            "start_quality_translation_job",
            "quality_translation_job_status",
            "download_quality_translation_job",
            "cancel_quality_translation_job",
            "run_quality_translation_agent",
        }:
            with self.subTest(endpoint=endpoint):
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self._login_as_admin()
        checklist_response = self.client.post("/api/quality-checklist-spec/jobs", data={})
        self.assertEqual(checklist_response.status_code, 400)
        self.assertFalse(checklist_response.get_json().get("ok"))

        translation_response = self.client.post("/api/quality-translation/jobs", data={})
        self.assertEqual(translation_response.status_code, 400)
        self.assertFalse(translation_response.get_json().get("ok"))

        download_response = self.client.get("/tools/inspection-spot-auditors/download")
        self.assertEqual(download_response.status_code, 200)
        self.assertIn("attachment", download_response.headers.get("Content-Disposition", ""))
        download_response.close()

        save_response = self.client.post(
            "/run/inspection-spot-auditors",
            data={
                "auditor_chinese_name": ["张三"],
                "auditor_report_names": ["Zhang San"],
                "auditor_display_name": ["张三"],
                "auditor_certificate_no": ["CERT-001"],
                "auditor_enabled": ["Y"],
            },
        )
        self.assertEqual(save_response.status_code, 302)
        self.assertIn("/tools/inspection_spot_auditors", save_response.headers.get("Location", ""))

        template_response = self.client.get("/tools/inspection-spot-report/template/download")
        self.assertEqual(template_response.status_code, 200)
        self.assertIn("attachment", template_response.headers.get("Content-Disposition", ""))
        self.assertEqual(
            template_response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        template_response.close()

        report_response = self.client.post("/run/inspection-spot-report", data={})
        self.assertEqual(report_response.status_code, 302)
        self.assertIn("/tools/inspection_spot_report", report_response.headers.get("Location", ""))

        merge_response = self.client.post("/run/inspection-application-merge", data={})
        self.assertEqual(merge_response.status_code, 302)
        self.assertIn("/tools/inspection_application_merge", merge_response.headers.get("Location", ""))

    def test_inspection_application_merge_processor_aligns_headers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="inspection-application-merge-test-") as tmpdir:
            root = Path(tmpdir)

            def write_workbook(
                path: Path,
                headers: list[str],
                rows: list[list[object]],
                *,
                row_fill: PatternFill | None = None,
            ) -> None:
                workbook = Workbook()
                worksheet = workbook.active
                worksheet.title = "Sheet1"
                worksheet.append(headers)
                for row in rows:
                    worksheet.append(row)
                if row_fill is not None:
                    for row_index in range(2, 2 + len(rows)):
                        for column_index in range(1, len(headers) + 1):
                            worksheet.cell(row=row_index, column=column_index).fill = row_fill
                workbook.save(path)

            file_with_target = root / "2026年6月10日有Target列.xlsx"
            file_without_target = root / "2026年6月8日无Target列.xlsx"
            green_fill = PatternFill("solid", fgColor="FF00B14D")
            write_workbook(
                file_with_target,
                ["验货报告", "验货号码", "合同编号", "PO#", "客户", "产品编号", "Target", "中文品名", "数量"],
                [
                    ["QCR-1", "QCB-1", "C-1", "PO-1", "KMART", "KC-1", "T-1", "水杯", 10],
                    ["QCR-2", "QCB-2", "C-2", "PO-2", "KMART", "KC-2", "T-2", "饭盒", 20],
                ],
                row_fill=green_fill,
            )
            write_workbook(
                file_without_target,
                ["验货报告", "验货号码", "合同编号", "PO#", "客户", "产品编号", "中文品名", "数量"],
                [["QCR-3", "QCB-3", "C-3", "PO-3", "Sainsbury", "KC-3", "收纳袋", 30]],
            )

            result = build_inspection_application_merge_workbook_bytes([file_with_target, file_without_target])
            self.assertEqual(result.merged_row_count, 3)
            self.assertEqual(result.source_count, 2)
            self.assertEqual(result.skipped_count, 0)

            workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=True)
            try:
                worksheet = workbook["Sheet1"]
                headers = [worksheet.cell(row=1, column=column).value for column in range(1, worksheet.max_column + 1)]
                header_map = {header: index + 1 for index, header in enumerate(headers)}
                self.assertEqual(headers[-1], "文件来源")
                self.assertEqual(worksheet.cell(row=2, column=header_map["产品编号"]).value, "KC-3")
                self.assertIsNone(worksheet.cell(row=2, column=header_map["Target"]).value)
                self.assertEqual(worksheet.cell(row=2, column=header_map["中文品名"]).value, "收纳袋")
                self.assertEqual(worksheet.cell(row=2, column=header_map["文件来源"]).value, file_without_target.name)
                self.assertIsNone(worksheet.cell(row=2, column=header_map["Target"]).fill.fill_type)
                self.assertIsNone(worksheet.cell(row=2, column=header_map["中文品名"]).fill.fill_type)
                self.assertEqual(worksheet.cell(row=3, column=header_map["中文品名"]).value, "水杯")
                self.assertEqual(worksheet.cell(row=3, column=header_map["文件来源"]).value, file_with_target.name)
                self.assertEqual(worksheet.cell(row=3, column=header_map["中文品名"]).fill.fgColor.rgb, "FF00B14D")
                self.assertIn("合并说明", workbook.sheetnames)
            finally:
                workbook.close()

    def test_purchase_routes_use_module_with_bare_endpoints(self) -> None:
        self.assertTrue(callable(register_purchase_tool_routes))
        self.assertTrue(hasattr(PurchaseToolRouteDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(PurchaseInboundRuntimeDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(PurchaseInboundViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(callable(build_purchase_inbound_view_model))
        self.assertTrue(callable(build_purchase_supplier_address_view_model))
        self.assertTrue(callable(build_purchase_supplier_map_view_model))
        expected_module = "portal_tools.purchase.routes"
        for endpoint in {
            "download_purchase_supplier_map",
            "download_purchase_supplier_address_book",
            "save_purchase_supplier_map",
            "update_purchase_supplier_address_book",
            "run_purchase_inbound",
            "run_purchase_dispatch",
            "run_purchase_supplier_split",
            "run_purchase_supplier_address_fill",
        }:
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, portal_app.app.view_functions)
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self._login_as_admin()
        download_response = self.client.get("/tools/purchase-supplier-map/download")
        self.assertEqual(download_response.status_code, 200)
        self.assertIn("attachment", download_response.headers.get("Content-Disposition", ""))
        self.assertEqual(
            download_response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        download_response.close()

        save_response = self.client.post(
            "/run/purchase-supplier-map",
            data={
                "supplier_name": ["基线供应商"],
                "supplier_short": ["BL"],
            },
        )
        self.assertEqual(save_response.status_code, 302)
        self.assertIn("/tools/purchase_supplier_map", save_response.headers.get("Location", ""))

        inbound_response = self.client.post("/run/purchase-inbound", data={})
        self.assertEqual(inbound_response.status_code, 302)
        self.assertIn("/tools/purchase_inbound", inbound_response.headers.get("Location", ""))

        dispatch_response = self.client.post("/run/purchase-inbound-dispatch", data={})
        self.assertEqual(dispatch_response.status_code, 302)
        self.assertIn("/tools/purchase_inbound", dispatch_response.headers.get("Location", ""))

        split_response = self.client.post("/run/purchase-supplier-split", data={})
        self.assertEqual(split_response.status_code, 302)
        self.assertIn("/tools/purchase_supplier_split", split_response.headers.get("Location", ""))

        address_book_response = self.client.get("/tools/purchase-supplier-addresses/download")
        self.assertEqual(address_book_response.status_code, 200)
        self.assertIn("attachment", address_book_response.headers.get("Content-Disposition", ""))
        self.assertEqual(
            address_book_response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        address_book_response.close()

    def test_changxiang_sales_import_routes_use_module_with_bare_endpoints(self) -> None:
        self.assertTrue(callable(register_changxiang_sales_import_routes))
        self.assertTrue(hasattr(ChangxiangSalesImportRouteDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(ChangxiangSalesImportRuntimeDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(ChangxiangSalesImportViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(callable(build_changxiang_sales_import_view_model))
        self.assertTrue(callable(build_changxiang_customer_map_view_model))
        self.assertTrue(callable(build_changxiang_target_map_view_model))
        expected_module = "portal_tools.changxiang_sales_import.routes"
        for endpoint in {
            "run_changxiang_sales_import_stage_one",
            "run_changxiang_sales_import_stage_two",
            "download_changxiang_customer_map",
            "download_changxiang_target_map",
            "update_changxiang_customer_map",
            "update_changxiang_target_map",
        }:
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, portal_app.app.view_functions)
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self._login_as_admin()
        for path in {
            "/tools/changxiang-sales-import/customer-map/download",
            "/tools/changxiang-sales-import/target-map/download",
        }:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("attachment", response.headers.get("Content-Disposition", ""))
                self.assertEqual(
                    response.mimetype,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
                response.close()

        for path in {
            "/run/changxiang-sales-import/stage-one",
            "/run/changxiang-sales-import/stage-two",
        }:
            with self.subTest(path=path):
                response = self.client.post(path, data={})
                self.assertEqual(response.status_code, 302)
                self.assertIn("/tools/changxiang_sales_import", response.headers.get("Location", ""))

        address_fill_response = self.client.post("/run/purchase-supplier-addresses", data={})
        self.assertEqual(address_fill_response.status_code, 302)
        self.assertIn("/tools/purchase_supplier_addresses", address_fill_response.headers.get("Location", ""))

    def test_purchase_supplier_address_fill_returns_missing_supplier_notice(self) -> None:
        self._login_as_admin()
        address_buffer = _workbook_upload_buffer(
            [
                ["供应商名称", "公司地址"],
                ["已维护供应商", "浙江省台州市路桥区"],
            ],
            sheet_name="供应商",
        )
        task_buffer = _workbook_upload_buffer(
            [
                ["序号", "物料编码", "供应商", "供应商地址"],
                [1, "A001", "已维护供应商", ""],
                [2, "A002", "缺失地址供应商", ""],
            ],
            sheet_name="Sheet0",
        )

        response = self.client.post(
            "/run/purchase-supplier-addresses",
            data={
                "task_file": (task_buffer, "生产任务单.xlsx"),
                "address_file": (address_buffer, "供应商列表.xlsx"),
            },
            content_type="multipart/form-data",
        )
        try:
            self.assertEqual(response.status_code, 200)
            self.assertIn("attachment", response.headers.get("Content-Disposition", ""))
            self.assertEqual(response.headers.get("X-Portal-Result-Severity"), "warning")
            message = unquote(response.headers.get("X-Portal-Result-Message", ""))
            self.assertIn("缺失 1 个供应商地址", message)
            self.assertIn("缺失地址供应商", message)
        finally:
            response.close()

    def test_salary_reconcile_routes_use_module_with_bare_endpoints(self) -> None:
        self.assertTrue(callable(register_salary_reconcile_routes))
        self.assertTrue(callable(build_salary_reconcile_view_model))
        self.assertTrue(hasattr(SalaryReconcileRouteDeps, "__dataclass_fields__"))
        expected_module = "portal_tools.salary_reconcile.routes"
        for endpoint in {
            "start_salary_reconcile_job",
            "apply_salary_reconcile_job",
            "download_salary_reconcile_job",
            "download_salary_reconcile_cutting_detail",
            "run_salary_reconcile_employee_salary",
            "download_salary_reconcile_employee_salary",
            "run_salary_reconcile_sheet_merge",
            "salary_reconcile_employee_editor",
            "save_salary_reconcile_employee_editor",
            "save_salary_reconcile_employee_editor_draft",
        }:
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, portal_app.app.view_functions)
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

    def test_label_splitter_routes_use_module_with_product_map_baseline(self) -> None:
        self.assertTrue(callable(register_label_splitter_routes))
        self.assertTrue(hasattr(LabelSplitterRouteDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(LabelSplitterRuntimeDeps, "__dataclass_fields__"))
        self.assertTrue(hasattr(LabelSplitterViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(callable(build_label_splitter_view_model))
        expected_module = "portal_tools.label_splitter.routes"
        for endpoint in {
            "label_split_index",
            "run_label_split",
            "download_label_product_map",
            "save_label_product_map",
        }:
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, portal_app.app.view_functions)
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self._login_as_admin()
        index_response = self.client.post("/api/label-split/index", data={})
        self.assertEqual(index_response.status_code, 400)
        self.assertFalse(index_response.get_json().get("ok"))

        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["产品编号", "中文品名", "产品条码", "客户产品编号"])
        worksheet.append(["KC-001", "基线标贴产品", "1234567890", "CPID-001"])
        workbook_buffer = io.BytesIO()
        workbook.save(workbook_buffer)
        workbook_buffer.seek(0)
        upload_response = self.client.post(
            "/run/label-split/product-map",
            data={"product_map_file": (workbook_buffer, "产品资料.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(upload_response.status_code, 302)
        self.assertIn("/tools/label_splitter", upload_response.headers.get("Location", ""))

        download_response = self.client.get("/tools/label-split/product-map/download")
        self.assertEqual(download_response.status_code, 200)
        self.assertIn("attachment", download_response.headers.get("Content-Disposition", ""))
        self.assertEqual(
            download_response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        download_response.close()

    def test_product_library_csrf_tracks_login_logout_relogin_and_user_switch(self) -> None:
        suffix = str(time.time_ns())
        password = "product-library-csrf-password"
        user_a = create_user(
            portal_app.AUTH_DB_PATH,
            username=f"pl_csrf_a_{suffix}",
            password=password,
            role=ROLE_ADMIN,
            display_name="Product Library CSRF A",
        )
        user_b = create_user(
            portal_app.AUTH_DB_PATH,
            username=f"pl_csrf_b_{suffix}",
            password=password,
            role=ROLE_ADMIN,
            display_name="Product Library CSRF B",
        )

        def login_and_token(username: str) -> str:
            login_response = self.client.post(
                "/login",
                data={"username": username, "password": password},
            )
            self.assertEqual(login_response.status_code, 302)
            page_response = self.client.get("/product-library")
            self.assertEqual(page_response.status_code, 200)
            csrf_match = re.search(
                r'name="csrf_token" value="([^"]+)"',
                page_response.get_data(as_text=True),
            )
            self.assertIsNotNone(csrf_match)
            return str(csrf_match.group(1))

        token_a_first = login_and_token(str(user_a["username"]))
        self.assertEqual(
            token_a_first,
            self.client.get("/product-library").get_data(as_text=True).split(
                'name="csrf_token" value="', 1
            )[1].split('"', 1)[0],
        )

        logout_response = self.client.get("/logout")
        self.assertEqual(logout_response.status_code, 302)
        with self.client.session_transaction() as browser_session:
            self.assertNotIn(portal_app.AUTH_SESSION_USER_ID_KEY, browser_session)
            self.assertNotIn(portal_app.AUTH_SESSION_LOGIN_AT_KEY, browser_session)
        logged_out_post = self.client.post(
            "/product-library/search-index/rebuild",
            data={"csrf_token": token_a_first},
        )
        self.assertEqual(logged_out_post.status_code, 302)
        self.assertIn("/login", logged_out_post.headers.get("Location", ""))

        token_a_second = login_and_token(str(user_a["username"]))
        self.assertNotEqual(token_a_first, token_a_second)
        stale_relogin_post = self.client.post(
            "/product-library/search-index/rebuild",
            data={"csrf_token": token_a_first},
        )
        self.assertEqual(stale_relogin_post.status_code, 403)

        self.assertEqual(self.client.get("/logout").status_code, 302)
        token_b = login_and_token(str(user_b["username"]))
        self.assertNotEqual(token_a_second, token_b)
        stale_user_switch_post = self.client.post(
            "/product-library/search-index/rebuild",
            data={"csrf_token": token_a_second},
        )
        self.assertEqual(stale_user_switch_post.status_code, 403)
        with self.client.session_transaction() as browser_session:
            self.assertEqual(
                int(browser_session[portal_app.AUTH_SESSION_USER_ID_KEY]),
                int(user_b["id"]),
            )

    def test_product_library_routes_use_module_with_workflow_baseline(self) -> None:
        self.assertTrue(callable(register_product_library_routes))
        self.assertTrue(hasattr(ProductLibraryRouteDeps, "__dataclass_fields__"))
        self.assertTrue(callable(build_product_library_view_model))
        self.assertTrue(hasattr(ProductLibraryViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(callable(import_product_library_from_workbook))
        self.assertTrue(hasattr(ProductLibraryImportDeps, "__dataclass_fields__"))
        self.assertTrue(callable(save_product_library_inbox_files))
        self.assertTrue(hasattr(ProductLibraryInboxSaveResult, "__dataclass_fields__"))
        self.assertTrue(callable(product_library_can_edit))
        self.assertTrue(callable(product_library_editor_map))
        self.assertTrue(hasattr(ProductLibraryPermissionDeps, "__dataclass_fields__"))
        self.assertIn("public_product_library_pdf", portal_app.AUTH_EXEMPT_ENDPOINTS)
        expected_module = "portal_tools.product_library.routes"
        for endpoint in {
            "product_library_home",
            "download_product_library_template",
            "export_product_library_data",
            "create_product_library_product_route",
            "public_product_library_pdf",
            "upload_product_library_inbox",
            "download_product_library_asset",
            "preview_product_library_asset",
        }:
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, portal_app.app.view_functions)
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self._login_as_admin()
        page_response = self.client.get("/product-library")
        self.assertEqual(page_response.status_code, 200)
        page_text = page_response.get_data(as_text=True)
        self.assertIn("产品资料库", page_text)
        csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', page_text)
        self.assertIsNotNone(csrf_match)
        csrf_token = str(csrf_match.group(1))

        normal_user = create_user(
            portal_app.AUTH_DB_PATH,
            username=f"pl_editor_{int(time.time() * 1000)}",
            password="baseline-password",
            display_name="Product Library Editor",
        )
        self.assertTrue(portal_app._product_library_can_edit({"id": _TEST_USER_ID, "role": ROLE_ADMIN}))
        self.assertFalse(portal_app._product_library_can_edit(normal_user))
        portal_app.set_product_library_editor_permission(
            portal_app._ensure_product_library_db(),
            user_id=int(normal_user["id"]),
            can_edit=True,
            updated_by_user_id=_TEST_USER_ID,
        )
        self.assertTrue(portal_app._product_library_can_edit(normal_user))
        self.assertTrue(portal_app._product_library_editor_map().get(int(normal_user["id"])))

        template_response = self.client.get("/product-library/template")
        self.assertEqual(template_response.status_code, 200)
        self.assertIn("attachment", template_response.headers.get("Content-Disposition", ""))
        self.assertEqual(
            template_response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        template_response.close()

        product_key = "PL-BASELINE-001"
        create_response = self.client.post(
            "/product-library/products",
            data={
                "csrf_token": csrf_token,
                "keycode": product_key,
                "barcode": "9341112161595",
                "name_zh": "基线产品",
                "name_en": "Baseline Product",
                "material": "ABS",
                "price": "1.23",
                "public_fields_present": "1",
                "public_fields": ["keycode", "name_zh", "name_en", "material", "price"],
                "image_file": (io.BytesIO(b"fake image bytes"), "baseline.png"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(create_response.status_code, 302)
        self.assertIn("/product-library", create_response.headers.get("Location", ""))

        products = portal_app.list_product_library_products(
            portal_app._ensure_product_library_db(),
            query=product_key,
        )
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["keycode"], product_key)
        self.assertEqual(products[0]["barcode"], "9341112161595")
        product_assets = portal_app.list_product_library_assets(
            portal_app._ensure_product_library_db(),
            product_id=int(products[0]["id"]),
        )
        self.assertEqual(len(product_assets), 1)
        asset_id = int(product_assets[0]["id"])
        download_asset_response = self.client.get(f"/product-library/assets/{asset_id}/download")
        self.assertEqual(download_asset_response.status_code, 200)
        self.assertIn("attachment", download_asset_response.headers.get("Content-Disposition", ""))
        download_asset_response.close()
        preview_asset_response = self.client.get(f"/product-library/assets/{asset_id}/preview")
        self.assertEqual(preview_asset_response.status_code, 200)
        self.assertEqual(preview_asset_response.mimetype, "image/png")
        preview_asset_response.close()

        export_response = self.client.get(f"/product-library/export?q={product_key}")
        self.assertEqual(export_response.status_code, 200)
        self.assertIn("attachment", export_response.headers.get("Content-Disposition", ""))
        self.assertEqual(
            export_response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        export_response.close()

        qr_response = self.client.get(f"/product-library/products/{int(products[0]['id'])}/qr")
        self.assertEqual(qr_response.status_code, 200)
        self.assertEqual(qr_response.mimetype, "application/pdf")
        self.assertIn("inline", qr_response.headers.get("Content-Disposition", ""))
        self.assertGreater(len(qr_response.get_data()), 1000)
        qr_response.close()

        import_key = "PL-IMPORT-001"
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["keycode", "产品条码", "中文品名", "英文品名", "材质", "售价"])
        worksheet.append([import_key, "1234567890123", "导入产品", "Imported Product", "PP", "2.34"])
        workbook_buffer = io.BytesIO()
        workbook.save(workbook_buffer)
        workbook_buffer.seek(0)
        import_response = self.client.post(
            "/product-library/import",
            data={
                "csrf_token": csrf_token,
                "product_workbook": (workbook_buffer, "product_import.xlsx"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(import_response.status_code, 302)
        self.assertIn("/product-library", import_response.headers.get("Location", ""))
        imported_products = portal_app.list_product_library_products(
            portal_app._ensure_product_library_db(),
            query=import_key,
        )
        self.assertEqual(len(imported_products), 1)
        self.assertEqual(imported_products[0]["name_zh"], "导入产品")
        self.assertEqual(imported_products[0]["barcode"], "1234567890123")
        import_batches = portal_app.list_product_library_import_batches(
            portal_app._ensure_product_library_db(),
            limit=5,
        )
        self.assertTrue(
            any(
                batch.get("batch_kind") == "import"
                and batch.get("status") == "success"
                and (batch.get("summary") or {}).get("created") == 1
                for batch in import_batches
            )
        )

        inbox_response = self.client.post(
            "/product-library/inbox",
            data={
                "csrf_token": csrf_token,
                "inbox_files": [
                    (io.BytesIO(b"raw source file"), "raw-source.pdf"),
                    (io.BytesIO(b"danger"), "run.py"),
                ],
                "inbox_relpaths": ["客户A/raw-source.pdf", "客户A/run.py"],
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(inbox_response.status_code, 302)
        self.assertIn("/product-library", inbox_response.headers.get("Location", ""))
        inbox_batches = portal_app.list_product_library_import_batches(
            portal_app._ensure_product_library_db(),
            limit=5,
        )
        inbox_batch = next(
            batch
            for batch in inbox_batches
            if batch.get("batch_kind") == "inbox" and batch.get("status") == "stored"
        )
        inbox_summary = inbox_batch.get("summary") or {}
        self.assertEqual(inbox_summary.get("file_count"), 1)
        self.assertEqual(inbox_summary.get("skipped_count"), 1)
        saved_relpath = str((inbox_summary.get("files") or [""])[0])
        self.assertEqual(saved_relpath, "客户A/raw-source.pdf")
        stored_file = portal_app.PRODUCT_LIBRARY_INBOX_DIR / str(inbox_batch["inbox_relpath"]) / saved_relpath
        self.assertTrue(stored_file.exists())
        self.assertTrue((stored_file.parent.parent / "上传清单.txt").exists())

        public_token = str(products[0].get("public_token") or "")
        self.assertTrue(public_token)
        with self.client.session_transaction() as session:
            session.clear()
        public_response = self.client.get(f"/product-library/public/{public_token}.pdf")
        self.assertEqual(public_response.status_code, 200)
        self.assertEqual(public_response.mimetype, "application/pdf")
        public_response.close()




    def test_materials_erp_routes_use_module_with_workflow_baseline(self) -> None:
        self.assertTrue(callable(register_materials_erp_routes))
        self.assertTrue(hasattr(MaterialsErpRouteDeps, "__dataclass_fields__"))
        self.assertTrue(callable(build_materials_erp_view_model))
        self.assertTrue(hasattr(MaterialsErpViewModelDeps, "__dataclass_fields__"))
        self.assertTrue(callable(record_materials_erp_operation))
        self.assertTrue(hasattr(MaterialsErpOperationDeps, "__dataclass_fields__"))
        expected_module = "portal_tools.materials_erp.routes"
        erp_endpoints = {
            "materials_erp_home",
            "close_materials_erp_tab",
            "save_materials_erp_workspace",
            "download_materials_erp_template",
            "export_materials_erp_data",
            "create_materials_erp_supplier_route",
            "create_materials_erp_unit_route",
            "create_materials_erp_material_route",
            "update_materials_erp_material_route",
            "create_materials_erp_bom_route",
            "create_materials_erp_purchase_route",
            "create_materials_erp_sales_route",
            "create_materials_erp_outbound_route",
            "create_materials_erp_manual_outbound_route",
        }
        for endpoint in erp_endpoints:
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, portal_app.app.view_functions)
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self.assertNotIn("materials_erp_home", portal_app.AUTH_EXEMPT_ENDPOINTS)
        self._login_as_admin()

        page_response = self.client.get("/materials-erp")
        self.assertEqual(page_response.status_code, 200)
        page_text = page_response.get_data(as_text=True)
        self.assertIn("经营概览", page_text)
        self.assertIn("物料档案", page_text)

        inventory_response = self.client.get("/materials-erp?view=inventory")
        self.assertEqual(inventory_response.status_code, 200)
        inventory_text = inventory_response.get_data(as_text=True)
        self.assertIn("库存管理", inventory_text)
        self.assertIn("物料编号", inventory_text)

        template_response = self.client.get("/materials-erp/template?view=inventory")
        self.assertEqual(template_response.status_code, 200)
        self.assertEqual(template_response.mimetype, "text/csv")
        self.assertIn("attachment", template_response.headers.get("Content-Disposition", ""))
        template_text = template_response.get_data(as_text=True)
        self.assertIn("spec_text", template_text)
        self.assertIn("supplier_name", template_text)
        template_response.close()

        supplier_name = "ERP 基线供应商"
        supplier_response = self.client.post(
            "/erp/materials-erp/suppliers?view=base",
            data={
                "code": "SUP-BASELINE",
                "name": supplier_name,
                "contact_name": "Baseline Contact",
                "phone": "10086",
                "email": "baseline@example.com",
                "address": "Cambodia",
                "notes": "baseline smoke",
            },
        )
        self.assertEqual(supplier_response.status_code, 302)
        self.assertIn("/materials-erp?view=base", supplier_response.headers.get("Location", ""))

        unit_response = self.client.post(
            "/erp/materials-erp/units?view=units",
            data={
                "code": "UNIT-BASELINE",
                "name": "基线单位",
                "precision_digits": "2",
                "notes": "baseline smoke",
            },
        )
        self.assertEqual(unit_response.status_code, 302)
        self.assertIn("/materials-erp?view=units", unit_response.headers.get("Location", ""))

        material_code = "MERP-BASELINE-001"
        material_response = self.client.post(
            "/erp/materials-erp/materials?view=inventory",
            data={
                "code": material_code,
                "name": "基线物料",
                "spec_text": "baseline spec",
                "unit": "基线单位",
                "safety_stock": "5",
                "opening_qty": "10",
                "supplier_name": supplier_name,
                "region": "cambodia",
                "notes": "baseline smoke",
            },
        )
        self.assertEqual(material_response.status_code, 302)
        self.assertIn("/materials-erp?view=inventory", material_response.headers.get("Location", ""))

        suppliers = portal_app.list_materials_erp_suppliers(portal_app._ensure_materials_erp_db())
        self.assertTrue(any(item.get("name") == supplier_name for item in suppliers))
        units = portal_app.list_materials_erp_units(portal_app._ensure_materials_erp_db())
        self.assertTrue(any(item.get("name") == "基线单位" for item in units))
        materials = portal_app.list_materials_erp_materials(portal_app._ensure_materials_erp_db())
        self.assertTrue(any(item.get("code") == material_code for item in materials))
        operation_logs = portal_app.list_materials_erp_operation_logs(
            portal_app._ensure_materials_erp_db(),
            limit=20,
        )
        self.assertTrue(
            any(item.get("action") == "新增供应商" and item.get("status") == "成功" for item in operation_logs)
        )
        self.assertTrue(
            any(item.get("action") == "新增单位" and item.get("status") == "成功" for item in operation_logs)
        )
        self.assertTrue(
            any(item.get("action") == "新增物料" and item.get("status") == "成功" for item in operation_logs)
        )

        export_response = self.client.get(f"/materials-erp/export?view=inventory&q={material_code}")
        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(export_response.mimetype, "text/csv")
        export_text = export_response.get_data(as_text=True)
        self.assertIn(material_code, export_text)
        self.assertIn("基线物料", export_text)
        export_response.close()

        save_response = self.client.get("/materials-erp/save?view=inventory")
        self.assertEqual(save_response.status_code, 302)
        self.assertIn("/materials-erp?view=inventory", save_response.headers.get("Location", ""))

    def test_admin_observation_routes_use_module_with_smoke_pages(self) -> None:
        self.assertTrue(callable(register_admin_management_routes))
        self.assertTrue(hasattr(AdminManagementRouteDeps, "__dataclass_fields__"))
        self.assertTrue(callable(register_admin_observation_routes))
        self.assertTrue(hasattr(AdminObservationRouteDeps, "__dataclass_fields__"))
        expected_module = "portal_tools.admin_console.routes"
        management_endpoints = {
            "admin_index",
            "admin_users",
            "admin_maintenance",
            "admin_tools",
            "admin_dingtalk_bot_control",
            "admin_dingtalk_test_message",
            "admin_tool_overrides",
        }
        admin_endpoints = {
            "admin_uploads",
            "admin_upload_download",
            "admin_generated_download",
            "admin_ai_logs",
            "admin_usage",
            "admin_dingtalk_usage_dashboard",
            "admin_dingtalk_usage_dashboard_api",
            "admin_send_dingtalk_usage_dashboard",
            "admin_storage",
            "storage_status_api",
        }
        for endpoint in management_endpoints | admin_endpoints:
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, portal_app.app.view_functions)
                self.assertEqual(portal_app.app.view_functions[endpoint].__module__, expected_module)

        self._login_as_admin()
        admin_base = portal_app.ADMIN_CONSOLE_PATH
        page_checks = {
            f"{admin_base}/users": "账号管理",
            f"{admin_base}/maintenance": "维护中心",
            f"{admin_base}/tools": "工具治理",
            f"{admin_base}/uploads": "文件记录",
            f"{admin_base}/ai": "AI 记录",
            f"{admin_base}/usage": "工具用量",
            f"{admin_base}/storage": "存储空间",
        }
        for path, expected_text in page_checks.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected_text, response.get_data(as_text=True))

        storage_page = self.client.get(f"{admin_base}/storage")
        storage_html = storage_page.get_data(as_text=True)
        self.assertIn("空间主要花在哪里", storage_html)
        self.assertIn("admin_storage.css", storage_html)
        self.assertIn("admin_storage.js", storage_html)
        # A cold page returns before component rows exist; a completed snapshot
        # must still render the original component status contract.
        if "data-component-status" not in storage_html:
            self.assertIn("data-storage-pending", storage_html)
            self.assertIn("正在后台统计", storage_html)
        def completed_snapshot(monitor, force=False):
            return {**monitor.snapshot(force=force), "has_snapshot": True, "refreshing": False}
        with patch.object(portal_app.StorageMonitor, "background_snapshot", completed_snapshot):
            completed_page = self.client.get(f"{admin_base}/storage")
        self.assertIn("data-component-status", completed_page.get_data(as_text=True))

        storage_response = self.client.get("/api/storage-status")
        self.assertEqual(storage_response.status_code, 200)
        storage_payload = storage_response.get_json()["storage"]
        self.assertIn("system_components", storage_payload)
        self.assertIn("runtime_components", storage_payload)
        self.assertNotIn("runtime_path", storage_payload)
        for component in storage_payload["system_components"]:
            self.assertNotIn("paths", component)
            self.assertNotIn("errors", component)

        dashboard_response = self.client.get(f"{admin_base}/usage/dingtalk-dashboard.json")
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertIsInstance(dashboard_response.get_json(), dict)

        usage_page = self.client.get(f"{admin_base}/usage")
        usage_html = usage_page.get_data(as_text=True)
        self.assertIn("Action 产品研究网站浏览量", usage_html)
        self.assertIn("PRIVATE SITE ANALYTICS · ADMIN ONLY", usage_html)
        self.assertIn("不保存原始 IP", usage_html)
        self.assertIn("用户 × 工具用量明细", usage_html)
        self.assertIn('name="usage_user"', usage_html)
        self.assertIn('name="usage_tool"', usage_html)
        self.assertEqual(usage_html.count("data-admin-usage-collapsible"), 2)
        self.assertIn('data-admin-usage-collapse-key="action-site-analytics"', usage_html)
        self.assertIn('data-admin-usage-collapse-key="dingtalk-usage-dashboard"', usage_html)

        username = f"baseline_user_{int(time.time() * 1000)}"
        create_response = self.client.post(
            f"{admin_base}/users",
            data={
                "action": "create_user",
                "username": username,
                "password": "baseline-user-password",
                "password_confirm": "baseline-user-password",
                "role": "user",
                "department_id": "purchase",
                "job_title": "Baseline",
            },
        )
        self.assertEqual(create_response.status_code, 302)
        self.assertIn(f"{admin_base}/users", create_response.headers.get("Location", ""))
        users = portal_app.list_users(portal_app._ensure_auth_store())
        self.assertTrue(any(item.get("username") == username for item in users))
        normal_user = next(item for item in users if item.get("username") == username)

        bot_response = self.client.post(
            f"{admin_base}/tools/dingtalk-bot",
            data={"channel": "test", "action": "disable"},
        )
        self.assertEqual(bot_response.status_code, 302)
        self.assertIn(f"{admin_base}/tools", bot_response.headers.get("Location", ""))

        override_response = self.client.post(
            f"{admin_base}/tools/overrides",
            data={"catalog_key": "customs", "sort_order": "not-an-int"},
        )
        self.assertEqual(override_response.status_code, 302)
        self.assertIn(f"{admin_base}/tools", override_response.headers.get("Location", ""))

        with self.client.session_transaction() as session:
            session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(normal_user["id"])
            session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
        non_admin_usage = self.client.get(f"{admin_base}/usage")
        self.assertEqual(non_admin_usage.status_code, 302)
        self.assertNotIn(admin_base, non_admin_usage.headers.get("Location", ""))

    def test_storage_api_requires_admin_and_product_library_does_not_scan_storage(self) -> None:
        anonymous = self.client.get("/api/storage-status")
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn("/login", anonymous.headers.get("Location", ""))

        normal_user = create_user(
            portal_app.AUTH_DB_PATH,
            username=f"storage_user_{int(time.time() * 1000)}",
            password="storage-user-password",
            role=ROLE_USER,
            display_name="Storage User",
        )
        with self.client.session_transaction() as session:
            session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(normal_user["id"])
            session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
        forbidden = self.client.get("/api/storage-status")
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.get_json(), {"ok": False, "error": "admin_required"})

        self.assertNotIn("storage_status_context", ProductLibraryViewModelDeps.__dataclass_fields__)

    def test_tool_renderer_smoke_pages(self) -> None:
        self._login_as_admin()

        render_targets = {
            "/tools/customs": "海关单汇总",
            "/tools/pdf_to_excel": "PDF 转 Excel",
            "/tools/assistant": "AI",
            "/tools/purchase_inbound": "进仓",
            "/tools/changxiang_sales_import": "畅想销售合同导入",
            "/tools/changxiang_customer_map": "客户信息维护",
            "/tools/changxiang_target_map": "Target 编号维护",
            "/tools/label_splitter": "标贴",
            "/tools/quality_translation_agent": "英文 PDF 翻译",
        }
        for path, expected_text in render_targets.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected_text, response.get_data(as_text=True))

    def test_design_brainstorm_tool_alias_redirects_to_standalone_workbench(self) -> None:
        self._login_as_admin()

        renderer = TOOL_RENDERERS["design_brainstorm"]
        self.assertEqual(renderer.redirect_endpoint, "design_brainstorm.home")

        response = self.client.get("/tools/design_brainstorm", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/design-brainstorm"))

    def test_assistant_file_guide_detects_customs_document(self) -> None:
        guides = guess_file_guides(
            "7月海关单.pdf",
            "中华人民共和国海关出口货物报关单\n海关编号 123456789012345678\n出口日期 20260707",
            available_tool_ids={"customs", "domestic", "pdf_to_excel"},
        )

        self.assertTrue(guides)
        self.assertEqual(guides[0].tool_id, "customs")

    def test_assistant_file_guide_route_adds_tool_suggestion(self) -> None:
        self._login_as_admin()
        from pypdf import PdfWriter

        pdf_buffer = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(pdf_buffer)
        pdf_buffer.seek(0)

        response = self.client.post(
            "/run/assistant/file-guide",
            data={"guide_file": (pdf_buffer, "海关单.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/tools/assistant", response.headers.get("Location", ""))

        page_response = self.client.get("/tools/assistant")
        self.assertEqual(page_response.status_code, 200)
        page_text = page_response.get_data(as_text=True)
        self.assertIn("海关单汇总", page_text)
        self.assertIn("/tools/customs", page_text)

        redirect_targets = {
            "/tools/materials_erp": "/materials-erp",
            "/tools/product_library": "/product-library",
            "/tools/packaging_approval": "/packaging-approval",
        }
        for path, expected_location in redirect_targets.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn(expected_location, response.headers.get("Location", ""))

    def test_auth_guard_keeps_bare_endpoint_contracts(self) -> None:
        self.assertIn("health", portal_app.AUTH_EXEMPT_ENDPOINTS)
        self.assertIn("login", portal_app.AUTH_EXEMPT_ENDPOINTS)
        machine_endpoints = {
            "api_push_changxiang_mirror_snapshot",
            "api_push_changxiang_mirror_image",
            "api_push_changxiang_streaming_control",
            "api_push_changxiang_streaming_asset",
        }
        for endpoint in machine_endpoints:
            with self.subTest(endpoint=endpoint):
                self.assertNotIn(endpoint, portal_app.AUTH_EXEMPT_ENDPOINTS)
                self.assertNotIn(endpoint, portal_app.MACHINE_AUTH_ENDPOINTS)

        endpoints = {rule.endpoint for rule in portal_app.app.url_map.iter_rules()}
        self.assertIn("admin_users", endpoints)
        self.assertNotIn("admin.admin_users", endpoints)



if __name__ == "__main__":
    unittest.main()
