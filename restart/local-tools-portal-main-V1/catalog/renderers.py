from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolRenderer:
    template: str = "tool.html"
    context_key: str = ""
    view_model: str = ""
    redirect_endpoint: str = ""
    redirect_builder: str = ""


TOOL_RENDERERS: dict[str, ToolRenderer] = {
    "purchase_contracts": ToolRenderer(redirect_endpoint="purchase_contracts.home"),
    "ai_images": ToolRenderer(redirect_endpoint="ai_images.home"),
    "shared_files": ToolRenderer(redirect_endpoint="shared_files.home"),
    "assistant": ToolRenderer(template="assistant.html", context_key="assistant", view_model="assistant"),
    "sales_email_agent": ToolRenderer(
        template="sales_email_agent.html",
        context_key="sales_email_agent",
        view_model="sales_email_agent",
    ),
    "ai_sales_development": ToolRenderer(
        redirect_endpoint="ai_sales_development.home",
    ),
    "ecosurety_components": ToolRenderer(
        template="ecosurety_components.html",
        context_key="ecosurety_components",
        view_model="ecosurety_components",
    ),
    "changxiang_sales_import": ToolRenderer(
        template="changxiang_sales_import.html",
        context_key="changxiang_sales_import",
        view_model="changxiang_sales_import",
    ),
    "changxiang_customer_map": ToolRenderer(
        template="changxiang_mapping_maintenance.html",
        context_key="mapping_maintenance",
        view_model="changxiang_customer_map",
    ),
    "changxiang_target_map": ToolRenderer(
        template="changxiang_mapping_maintenance.html",
        context_key="mapping_maintenance",
        view_model="changxiang_target_map",
    ),
    "purchase_inbound": ToolRenderer(
        template="purchase_inbound.html",
        context_key="purchase_inbound",
        view_model="purchase_inbound",
    ),
    "purchase_supplier_map": ToolRenderer(
        template="purchase_supplier_map.html",
        context_key="purchase_supplier_map",
        view_model="purchase_supplier_map",
    ),
    "purchase_supplier_addresses": ToolRenderer(
        template="purchase_supplier_addresses.html",
        context_key="purchase_supplier_addresses",
        view_model="purchase_supplier_addresses",
    ),
    "pickup_payment_summary": ToolRenderer(template="pickup_payment.html"),
    "purchase_remark_names": ToolRenderer(template="purchase_remark_names.html"),
    "purchase_supplier_split": ToolRenderer(template="purchase_supplier_split.html"),
    "bank_project_merge": ToolRenderer(template="bank_project_merge.html"),
    "invoice_name_merge": ToolRenderer(template="invoice_name_merge.html"),
    "excel_header_merge": ToolRenderer(template="excel_header_merge.html"),
    "paper_grid_transfer": ToolRenderer(template="paper_grid_transfer.html"),
    "formula_simplifier": ToolRenderer(template="formula_simplifier.html"),
    "process_performance_merge": ToolRenderer(template="process_performance_merge.html"),
    "label_splitter": ToolRenderer(
        template="label_splitter.html",
        context_key="label_splitter",
        view_model="label_splitter",
    ),
    "mark_tools": ToolRenderer(template="mark_tools.html", context_key="mark_tools", view_model="mark_tools"),
    "inspection_update_check": ToolRenderer(
        template="inspection_update_check.html",
        context_key="inspection_update",
        view_model="inspection_update",
    ),
    "inspection_application_merge": ToolRenderer(template="inspection_application_merge.html"),
    "excel_compressor": ToolRenderer(template="excel_compressor.html"),
    "inspection_spot_report": ToolRenderer(
        template="inspection_spot_report.html",
        context_key="inspection_spot_report",
        view_model="inspection_spot_report",
    ),
    "inspection_spot_auditors": ToolRenderer(
        template="inspection_spot_auditors.html",
        context_key="inspection_spot_auditors",
        view_model="inspection_spot_auditors",
    ),
    "quality_checklist_spec_agent": ToolRenderer(
        template="checklist_spec_agent.html",
        context_key="checklist_spec_agent",
        view_model="quality_checklist_spec_agent",
    ),
    "quality_translation_agent": ToolRenderer(
        template="translation_agent.html",
        context_key="translation_agent",
        view_model="quality_translation_agent",
    ),
    "materials_erp": ToolRenderer(redirect_endpoint="materials_erp_v2_workspace"),
    "product_import_conversion": ToolRenderer(redirect_endpoint="product_import_conversion_home"),
    "website_content": ToolRenderer(redirect_endpoint="website_content.home"),
    "product_workflow": ToolRenderer(redirect_endpoint="product_workflow.home"),
    "design_brainstorm": ToolRenderer(redirect_endpoint="design_brainstorm.home"),
    "product_library": ToolRenderer(redirect_endpoint="product_library_home"),
    "packaging_approval": ToolRenderer(redirect_endpoint="packaging_approval_home"),
    "changxiang_ai_query": ToolRenderer(redirect_endpoint="changxiang_ai_query_standalone"),
}

DEFAULT_TOOL_RENDERER = ToolRenderer()


def get_tool_renderer(kind: object) -> ToolRenderer:
    return TOOL_RENDERERS.get(str(kind or ""), DEFAULT_TOOL_RENDERER)
