"""View-model helpers for the Cambodia materials ERP tool."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from flask import redirect, request, session, url_for


MATERIALS_ERP_TABS_SESSION_KEY = "materials_erp_open_tabs"


@dataclass(frozen=True)
class MaterialsErpViewModelDeps:
    ensure_db: Callable[[], Path]
    list_materials: Callable[..., list[dict[str, object]]]
    list_suppliers: Callable[..., list[dict[str, object]]]
    list_units: Callable[..., list[dict[str, object]]]
    list_boms: Callable[..., list[dict[str, object]]]
    list_purchase_receipts: Callable[..., list[dict[str, object]]]
    list_sales_orders: Callable[..., list[dict[str, object]]]
    list_outbound_batches: Callable[..., list[dict[str, object]]]
    list_operation_logs: Callable[..., list[dict[str, object]]]
    dashboard_metrics: Callable[..., dict[str, object]]
    is_admin: Callable[[dict[str, object] | None], bool]
    current_user: Callable[[], dict[str, object] | None]
    today_label: Callable[[], str]


def materials_erp_blank_lines(total: int = 6) -> list[int]:
    return list(range(int(total)))


def materials_erp_allowed_views() -> list[str]:
    return ["dashboard", "sales", "bom", "purchase", "inventory", "base", "units", "logs"]


def materials_erp_current_view() -> str:
    candidate = str(request.values.get("view") or request.args.get("view") or "dashboard").strip().lower()
    if candidate == "outbound":
        return "sales"
    return candidate if candidate in materials_erp_allowed_views() else "dashboard"


def materials_erp_allowed_modes() -> list[str]:
    return ["list", "create", "trace"]


def materials_erp_current_mode() -> str:
    candidate = str(request.values.get("mode") or request.args.get("mode") or "list").strip().lower()
    return candidate if candidate in materials_erp_allowed_modes() else "list"


def materials_erp_current_order_id() -> int | None:
    raw = str(request.values.get("order_id") or request.args.get("order_id") or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except Exception:
        return None


def materials_erp_tab_id(view: str, *, mode: str = "list", order_id: int | None = None) -> str:
    if order_id is None:
        return f"{view}:{mode}"
    return f"{view}:{mode}:{int(order_id)}"


def materials_erp_tab_href(tab: dict[str, object]) -> str:
    return materials_erp_url(
        str(tab.get("view") or "dashboard"),
        mode=str(tab.get("mode") or "list"),
        order_id=int(tab["order_id"]) if tab.get("order_id") not in {None, ""} else None,
    )


def materials_erp_default_tabs() -> list[dict[str, object]]:
    return [
        {
            "id": materials_erp_tab_id("dashboard"),
            "view": "dashboard",
            "mode": "list",
            "order_id": None,
            "label": "首页概览",
            "closable": False,
        }
    ]


def load_materials_erp_tabs() -> list[dict[str, object]]:
    raw_tabs = session.get(MATERIALS_ERP_TABS_SESSION_KEY)
    if not isinstance(raw_tabs, list) or not raw_tabs:
        return materials_erp_default_tabs()

    tabs: list[dict[str, object]] = []
    for item in raw_tabs:
        if not isinstance(item, dict):
            continue
        view = str(item.get("view") or "").strip().lower()
        mode = str(item.get("mode") or "").strip().lower() or "list"
        if view not in materials_erp_allowed_views() or mode not in materials_erp_allowed_modes():
            continue
        order_id = item.get("order_id")
        try:
            order_id = int(order_id) if order_id not in {None, ""} else None
        except Exception:
            order_id = None
        tabs.append(
            {
                "id": str(item.get("id") or materials_erp_tab_id(view, mode=mode, order_id=order_id)),
                "view": view,
                "mode": mode,
                "order_id": order_id,
                "label": str(item.get("label") or view),
                "closable": bool(item.get("closable", mode != "list" or view != "dashboard")),
            }
        )
    return tabs or materials_erp_default_tabs()


def save_materials_erp_tabs(tabs: list[dict[str, object]]) -> None:
    session[MATERIALS_ERP_TABS_SESSION_KEY] = tabs
    session.modified = True


def upsert_materials_erp_tab(
    tabs: list[dict[str, object]],
    *,
    view: str,
    mode: str,
    label: str,
    order_id: int | None = None,
    closable: bool = True,
) -> list[dict[str, object]]:
    tab_id = materials_erp_tab_id(view, mode=mode, order_id=order_id)
    for index, item in enumerate(tabs):
        if str(item.get("id")) == tab_id:
            tabs[index] = {
                **item,
                "id": tab_id,
                "view": view,
                "mode": mode,
                "order_id": order_id,
                "label": label,
                "closable": closable,
            }
            return tabs
    tabs.append(
        {
            "id": tab_id,
            "view": view,
            "mode": mode,
            "order_id": order_id,
            "label": label,
            "closable": closable,
        }
    )
    return tabs


def materials_erp_url(view: str = "dashboard", *, mode: str = "list", order_id: int | None = None) -> str:
    normalized = view if view in materials_erp_allowed_views() else "dashboard"
    normalized_mode = mode if mode in materials_erp_allowed_modes() else "list"
    payload: dict[str, object] = {"view": normalized}
    if normalized_mode != "list":
        payload["mode"] = normalized_mode
    if order_id is not None:
        payload["order_id"] = int(order_id)
    return url_for("materials_erp_home", **payload)


def materials_erp_redirect(view: str = "dashboard", *, mode: str = "list", order_id: int | None = None):
    return redirect(materials_erp_url(view, mode=mode, order_id=order_id))


def materials_erp_search_value() -> str:
    return str(request.args.get("q") or "").strip()


def materials_erp_status_value() -> str:
    return str(request.args.get("status") or "").strip().lower()


def materials_erp_low_only() -> bool:
    return str(request.args.get("low") or "").strip() == "1"


def matches_search(value: str, search_text: str) -> bool:
    if not search_text:
        return True
    return search_text.lower() in str(value or "").lower()


def materials_filter_rows(rows: list[dict[str, object]], search_text: str, *, low_only: bool = False) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    for item in rows:
        if low_only and float(item.get("suggested_purchase_qty") or 0) <= 0:
            continue
        haystack = " ".join(
            [
                str(item.get("code") or ""),
                str(item.get("name") or ""),
                str(item.get("spec_text") or ""),
                str(item.get("supplier_name") or ""),
                str(item.get("region") or ""),
            ]
        )
        if matches_search(haystack, search_text):
            results.append(item)
    return results


def materials_erp_csv_bytes(headers: list[str], rows: list[list[object]]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return output.getvalue().encode("utf-8-sig")


def build_materials_erp_view_model(deps: MaterialsErpViewModelDeps) -> dict[str, object]:
    db_path = deps.ensure_db()
    current_view = materials_erp_current_view()
    current_mode = materials_erp_current_mode()
    if current_view == "logs":
        current_mode = "list"
    current_order_id = materials_erp_current_order_id()
    search_text = materials_erp_search_value()
    status_value = materials_erp_status_value()
    low_only = materials_erp_low_only()
    materials = deps.list_materials(db_path)
    suppliers = deps.list_suppliers(db_path)
    units = deps.list_units(db_path)
    boms = deps.list_boms(db_path)
    purchase_receipts = deps.list_purchase_receipts(db_path, limit=80)
    sales_orders = deps.list_sales_orders(db_path, limit=60)
    outbound_batches = deps.list_outbound_batches(db_path, limit=60)
    user = deps.current_user()
    operation_logs = deps.list_operation_logs(db_path, limit=200) if deps.is_admin(user) else []
    metrics = deps.dashboard_metrics(db_path)

    low_stock_items = sorted(
        [item for item in materials if float(item.get("suggested_purchase_qty") or 0) > 0],
        key=lambda item: (-float(item.get("suggested_purchase_qty") or 0), str(item.get("code") or "")),
    )
    shortage_sales_orders = [item for item in sales_orders if bool(item.get("has_shortage"))]
    pending_sales_orders = [item for item in sales_orders if str(item.get("status") or "") != "已出库"]
    today_label = deps.today_label()
    purchase_today_total = sum(1 for item in purchase_receipts if str(item.get("received_on") or "") == today_label)
    outbound_today_total = sum(1 for item in outbound_batches if str(item.get("shipped_on") or "") == today_label)
    recent_activity = [
        *[
            {
                "kind": "purchase",
                "title": f"采购入库 {item['receipt_no']}",
                "meta": f"{item['material_name']} · {item['received_qty']} {item['material_unit']}",
                "date_text": item["received_on"],
            }
            for item in purchase_receipts[:5]
        ],
        *[
            {
                "kind": "outbound",
                "title": f"出库批次 {item['batch_no']}",
                "meta": f"{item.get('destination') or '柬埔寨'} · {item['consumed_total']} 总消耗",
                "date_text": item["shipped_on"],
            }
            for item in outbound_batches[:5]
        ],
    ]
    recent_activity.sort(key=lambda item: str(item.get("date_text") or ""), reverse=True)
    recent_activity = recent_activity[:8]

    filtered_materials = materials_filter_rows(materials, search_text, low_only=low_only)

    filtered_boms = []
    for item in boms:
        haystack = " ".join(
            [
                str(item.get("product_code") or ""),
                str(item.get("product_name") or ""),
                str(item.get("version_text") or ""),
                str(item.get("notes") or ""),
            ]
        )
        if matches_search(haystack, search_text):
            filtered_boms.append(item)

    filtered_purchase_receipts = []
    for item in purchase_receipts:
        haystack = " ".join(
            [
                str(item.get("receipt_no") or ""),
                str(item.get("material_code") or ""),
                str(item.get("material_name") or ""),
                str(item.get("supplier_name") or ""),
                str(item.get("received_on") or ""),
            ]
        )
        if matches_search(haystack, search_text):
            filtered_purchase_receipts.append(item)

    filtered_sales_orders = []
    for item in sales_orders:
        if status_value and str(item.get("status") or "").lower() != status_value:
            continue
        haystack = " ".join(
            [
                str(item.get("order_no") or ""),
                str(item.get("sales_batch_no") or ""),
                str(item.get("customer_name") or ""),
                str(item.get("product_code") or ""),
                str(item.get("product_name") or ""),
                str(item.get("status") or ""),
            ]
        )
        if matches_search(haystack, search_text):
            filtered_sales_orders.append(item)

    filtered_suppliers = []
    for item in suppliers:
        haystack = " ".join(
            [
                str(item.get("code") or ""),
                str(item.get("name") or ""),
                str(item.get("contact_name") or ""),
                str(item.get("phone") or ""),
                str(item.get("email") or ""),
                str(item.get("address") or ""),
                str(item.get("notes") or ""),
            ]
        )
        if matches_search(haystack, search_text):
            filtered_suppliers.append(item)

    filtered_units = []
    for item in units:
        haystack = " ".join(
            [
                str(item.get("code") or ""),
                str(item.get("name") or ""),
                str(item.get("notes") or ""),
            ]
        )
        if matches_search(haystack, search_text):
            filtered_units.append(item)

    filtered_operation_logs = []
    for item in operation_logs:
        haystack = " ".join(
            [
                str(item.get("module") or ""),
                str(item.get("action") or ""),
                str(item.get("status") or ""),
                str(item.get("target_type") or ""),
                str(item.get("target_label") or ""),
                str(item.get("error_message") or ""),
                str(item.get("username") or ""),
                str(item.get("display_name") or ""),
            ]
        )
        if matches_search(haystack, search_text):
            filtered_operation_logs.append(item)

    selected_sales_order = None
    if current_view == "sales" and current_mode == "trace" and current_order_id is not None:
        for item in sales_orders:
            if int(item["id"]) == int(current_order_id):
                selected_sales_order = item
                break
        if selected_sales_order is None:
            current_mode = "list"

    procurement_trace_rows: list[dict[str, object]] = []
    if selected_sales_order is not None:
        receipts_by_material: dict[int, list[dict[str, object]]] = {}
        for receipt in purchase_receipts:
            receipts_by_material.setdefault(int(receipt["material_id"]), []).append(receipt)
        for requirement in selected_sales_order.get("requirements", []):
            material_id = int(requirement["material_id"])
            procurement_trace_rows.append(
                {
                    **requirement,
                    "receipts": receipts_by_material.get(material_id, [])[:5],
                }
            )

    material_options = [
        {
            "id": item["id"],
            "label": f"{item['code']} · {item['name']}{(' / ' + str(item.get('unit') or '')) if item.get('unit') else ''}",
            "unit": item.get("unit", ""),
            "available_qty": item.get("available_qty", 0),
        }
        for item in materials
        if bool(item.get("is_active"))
    ]
    bom_options = [
        {
            "id": item["id"],
            "label": f"{item['product_code']} · {item['product_name']}{(' / ' + item['version_text']) if item.get('version_text') else ''}",
        }
        for item in boms
        if bool(item.get("is_active"))
    ]
    sales_order_options = [
        {
            "id": item["id"],
            "label": f"{item['order_no']} · {item['customer_name']}",
            "status": item.get("status", ""),
        }
        for item in sales_orders
        if str(item.get("status") or "") != "已出库"
    ]
    supplier_options = [
        {
            "id": item["id"],
            "name": item.get("name", ""),
            "label": " · ".join(
                [part for part in [str(item.get("code") or ""), str(item.get("contact_name") or ""), str(item.get("phone") or "")] if part]
            ),
            "search_text": " ".join(
                [
                    str(item.get("name") or ""),
                    str(item.get("code") or ""),
                    str(item.get("contact_name") or ""),
                    str(item.get("phone") or ""),
                    str(item.get("email") or ""),
                    str(item.get("address") or ""),
                ]
            ),
        }
        for item in suppliers
        if bool(item.get("is_active"))
    ]
    unit_options = [
        {
            "id": item["id"],
            "name": item.get("name", ""),
            "label": " · ".join([part for part in [str(item.get("code") or ""), f"{item.get('precision_digits', 2)} 位小数"] if part]),
            "search_text": " ".join(
                [
                    str(item.get("name") or ""),
                    str(item.get("code") or ""),
                    str(item.get("notes") or ""),
                ]
            ),
        }
        for item in units
        if bool(item.get("is_active"))
    ]

    nav_items = [
        {
            "id": "dashboard",
            "label": "首页",
            "icon": "layout-dashboard",
            "count": metrics["low_stock_count"],
            "count_label": "预警",
            "href": materials_erp_url("dashboard"),
        },
        {
            "id": "sales",
            "label": "销售管理",
            "icon": "briefcase-business",
            "count": len(pending_sales_orders),
            "count_label": "待办",
            "href": materials_erp_url("sales"),
        },
        {
            "id": "bom",
            "label": "BOM 管理",
            "icon": "git-branch-plus",
            "count": len(boms),
            "count_label": "清单",
            "href": materials_erp_url("bom"),
        },
        {
            "id": "purchase",
            "label": "采购管理",
            "icon": "shopping-cart",
            "count": len(purchase_receipts),
            "count_label": "入库",
            "href": materials_erp_url("purchase"),
        },
        {
            "id": "inventory",
            "label": "库存管理",
            "icon": "boxes",
            "count": len(materials),
            "count_label": "物料",
            "href": materials_erp_url("inventory"),
        },
        {
            "id": "base",
            "label": "基本资料",
            "icon": "database",
            "count": len(suppliers) + len(units),
            "count_label": "资料",
            "href": materials_erp_url("base"),
            "is_active": current_view in {"base", "units"},
            "flyout_columns": [
                {
                    "title": "基础资料",
                    "items": [
                        {"label": "供应商信息", "href": materials_erp_url("base"), "is_active": current_view == "base"},
                        {"label": "计量单位", "href": materials_erp_url("units"), "is_active": current_view == "units"},
                    ],
                }
            ],
        },
    ]
    if deps.is_admin(user):
        nav_items.append(
            {
                "id": "logs",
                "label": "操作日志",
                "icon": "clipboard-list",
                "count": sum(1 for item in operation_logs if str(item.get("status") or "") == "失败"),
                "count_label": "异常",
                "href": materials_erp_url("logs"),
            }
        )

    current_view_labels = {
        "dashboard": "首页",
        "sales": "销售管理",
        "bom": "BOM 管理",
        "purchase": "采购管理",
        "inventory": "库存管理",
        "base": "基本资料",
        "units": "计量单位",
        "logs": "操作日志",
    }

    top_actions_map = {
        "dashboard": [
            {"label": "保存工作台", "href": url_for("save_materials_erp_workspace", view="dashboard"), "kind": "ghost"},
            {"label": "刷新", "href": materials_erp_url("dashboard"), "kind": "ghost"},
        ],
        "sales": [
            {"label": "新增单据", "href": materials_erp_url("sales", mode="create"), "kind": "primary"},
            {"label": "新账套订单导入", "href": url_for("materials_erp_sales_v2"), "kind": "ghost"},
            {"label": "保存页签", "href": url_for("save_materials_erp_workspace", view="sales", mode=current_mode, order_id=current_order_id), "kind": "ghost"},
            {"label": "导出表格", "href": url_for("export_materials_erp_data", view="sales", q=search_text, status=status_value), "kind": "ghost"},
            {"label": "刷新", "href": materials_erp_url("sales"), "kind": "ghost"},
        ],
        "bom": [
            {"label": "新增 BOM", "href": materials_erp_url("bom", mode="create"), "kind": "primary"},
            {"label": "模板引入", "href": materials_erp_url("bom", mode="create") + "#bom-import", "kind": "ghost"},
            {"label": "保存页签", "href": url_for("save_materials_erp_workspace", view="bom", mode=current_mode), "kind": "ghost"},
            {"label": "导出表格", "href": url_for("export_materials_erp_data", view="bom", q=search_text), "kind": "ghost"},
            {"label": "刷新", "href": materials_erp_url("bom"), "kind": "ghost"},
        ],
        "purchase": [
            {"label": "新增入库", "href": materials_erp_url("purchase", mode="create"), "kind": "primary"},
            {"label": "模板引入", "href": materials_erp_url("purchase", mode="create") + "#purchase-import", "kind": "ghost"},
            {"label": "保存页签", "href": url_for("save_materials_erp_workspace", view="purchase", mode=current_mode), "kind": "ghost"},
            {"label": "导出表格", "href": url_for("export_materials_erp_data", view="purchase", q=search_text), "kind": "ghost"},
            {"label": "刷新", "href": materials_erp_url("purchase"), "kind": "ghost"},
        ],
        "inventory": [
            {"label": "新增物料", "href": materials_erp_url("inventory", mode="create"), "kind": "primary"},
            {"label": "模板引入", "href": materials_erp_url("inventory", mode="create") + "#inventory-import", "kind": "ghost"},
            {"label": "保存页签", "href": url_for("save_materials_erp_workspace", view="inventory", mode=current_mode), "kind": "ghost"},
            {"label": "导出表格", "href": url_for("export_materials_erp_data", view="inventory", q=search_text, low="1" if low_only else ""), "kind": "ghost"},
            {"label": "刷新", "href": materials_erp_url("inventory"), "kind": "ghost"},
        ],
        "base": [
            {"label": "新增供应商", "href": materials_erp_url("base", mode="create"), "kind": "primary"},
            {"label": "模板引入", "href": materials_erp_url("base", mode="create") + "#supplier-import", "kind": "ghost"},
            {"label": "保存页签", "href": url_for("save_materials_erp_workspace", view="base", mode=current_mode), "kind": "ghost"},
            {"label": "导出表格", "href": url_for("export_materials_erp_data", view="base", q=search_text), "kind": "ghost"},
            {"label": "刷新", "href": materials_erp_url("base"), "kind": "ghost"},
        ],
        "units": [
            {"label": "新增单位", "href": materials_erp_url("units", mode="create"), "kind": "primary"},
            {"label": "模板引入", "href": materials_erp_url("units", mode="create") + "#unit-import", "kind": "ghost"},
            {"label": "保存页签", "href": url_for("save_materials_erp_workspace", view="units", mode=current_mode), "kind": "ghost"},
            {"label": "导出表格", "href": url_for("export_materials_erp_data", view="units", q=search_text), "kind": "ghost"},
            {"label": "刷新", "href": materials_erp_url("units"), "kind": "ghost"},
        ],
        "logs": [
            {"label": "刷新", "href": materials_erp_url("logs"), "kind": "ghost"},
        ],
    }

    create_tab_titles = {
        "sales": "新增销售订单",
        "bom": "新增 BOM",
        "purchase": "新增采购入库",
        "inventory": "新增物料",
        "base": "新增供应商",
        "units": "新增单位",
    }

    tabs = load_materials_erp_tabs()
    tabs = upsert_materials_erp_tab(
        tabs,
        view=current_view,
        mode="list" if current_view == "dashboard" else current_mode,
        order_id=current_order_id if current_mode == "trace" else None,
        label=current_view_labels.get(current_view, "首页概览") if current_mode == "list" or current_view == "dashboard" else "",
        closable=False if current_view == "dashboard" and current_mode == "list" else True,
    )

    if current_mode == "list" and current_view != "dashboard":
        tabs = upsert_materials_erp_tab(
            tabs,
            view=current_view,
            mode="list",
            label=current_view_labels.get(current_view, "列表"),
            closable=True,
        )
    if current_mode == "create" and current_view in create_tab_titles:
        tabs = upsert_materials_erp_tab(
            tabs,
            view=current_view,
            mode="create",
            label=create_tab_titles[current_view],
            closable=True,
        )
    if current_mode == "trace" and selected_sales_order is not None:
        tabs = upsert_materials_erp_tab(
            tabs,
            view="sales",
            mode="trace",
            order_id=int(selected_sales_order["id"]),
            label=f"全流程跟踪 · {selected_sales_order['order_no']}",
            closable=True,
        )
    save_materials_erp_tabs(tabs)

    header_title = current_view_labels.get(current_view, "首页概览")
    header_summary = {
        "dashboard": "按工作台方式集中查看快捷发起、待办、实时数据和预警信息。",
        "sales": "围绕销售单据处理待出库、缺料和全流程跟踪，先筛选再执行。",
        "bom": "维护产品用料结构，列表先确认版本、物料数和启用状态。",
        "purchase": "按采购入库批次沉淀物料到货记录，供应商、数量和单价统一留痕。",
        "inventory": "统一查看物料主数据、当前可用、安全库存和建议补货量。",
        "base": "维护供应商档案，采购和物料录入时可直接模糊匹配带出。",
        "units": "维护计量单位，物料和 BOM 录入时可直接选择统一单位。",
        "logs": "管理员查看 ERP 关键操作的成功、失败、操作者和错误原因。",
    }.get(current_view, "")
    if current_mode == "create" and current_view in create_tab_titles:
        header_title = create_tab_titles[current_view]
        header_summary = "按单据字段录入，保存成功后自动回到对应列表核对结果。"
    if current_mode == "trace" and selected_sales_order is not None:
        header_title = f"{selected_sales_order['order_no']} 全流程跟踪"
        header_summary = "把订单、BOM、库存缺口、采购参考和出库状态放在同一张执行看板里。"

    return {
        "metrics": metrics,
        "today": today_label,
        "current_view": current_view,
        "current_mode": current_mode,
        "tabs": [
            {
                **tab,
                "href": materials_erp_tab_href(tab),
                "is_active": str(tab.get("id")) == materials_erp_tab_id(
                    current_view,
                    mode="list" if current_view == "dashboard" else current_mode,
                    order_id=current_order_id if current_mode == "trace" else None,
                ),
            }
            for tab in tabs
        ],
        "current_tab_id": materials_erp_tab_id(
            current_view,
            mode="list" if current_view == "dashboard" else current_mode,
            order_id=current_order_id if current_mode == "trace" else None,
        ),
        "current_view_label": current_view_labels.get(current_view, "首页概览"),
        "header_title": header_title,
        "header_summary": header_summary,
        "top_actions": top_actions_map.get(current_view, []),
        "search_text": search_text,
        "status_value": status_value,
        "low_only": low_only,
        "nav_items": nav_items,
        "materials": materials,
        "filtered_materials": filtered_materials,
        "suppliers": suppliers,
        "filtered_suppliers": filtered_suppliers,
        "units": units,
        "filtered_units": filtered_units,
        "operation_logs": operation_logs,
        "filtered_operation_logs": filtered_operation_logs,
        "boms": boms,
        "filtered_boms": filtered_boms,
        "purchase_receipts": purchase_receipts,
        "filtered_purchase_receipts": filtered_purchase_receipts,
        "sales_orders": sales_orders,
        "filtered_sales_orders": filtered_sales_orders,
        "outbound_batches": outbound_batches,
        "low_stock_items": low_stock_items,
        "shortage_sales_orders": shortage_sales_orders,
        "pending_sales_orders": pending_sales_orders,
        "selected_sales_order": selected_sales_order,
        "procurement_trace_rows": procurement_trace_rows,
        "purchase_today_total": purchase_today_total,
        "outbound_today_total": outbound_today_total,
        "recent_activity": recent_activity,
        "material_options": material_options,
        "bom_options": bom_options,
        "sales_order_options": sales_order_options,
        "supplier_options": supplier_options,
        "unit_options": unit_options,
        "material_route": url_for("create_materials_erp_material_route"),
        "material_update_route": url_for("update_materials_erp_material_route"),
        "supplier_route": url_for("create_materials_erp_supplier_route"),
        "unit_route": url_for("create_materials_erp_unit_route"),
        "bom_route": url_for("create_materials_erp_bom_route"),
        "purchase_route": url_for("create_materials_erp_purchase_route"),
        "sales_route": url_for("create_materials_erp_sales_route"),
        "outbound_route": url_for("create_materials_erp_outbound_route"),
        "manual_outbound_route": url_for("create_materials_erp_manual_outbound_route"),
        "dashboard_route": materials_erp_url("dashboard"),
        "bom_line_slots": materials_erp_blank_lines(6),
        "manual_outbound_line_slots": materials_erp_blank_lines(8),
    }
