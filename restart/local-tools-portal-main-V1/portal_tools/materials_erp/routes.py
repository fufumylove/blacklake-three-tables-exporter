from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from flask import Flask, flash, g, redirect, render_template, request, url_for

TOOL_KEY = "materials_erp"
CSV_MIMETYPE = "text/csv; charset=utf-8"


@dataclass(frozen=True)
class MaterialsErpRouteDeps:
    tool_map: Mapping[str, dict[str, object]]
    script_directory: Callable[[], object]
    base_template_context: Callable[[object], dict[str, object]]
    catalog_entry_by_key: Callable[..., dict[str, object] | None]
    official_catalog_key: Callable[[str], str]
    tool_route: Callable[[dict[str, object]], str]
    tool_usage_guide: Callable[[dict[str, object]], object]
    require_feature_access: Callable[[str, str], object | None]
    is_admin: Callable[[dict[str, object] | None], bool]
    current_view: Callable[[], str]
    current_mode: Callable[[], str]
    current_order_id: Callable[[], int | None]
    url: Callable[..., str]
    redirect_to: Callable[..., object]
    view_model: Callable[[], dict[str, object]]
    load_tabs: Callable[[], list[dict[str, object]]]
    save_tabs: Callable[[list[dict[str, object]]], None]
    default_tabs: Callable[[], list[dict[str, object]]]
    tab_href: Callable[[dict[str, object]], str]
    csv_bytes: Callable[[list[str], list[list[object]]], bytes]
    send_archived_bytes: Callable[..., object]
    ensure_db: Callable[[], Path]
    search_value: Callable[[], str]
    status_value: Callable[[], str]
    low_only: Callable[[], bool]
    matches_search: Callable[[str, str], bool]
    filter_materials: Callable[..., list[dict[str, object]]]
    list_materials: Callable[..., list[dict[str, object]]]
    list_suppliers: Callable[..., list[dict[str, object]]]
    list_units: Callable[..., list[dict[str, object]]]
    list_boms: Callable[..., list[dict[str, object]]]
    list_purchase_receipts: Callable[..., list[dict[str, object]]]
    list_sales_orders: Callable[..., list[dict[str, object]]]
    create_supplier: Callable[..., dict[str, object]]
    create_unit: Callable[..., dict[str, object]]
    create_material: Callable[..., dict[str, object]]
    update_material: Callable[..., dict[str, object]]
    create_bom: Callable[..., dict[str, object]]
    create_purchase_receipt: Callable[..., dict[str, object]]
    create_sales_order: Callable[..., dict[str, object]]
    create_outbound_batch: Callable[..., dict[str, object]]
    record_operation: Callable[..., None]
    current_user_id: Callable[[], int | None]


def register_materials_erp_routes(app: Flask, deps: MaterialsErpRouteDeps) -> None:
    app.add_url_rule("/materials-erp", endpoint="materials_erp_home", view_func=lambda: materials_erp_home(deps), methods=["GET"])
    app.add_url_rule("/materials-erp/tab/close", endpoint="close_materials_erp_tab", view_func=lambda: close_materials_erp_tab(deps), methods=["GET"])
    app.add_url_rule("/materials-erp/save", endpoint="save_materials_erp_workspace", view_func=lambda: save_materials_erp_workspace(deps), methods=["GET"])
    app.add_url_rule("/materials-erp/template", endpoint="download_materials_erp_template", view_func=lambda: download_materials_erp_template(deps), methods=["GET"])
    app.add_url_rule("/materials-erp/export", endpoint="export_materials_erp_data", view_func=lambda: export_materials_erp_data(deps), methods=["GET"])
    app.add_url_rule("/erp/materials-erp/suppliers", endpoint="create_materials_erp_supplier_route", view_func=lambda: create_materials_erp_supplier_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/units", endpoint="create_materials_erp_unit_route", view_func=lambda: create_materials_erp_unit_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/materials", endpoint="create_materials_erp_material_route", view_func=lambda: create_materials_erp_material_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/materials/update", endpoint="update_materials_erp_material_route", view_func=lambda: update_materials_erp_material_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/boms", endpoint="create_materials_erp_bom_route", view_func=lambda: create_materials_erp_bom_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/purchases", endpoint="create_materials_erp_purchase_route", view_func=lambda: create_materials_erp_purchase_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/sales", endpoint="create_materials_erp_sales_route", view_func=lambda: create_materials_erp_sales_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/outbound", endpoint="create_materials_erp_outbound_route", view_func=lambda: create_materials_erp_outbound_route(deps), methods=["POST"])
    app.add_url_rule("/erp/materials-erp/outbound/manual", endpoint="create_materials_erp_manual_outbound_route", view_func=lambda: create_materials_erp_manual_outbound_route(deps), methods=["POST"])


def _require_erp_access(deps: MaterialsErpRouteDeps):
    return deps.require_feature_access(TOOL_KEY, deps.url(deps.current_view()))


def materials_erp_home(deps: MaterialsErpRouteDeps):
    redirect_response = _require_erp_access(deps)
    if redirect_response is not None:
        return redirect_response
    if deps.current_view() == "logs" and not deps.is_admin(getattr(g, "auth_user", None)):
        flash("只有管理员可以查看 ERP 操作日志。")
        return redirect(deps.url("dashboard"))

    tool = deps.tool_map.get(TOOL_KEY)
    if tool is None:
        return redirect(url_for("index"))

    script_directory = deps.script_directory()
    context = deps.base_template_context(script_directory)
    catalog_tool = deps.catalog_entry_by_key(script_directory, deps.official_catalog_key(TOOL_KEY)) or {}
    context["tool"] = {
        **tool,
        **catalog_tool,
        "route": deps.tool_route(tool),
        "run_route": url_for(str(tool["run_endpoint"])),
        "source_kind": "official",
    }
    context["tool_usage"] = deps.tool_usage_guide(tool)
    context["materials_erp"] = deps.view_model()
    return render_template("materials_erp.html", **context)


def close_materials_erp_tab(deps: MaterialsErpRouteDeps):
    redirect_response = _require_erp_access(deps)
    if redirect_response is not None:
        return redirect_response

    tab_id = str(request.args.get("tab_id") or "").strip()
    current_tab_id = str(request.args.get("current_tab_id") or "").strip()
    current_view = deps.current_view()
    current_mode = deps.current_mode()
    current_order_id = deps.current_order_id()

    tabs = deps.load_tabs()
    remaining = [tab for tab in tabs if str(tab.get("id")) != tab_id or not bool(tab.get("closable", True))]
    if not remaining:
        remaining = deps.default_tabs()
    deps.save_tabs(remaining)

    if tab_id == current_tab_id:
        target = remaining[-1]
        return redirect(deps.tab_href(target))
    return redirect(deps.url(current_view, mode=current_mode, order_id=current_order_id))


def save_materials_erp_workspace(deps: MaterialsErpRouteDeps):
    redirect_response = _require_erp_access(deps)
    if redirect_response is not None:
        return redirect_response
    deps.save_tabs(deps.load_tabs())
    flash("当前 ERP 标签和页面状态已保存。")
    return redirect(deps.url(deps.current_view(), mode=deps.current_mode(), order_id=deps.current_order_id()))


def download_materials_erp_template(deps: MaterialsErpRouteDeps):
    redirect_response = _require_erp_access(deps)
    if redirect_response is not None:
        return redirect_response

    view = deps.current_view()
    if view == "sales":
        headers = ["order_no", "sales_batch_no", "customer_name", "bom_product_code", "ordered_qty", "order_on", "planned_ship_on", "notes"]
    elif view == "bom":
        headers = ["product_code", "product_name", "version_text", "unit", "notes", "material_code", "usage_qty", "material_unit", "bom_waste_rate", "line_note"]
    elif view == "purchase":
        headers = ["receipt_no", "material_code", "supplier_name", "received_on", "received_qty", "unit_cost", "notes"]
    elif view == "base":
        headers = ["supplier_code", "supplier_name", "contact_name", "phone", "email", "address", "notes"]
    elif view == "units":
        headers = ["unit_code", "unit_name", "precision_digits", "notes"]
    else:
        headers = ["code", "name", "spec_text", "unit", "safety_stock", "opening_qty", "supplier_name", "region", "notes"]

    payload = deps.csv_bytes(headers, [])
    return deps.send_archived_bytes(
        payload,
        download_name=f"materials_erp_{view}_template.csv",
        mimetype=CSV_MIMETYPE,
    )


def export_materials_erp_data(deps: MaterialsErpRouteDeps):
    redirect_response = _require_erp_access(deps)
    if redirect_response is not None:
        return redirect_response

    db_path = deps.ensure_db()
    view = deps.current_view()
    search_text = deps.search_value()
    status_value = deps.status_value()
    low_only = deps.low_only()

    if view == "sales":
        rows = []
        for item in deps.list_sales_orders(db_path, limit=1000):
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
            if not deps.matches_search(haystack, search_text):
                continue
            rows.append(
                [
                    item.get("order_no", ""),
                    item.get("sales_batch_no", ""),
                    item.get("customer_name", ""),
                    item.get("product_code", ""),
                    item.get("product_name", ""),
                    item.get("ordered_qty", 0),
                    item.get("status", ""),
                    item.get("order_on", ""),
                    item.get("planned_ship_on", ""),
                    "是" if item.get("has_shortage") else "否",
                ]
            )
        payload = deps.csv_bytes(
            ["销售单号", "销售批次号", "客户名称", "产品编号", "产品名称", "数量", "状态", "下单日期", "计划出货日期", "是否缺料"],
            rows,
        )
    elif view == "bom":
        rows = []
        for item in deps.list_boms(db_path):
            haystack = " ".join(
                [
                    str(item.get("product_code") or ""),
                    str(item.get("product_name") or ""),
                    str(item.get("version_text") or ""),
                    str(item.get("notes") or ""),
                ]
            )
            if not deps.matches_search(haystack, search_text):
                continue
            for line in item.get("lines", []):
                rows.append(
                    [
                        item.get("product_code", ""),
                        item.get("product_name", ""),
                        item.get("version_text", ""),
                        line.get("material_code", ""),
                        line.get("material_name", ""),
                        line.get("usage_qty", 0),
                        line.get("material_unit", ""),
                        line.get("material_waste_rate", 0),
                        line.get("note", ""),
                    ]
                )
        payload = deps.csv_bytes(
            ["产品编号", "产品名称", "版本", "物料编号", "物料名称", "单件用量", "单位", "BOM行损耗率", "备注"],
            rows,
        )
    elif view == "purchase":
        rows = []
        for item in deps.list_purchase_receipts(db_path, limit=1000):
            haystack = " ".join(
                [
                    str(item.get("receipt_no") or ""),
                    str(item.get("material_code") or ""),
                    str(item.get("material_name") or ""),
                    str(item.get("supplier_name") or ""),
                    str(item.get("received_on") or ""),
                ]
            )
            if not deps.matches_search(haystack, search_text):
                continue
            rows.append(
                [
                    item.get("receipt_no", ""),
                    item.get("received_on", ""),
                    item.get("material_code", ""),
                    item.get("material_name", ""),
                    item.get("supplier_name", ""),
                    item.get("received_qty", 0),
                    item.get("material_unit", ""),
                    item.get("unit_cost", 0),
                    item.get("notes", ""),
                ]
            )
        payload = deps.csv_bytes(
            ["采购批次号", "入库日期", "物料编号", "物料名称", "供应商", "入库数量", "单位", "参考单价", "备注"],
            rows,
        )
    elif view == "base":
        rows = []
        for item in deps.list_suppliers(db_path):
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
            if not deps.matches_search(haystack, search_text):
                continue
            rows.append(
                [
                    item.get("code", ""),
                    item.get("name", ""),
                    item.get("contact_name", ""),
                    item.get("phone", ""),
                    item.get("email", ""),
                    item.get("address", ""),
                    "启用" if item.get("is_active") else "停用",
                    item.get("notes", ""),
                ]
            )
        payload = deps.csv_bytes(
            ["供应商编号", "供应商名称", "联系人", "电话", "邮箱", "地址", "状态", "备注"],
            rows,
        )
    elif view == "units":
        rows = []
        for item in deps.list_units(db_path):
            haystack = " ".join(
                [
                    str(item.get("code") or ""),
                    str(item.get("name") or ""),
                    str(item.get("notes") or ""),
                ]
            )
            if not deps.matches_search(haystack, search_text):
                continue
            rows.append(
                [
                    item.get("code", ""),
                    item.get("name", ""),
                    item.get("precision_digits", 2),
                    "启用" if item.get("is_active") else "停用",
                    item.get("notes", ""),
                ]
            )
        payload = deps.csv_bytes(
            ["单位编号", "单位名称", "小数位数", "状态", "备注"],
            rows,
        )
    else:
        rows = []
        for item in deps.filter_materials(deps.list_materials(db_path), search_text, low_only=low_only):
            rows.append(
                [
                    item.get("code", ""),
                    item.get("name", ""),
                    item.get("spec_text", ""),
                    item.get("unit", ""),
                    item.get("opening_qty", 0),
                    item.get("received_qty", 0),
                    item.get("outbound_qty", 0),
                    item.get("available_qty", 0),
                    item.get("safety_stock", 0),
                    item.get("suggested_purchase_qty", 0),
                    item.get("supplier_name", ""),
                    item.get("region", ""),
                ]
            )
        payload = deps.csv_bytes(
            ["物料编号", "物料名称", "规格", "单位", "期初库存", "采购入库", "累计出库", "当前可用", "安全库存", "建议补货", "默认供应商", "区域"],
            rows,
        )

    return deps.send_archived_bytes(
        payload,
        download_name=f"materials_erp_{view}_export.csv",
        mimetype=CSV_MIMETYPE,
    )


def create_materials_erp_supplier_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response
    target_label = request.form.get("name", "")
    try:
        supplier = deps.create_supplier(
            deps.ensure_db(),
            code=request.form.get("code", ""),
            name=target_label,
            contact_name=request.form.get("contact_name", ""),
            phone=request.form.get("phone", ""),
            email=request.form.get("email", ""),
            address=request.form.get("address", ""),
            notes=request.form.get("notes", ""),
        )
        deps.record_operation(
            module="基本资料",
            action="新增供应商",
            status="成功",
            target_type="供应商",
            target_label=str(supplier.get("name") or target_label),
            details={"code": supplier.get("code", ""), "phone": supplier.get("phone", "")},
        )
        flash("供应商已创建。")
    except Exception as exc:
        deps.record_operation(
            module="基本资料",
            action="新增供应商",
            status="失败",
            target_type="供应商",
            target_label=target_label,
            error_message=str(exc),
        )
        flash(f"供应商创建失败：{exc}")
    return deps.redirect_to(deps.current_view())


def create_materials_erp_unit_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response
    target_label = request.form.get("name", "")
    try:
        unit = deps.create_unit(
            deps.ensure_db(),
            code=request.form.get("code", ""),
            name=target_label,
            precision_digits=request.form.get("precision_digits", ""),
            notes=request.form.get("notes", ""),
        )
        deps.record_operation(
            module="基本资料",
            action="新增单位",
            status="成功",
            target_type="计量单位",
            target_label=str(unit.get("name") or target_label),
            details={"code": unit.get("code", ""), "precision_digits": unit.get("precision_digits", 2)},
        )
        flash("单位已创建。")
    except Exception as exc:
        deps.record_operation(
            module="基本资料",
            action="新增单位",
            status="失败",
            target_type="计量单位",
            target_label=target_label,
            error_message=str(exc),
        )
        flash(f"单位创建失败：{exc}")
    return deps.redirect_to(deps.current_view())


def create_materials_erp_material_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response
    target_label = " · ".join([part for part in [request.form.get("code", ""), request.form.get("name", "")] if str(part or "").strip()])
    try:
        material = deps.create_material(
            deps.ensure_db(),
            code=request.form.get("code", ""),
            name=request.form.get("name", ""),
            spec_text=request.form.get("spec_text", ""),
            unit=request.form.get("unit", ""),
            waste_rate=0,
            safety_stock=request.form.get("safety_stock", ""),
            opening_qty=request.form.get("opening_qty", ""),
            supplier_name=request.form.get("supplier_name", ""),
            region=request.form.get("region", ""),
            notes=request.form.get("notes", ""),
        )
        deps.record_operation(
            module="库存管理",
            action="新增物料",
            status="成功",
            target_type="物料",
            target_label=f"{material.get('code')} · {material.get('name')}",
            details={"unit": material.get("unit", ""), "supplier_name": material.get("supplier_name", "")},
        )
        flash("物料已创建。")
    except Exception as exc:
        deps.record_operation(
            module="库存管理",
            action="新增物料",
            status="失败",
            target_type="物料",
            target_label=target_label,
            error_message=str(exc),
        )
        flash(f"物料创建失败：{exc}")
    return deps.redirect_to(deps.current_view())


def update_materials_erp_material_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response
    material_id = int(request.form.get("material_id", "0"))
    target_label = request.form.get("name", "") or f"物料 ID {material_id}"
    try:
        material = deps.update_material(
            deps.ensure_db(),
            material_id,
            name=request.form.get("name", ""),
            spec_text=request.form.get("spec_text", ""),
            unit=request.form.get("unit", ""),
            waste_rate=0,
            safety_stock=request.form.get("safety_stock", ""),
            opening_qty=request.form.get("opening_qty", ""),
            supplier_name=request.form.get("supplier_name", ""),
            region=request.form.get("region", ""),
            notes=request.form.get("notes", ""),
            is_active=request.form.get("is_active", "1"),
        )
        deps.record_operation(
            module="库存管理",
            action="更新物料",
            status="成功",
            target_type="物料",
            target_label=f"{material.get('code')} · {material.get('name')}",
            details={"unit": material.get("unit", ""), "supplier_name": material.get("supplier_name", "")},
        )
        flash("物料资料已更新。")
    except Exception as exc:
        deps.record_operation(
            module="库存管理",
            action="更新物料",
            status="失败",
            target_type="物料",
            target_label=target_label,
            error_message=str(exc),
        )
        flash(f"物料更新失败：{exc}")
    return deps.redirect_to(deps.current_view())


def create_materials_erp_bom_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response

    material_ids = request.form.getlist("bom_material_id")
    usage_qtys = request.form.getlist("bom_usage_qty")
    units = request.form.getlist("bom_unit")
    waste_rates = request.form.getlist("bom_waste_rate")
    notes = request.form.getlist("bom_line_note")
    line_total = max(len(material_ids), len(usage_qtys), len(units), len(waste_rates), len(notes))
    lines: list[dict[str, object]] = []
    for index in range(line_total):
        lines.append(
            {
                "material_id": material_ids[index] if index < len(material_ids) else "",
                "usage_qty": usage_qtys[index] if index < len(usage_qtys) else "",
                "unit": units[index] if index < len(units) else "",
                "waste_rate": waste_rates[index] if index < len(waste_rates) else "",
                "note": notes[index] if index < len(notes) else "",
            }
        )

    target_label = " · ".join([part for part in [request.form.get("product_code", ""), request.form.get("product_name", "")] if str(part or "").strip()])
    try:
        bom = deps.create_bom(
            deps.ensure_db(),
            product_code=request.form.get("product_code", ""),
            product_name=request.form.get("product_name", ""),
            version_text=request.form.get("version_text", ""),
            unit=request.form.get("unit", ""),
            notes=request.form.get("notes", ""),
            lines=lines,
        )
        deps.record_operation(
            module="BOM 管理",
            action="新增 BOM",
            status="成功",
            target_type="BOM",
            target_label=f"{bom.get('product_code')} · {bom.get('product_name')}",
            details={"version": bom.get("version_text", ""), "line_count": len(bom.get("lines", []))},
        )
        flash("BOM 已创建。")
    except Exception as exc:
        deps.record_operation(
            module="BOM 管理",
            action="新增 BOM",
            status="失败",
            target_type="BOM",
            target_label=target_label,
            error_message=str(exc),
            details={"line_count": line_total},
        )
        flash(f"BOM 创建失败：{exc}")
    return deps.redirect_to(deps.current_view())


def create_materials_erp_purchase_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response
    target_label = request.form.get("receipt_no", "")
    try:
        receipt = deps.create_purchase_receipt(
            deps.ensure_db(),
            receipt_no=target_label,
            material_id=request.form.get("material_id", ""),
            supplier_name=request.form.get("supplier_name", ""),
            received_on=request.form.get("received_on", ""),
            received_qty=request.form.get("received_qty", ""),
            unit_cost=request.form.get("unit_cost", ""),
            notes=request.form.get("notes", ""),
            created_by_user_id=deps.current_user_id(),
        )
        deps.record_operation(
            module="采购管理",
            action="新增采购入库",
            status="成功",
            target_type="采购入库",
            target_label=str(receipt.get("receipt_no") or target_label),
            details={
                "material": f"{receipt.get('material_code')} · {receipt.get('material_name')}",
                "supplier_name": receipt.get("supplier_name", ""),
                "received_qty": receipt.get("received_qty", 0),
            },
        )
        flash("采购入库批次已登记。")
    except Exception as exc:
        deps.record_operation(
            module="采购管理",
            action="新增采购入库",
            status="失败",
            target_type="采购入库",
            target_label=target_label,
            error_message=str(exc),
            details={"supplier_name": request.form.get("supplier_name", ""), "material_id": request.form.get("material_id", "")},
        )
        flash(f"采购入库登记失败：{exc}")
    return deps.redirect_to(deps.current_view())


def create_materials_erp_sales_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response
    target_label = request.form.get("order_no", "")
    try:
        sales_order = deps.create_sales_order(
            deps.ensure_db(),
            order_no=target_label,
            sales_batch_no=request.form.get("sales_batch_no", ""),
            customer_name=request.form.get("customer_name", ""),
            bom_id=request.form.get("bom_id", ""),
            ordered_qty=request.form.get("ordered_qty", ""),
            order_on=request.form.get("order_on", ""),
            planned_ship_on=request.form.get("planned_ship_on", ""),
            notes=request.form.get("notes", ""),
            created_by_user_id=deps.current_user_id(),
        )
        deps.record_operation(
            module="销售管理",
            action="新增销售订单",
            status="成功",
            target_type="销售订单",
            target_label=str(sales_order.get("order_no") or target_label),
            details={
                "customer_name": sales_order.get("customer_name", ""),
                "ordered_qty": sales_order.get("ordered_qty", 0),
                "bom": sales_order.get("product_name", "") or sales_order.get("product_code", ""),
            },
        )
        flash("销售订单已创建。")
    except Exception as exc:
        deps.record_operation(
            module="销售管理",
            action="新增销售订单",
            status="失败",
            target_type="销售订单",
            target_label=target_label,
            error_message=str(exc),
            details={"customer_name": request.form.get("customer_name", ""), "bom_id": request.form.get("bom_id", "")},
        )
        flash(f"销售订单创建失败：{exc}")
    return deps.redirect_to(deps.current_view())


def create_materials_erp_outbound_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response
    target_label = request.form.get("batch_no", "")
    try:
        outbound = deps.create_outbound_batch(
            deps.ensure_db(),
            batch_no=target_label,
            shipped_on=request.form.get("shipped_on", ""),
            destination=request.form.get("destination", ""),
            notes=request.form.get("notes", ""),
            sales_order_id=int(request.form.get("sales_order_id", "0")) if str(request.form.get("sales_order_id", "")).strip() else None,
            created_by_user_id=deps.current_user_id(),
        )
        deps.record_operation(
            module="销售管理",
            action="自动出库",
            status="成功",
            target_type="出库批次",
            target_label=str(outbound.get("batch_no") or target_label),
            details={"sales_order_id": request.form.get("sales_order_id", ""), "consumed_total": outbound.get("consumed_total", 0)},
        )
        flash("销售订单已按 BOM 自动出库。")
    except Exception as exc:
        deps.record_operation(
            module="销售管理",
            action="自动出库",
            status="失败",
            target_type="出库批次",
            target_label=target_label,
            error_message=str(exc),
            details={"sales_order_id": request.form.get("sales_order_id", "")},
        )
        flash(f"自动出库失败：{exc}")
    return deps.redirect_to(deps.current_view())


def create_materials_erp_manual_outbound_route(deps: MaterialsErpRouteDeps):
    target_url = deps.url(deps.current_view())
    redirect_response = deps.require_feature_access(TOOL_KEY, target_url)
    if redirect_response is not None:
        return redirect_response

    material_ids = request.form.getlist("manual_material_id")
    base_qtys = request.form.getlist("manual_base_qty")
    notes = request.form.getlist("manual_line_note")
    line_total = max(len(material_ids), len(base_qtys), len(notes))
    lines: list[dict[str, object]] = []
    for index in range(line_total):
        lines.append(
            {
                "material_id": material_ids[index] if index < len(material_ids) else "",
                "base_qty": base_qtys[index] if index < len(base_qtys) else "",
                "note": notes[index] if index < len(notes) else "",
            }
        )

    target_label = request.form.get("batch_no", "")
    try:
        outbound = deps.create_outbound_batch(
            deps.ensure_db(),
            batch_no=target_label,
            shipped_on=request.form.get("shipped_on", ""),
            destination=request.form.get("destination", ""),
            notes=request.form.get("notes", ""),
            manual_lines=lines,
            created_by_user_id=deps.current_user_id(),
        )
        deps.record_operation(
            module="销售管理",
            action="手工出库",
            status="成功",
            target_type="出库批次",
            target_label=str(outbound.get("batch_no") or target_label),
            details={"line_count": len(outbound.get("items", [])), "consumed_total": outbound.get("consumed_total", 0)},
        )
        flash("手工出库批次已登记。")
    except Exception as exc:
        deps.record_operation(
            module="销售管理",
            action="手工出库",
            status="失败",
            target_type="出库批次",
            target_label=target_label,
            error_message=str(exc),
            details={"line_count": line_total},
        )
        flash(f"手工出库失败：{exc}")
    return deps.redirect_to(deps.current_view())
