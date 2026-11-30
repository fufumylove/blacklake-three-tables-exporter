from __future__ import annotations

import io
import re
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from flask import Flask, flash, redirect, request, send_file, session, url_for

from .service import (
    PurchaseInboundRuntimeDeps,
    ensure_purchase_detail_template_path,
    ensure_purchase_doc_template_path,
    ensure_purchase_inbound_template_path,
    ensure_purchase_supplier_address_book_path,
    ensure_purchase_supplier_map_path,
    load_purchase_supplier_address_rows,
    load_purchase_supplier_rows,
    purchase_supplier_short_conflict_messages,
    save_purchase_supplier_rows,
)


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MISSING_SUPPLIER_HEADER_LIMIT = 12


@dataclass(frozen=True)
class PurchaseToolRouteDeps:
    runtime: PurchaseInboundRuntimeDeps
    tool_map: dict[str, dict[str, object]]
    set_audit_context: Callable[..., None]
    save_uploaded_workbook: Callable[..., Path]
    record_tool_run_event: Callable[..., None]
    send_archived_bytes: Callable[..., object]


def register_purchase_tool_routes(app: Flask, deps: PurchaseToolRouteDeps) -> None:
    app.add_url_rule(
        "/tools/purchase-supplier-map/download",
        endpoint="download_purchase_supplier_map",
        view_func=lambda: download_purchase_supplier_map(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/run/purchase-supplier-map",
        endpoint="save_purchase_supplier_map",
        view_func=lambda: save_purchase_supplier_map(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/purchase-inbound",
        endpoint="run_purchase_inbound",
        view_func=lambda: run_purchase_inbound(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/purchase-inbound-dispatch",
        endpoint="run_purchase_dispatch",
        view_func=lambda: run_purchase_dispatch(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/purchase-supplier-split",
        endpoint="run_purchase_supplier_split",
        view_func=lambda: run_purchase_supplier_split(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/tools/purchase-supplier-addresses/download",
        endpoint="download_purchase_supplier_address_book",
        view_func=lambda: download_purchase_supplier_address_book(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/run/purchase-supplier-addresses/update",
        endpoint="update_purchase_supplier_address_book",
        view_func=lambda: update_purchase_supplier_address_book(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/purchase-supplier-addresses",
        endpoint="run_purchase_supplier_address_fill",
        view_func=lambda: run_purchase_supplier_address_fill(deps),
        methods=["POST"],
    )


def download_purchase_supplier_map(deps: PurchaseToolRouteDeps):
    map_path = ensure_purchase_supplier_map_path(deps.runtime)
    return send_file(
        map_path,
        as_attachment=True,
        download_name="供应商简称维护表.xlsx",
        mimetype=EXCEL_MIMETYPE,
    )


def download_purchase_supplier_address_book(deps: PurchaseToolRouteDeps):
    book_path = ensure_purchase_supplier_address_book_path(deps.runtime)
    return send_file(
        book_path,
        as_attachment=True,
        download_name="供应商地址维护表.xlsx",
        mimetype=EXCEL_MIMETYPE,
    )


def _missing_supplier_address_message(missing_count: int, missing_suppliers: list[str]) -> str:
    if missing_count <= 0:
        return ""
    visible_names = [name for name in missing_suppliers if str(name).strip()][:MISSING_SUPPLIER_HEADER_LIMIT]
    if not visible_names:
        return f"缺失 {missing_count} 个供应商地址，请更新供应商列表后重新生成。"

    names_text = "、".join(visible_names)
    if missing_count > len(visible_names):
        return f"缺失 {missing_count} 个供应商地址，先显示前 {len(visible_names)} 个：{names_text}。请更新供应商列表后重新生成。"
    return f"缺失 {missing_count} 个供应商地址：{names_text}。请更新供应商列表后重新生成。"


def save_purchase_supplier_map(deps: PurchaseToolRouteDeps):
    supplier_names = request.form.getlist("supplier_name")
    supplier_shorts = request.form.getlist("supplier_short")

    row_count = max(len(supplier_names), len(supplier_shorts))
    rows: list[dict[str, str]] = []
    for index in range(row_count):
        rows.append(
            {
                "供应商全称": (supplier_names[index] if index < len(supplier_names) else "").strip(),
                "供应商简称": (supplier_shorts[index] if index < len(supplier_shorts) else "").strip(),
            }
        )

    conflict_messages = purchase_supplier_short_conflict_messages(rows)
    if conflict_messages:
        flash("简称重复，当前不可保存：" + " ".join(conflict_messages[:5]))
        return redirect(url_for("tool_page", tool_id="purchase_supplier_map"))

    save_purchase_supplier_rows(deps.runtime, rows)
    flash("供应商简称维护表已保存，后续生成进仓数据会直接读取这一份。")
    return redirect(url_for("tool_page", tool_id="purchase_supplier_map"))


def update_purchase_supplier_address_book(deps: PurchaseToolRouteDeps):
    from processors import update_supplier_address_book

    started_at = time.time()
    tool_key = "purchase_supplier_addresses"
    tool = deps.tool_map[tool_key]
    tool_name = str(tool["name"])
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    upload = request.files.get("address_file")
    upload_count = int(bool(upload and getattr(upload, "filename", "")))

    with tempfile.TemporaryDirectory(prefix="purchase_supplier_addresses_update_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            source_path = deps.save_uploaded_workbook(upload, workdir, "供应商列表 Excel")
            result = update_supplier_address_book(
                ensure_purchase_supplier_address_book_path(deps.runtime),
                source_path,
            )
        except Exception as exc:
            deps.record_tool_run_event(
                tool_key=tool_key,
                tool_name=tool_name,
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=upload_count,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"供应商地址库更新失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=["供应商地址维护表.xlsx"],
        metadata={
            "total_count": result.total_count,
            "added_count": result.added_count,
            "updated_count": result.updated_count,
            "imported_count": result.imported_count,
            "skipped_count": result.skipped_count,
            "source_sheet": result.source_sheet,
        },
    )
    flash(
        f"供应商地址库已更新：导入 {result.imported_count} 条，新增 {result.added_count} 条，更新 {result.updated_count} 条，跳过 {result.skipped_count} 行。"
    )
    return redirect(url_for("tool_page", tool_id=tool_key))


def run_purchase_inbound(deps: PurchaseToolRouteDeps):
    from processors import (
        build_purchase_inbound_workbook_bytes,
        default_output_name,
        prepare_purchase_inbound_context,
    )

    started_at = time.time()
    deps.set_audit_context(tool_key="purchase_inbound", tool_name="进仓数据生成", source_kind="official_tool")
    kmart_upload = request.files.get("kmart_file")
    target_upload = request.files.get("target_file")
    if not kmart_upload or not str(getattr(kmart_upload, "filename", "") or "").strip():
        deps.record_tool_run_event(
            tool_key="purchase_inbound",
            tool_name="进仓数据生成",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="请先选择 Kmart 总数据表。",
        )
        flash("请先选择 Kmart 总数据表。")
        return redirect(url_for("tool_page", tool_id="purchase_inbound"))
    if not target_upload or not str(getattr(target_upload, "filename", "") or "").strip():
        deps.record_tool_run_event(
            tool_key="purchase_inbound",
            tool_name="进仓数据生成",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=1,
            output_names=[],
            error_message="请先选择 Target 总数据表。",
        )
        flash("请先选择 Target 总数据表。")
        return redirect(url_for("tool_page", tool_id="purchase_inbound"))

    with tempfile.TemporaryDirectory(prefix="purchase_inbound_portal_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            kmart_path = deps.save_uploaded_workbook(kmart_upload, workdir, "Kmart 总数据表")
            target_path = deps.save_uploaded_workbook(target_upload, workdir, "Target 总数据表")
            supplier_rows = load_purchase_supplier_rows(deps.runtime)
            context = prepare_purchase_inbound_context(kmart_path, target_path, supplier_rows)
            session["purchase_inbound_booking_code_hint"] = context.booking_code
            save_purchase_supplier_rows(deps.runtime, context.supplier_rows)

            if context.missing_suppliers:
                supplier_preview = "、".join(context.missing_suppliers[:5])
                if len(context.missing_suppliers) > 5:
                    supplier_preview += " 等"
                flash(
                    f"本次上传涉及 {len(context.missing_suppliers)} 个供应商还没在简称维护表里补齐：{supplier_preview}。系统已把它们加入供应商简称维护表，请先补齐后再重新生成；本次不会导出进仓数据文件。"
                )
                deps.record_tool_run_event(
                    tool_key="purchase_inbound",
                    tool_name="进仓数据生成",
                    source_kind="official_tool",
                    status="failed",
                    duration_ms=int((time.time() - started_at) * 1000),
                    upload_count=2,
                    output_names=[],
                    error_message="存在未维护简称的供应商。",
                )
                return redirect(url_for("tool_page", tool_id="purchase_supplier_map"))

            workbook_bytes = build_purchase_inbound_workbook_bytes(
                context,
                ensure_purchase_inbound_template_path(deps.runtime),
            )
            output_name = default_output_name(context.booking_code)
        except Exception as exc:
            deps.record_tool_run_event(
                tool_key="purchase_inbound",
                tool_name="进仓数据生成",
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=2,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"进仓数据生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id="purchase_inbound"))

    deps.record_tool_run_event(
        tool_key="purchase_inbound",
        tool_name="进仓数据生成",
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=2,
        output_names=[output_name],
    )
    return deps.send_archived_bytes(
        workbook_bytes,
        download_name=output_name,
        mimetype=EXCEL_MIMETYPE,
    )


def run_purchase_dispatch(deps: PurchaseToolRouteDeps):
    from processors import generate_purchase_dispatch_files

    started_at = time.time()
    deps.set_audit_context(tool_key="purchase_inbound_dispatch", tool_name="进仓单和装车明细", source_kind="official_tool")
    inbound_upload = request.files.get("inbound_file")
    if not inbound_upload or not str(getattr(inbound_upload, "filename", "") or "").strip():
        deps.record_tool_run_event(
            tool_key="purchase_inbound_dispatch",
            tool_name="进仓单和装车明细",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="请先上传补好 TLP 的进仓数据表。",
        )
        flash("请先上传补好 TLP 的进仓数据表。")
        return redirect(url_for("tool_page", tool_id="purchase_inbound"))

    detail_template_path = ensure_purchase_detail_template_path(deps.runtime)
    doc_template_path = ensure_purchase_doc_template_path(deps.runtime)
    if detail_template_path is None or doc_template_path is None:
        deps.record_tool_run_event(
            tool_key="purchase_inbound_dispatch",
            tool_name="进仓单和装车明细",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="模板未配置完整。",
        )
        flash("当前没有配置装车明细或进仓单模板，暂时无法执行第二步。")
        return redirect(url_for("tool_page", tool_id="purchase_inbound"))

    with tempfile.TemporaryDirectory(prefix="purchase_dispatch_portal_") as tmpdir:
        workdir = Path(tmpdir)
        output_dir = workdir / "outputs"
        try:
            inbound_path = deps.save_uploaded_workbook(inbound_upload, workdir, "补好 TLP 的进仓数据表")
            supplier_rows = load_purchase_supplier_rows(deps.runtime)
            generated_files, issues, log_path = generate_purchase_dispatch_files(
                inbound_path=inbound_path,
                detail_template_path=detail_template_path,
                doc_template_path=doc_template_path,
                output_dir=output_dir,
                supplier_rows=supplier_rows,
            )
        except Exception as exc:
            deps.record_tool_run_event(
                tool_key="purchase_inbound_dispatch",
                tool_name="进仓单和装车明细",
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=1,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"进仓单和装车明细生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id="purchase_inbound"))

        if not generated_files:
            summary = issues[0] if issues else "没有生成任何文件，请检查上传表格。"
            deps.record_tool_run_event(
                tool_key="purchase_inbound_dispatch",
                tool_name="进仓单和装车明细",
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=1,
                output_names=[],
                error_message=summary,
            )
            flash(summary)
            return redirect(url_for("tool_page", tool_id="purchase_inbound"))

        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file_path in generated_files:
                archive.write(file_path, arcname=file_path.name)
            archive.write(log_path, arcname=log_path.name)
        archive_buffer.seek(0)

        raw_stem = Path(str(getattr(inbound_upload, "filename", "") or "进仓数据")).stem
        download_stem = re.sub(r"[^\w\u4e00-\u9fff\-]+", "", raw_stem, flags=re.UNICODE) or "进仓数据"
        download_name = f"{download_stem}_进仓单和装车明细.zip"

    deps.record_tool_run_event(
        tool_key="purchase_inbound_dispatch",
        tool_name="进仓单和装车明细",
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[download_name],
    )
    return deps.send_archived_bytes(
        archive_buffer.getvalue(),
        download_name=download_name,
        mimetype="application/zip",
    )


def run_purchase_supplier_split(deps: PurchaseToolRouteDeps):
    from processors import split_shipment_workbook_by_supplier

    started_at = time.time()
    tool_key = "purchase_supplier_split"
    tool = deps.tool_map[tool_key]
    tool_name = str(tool["name"])
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    upload = request.files.get("shipment_file")
    upload_count = int(bool(upload and getattr(upload, "filename", "")))

    with tempfile.TemporaryDirectory(prefix="purchase_supplier_split_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            shipment_path = deps.save_uploaded_workbook(upload, workdir, "出货明细 Excel")
            result = split_shipment_workbook_by_supplier(
                shipment_path,
                date_filter=request.form.get("date_filter", "all"),
                filter_date=request.form.get("filter_date", ""),
            )
        except Exception as exc:
            deps.record_tool_run_event(
                tool_key=tool_key,
                tool_name=tool_name,
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=upload_count,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"出货明细按供应商拆分失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=result.output_names,
        metadata={
            "sheet_name": result.sheet_name,
            "supplier_count": result.supplier_count,
            "row_count": result.row_count,
            "skipped_row_count": result.skipped_row_count,
        },
    )
    return deps.send_archived_bytes(
        result.archive_bytes,
        download_name=result.output_name,
        mimetype="application/zip",
        metadata={
            "tool_key": tool_key,
            "sheet_name": result.sheet_name,
            "supplier_count": result.supplier_count,
            "row_count": result.row_count,
            "skipped_row_count": result.skipped_row_count,
        },
    )


def run_purchase_supplier_address_fill(deps: PurchaseToolRouteDeps):
    from processors import (
        fill_production_task_supplier_addresses,
        update_supplier_address_book,
    )

    started_at = time.time()
    tool_key = "purchase_supplier_addresses"
    tool = deps.tool_map[tool_key]
    tool_name = str(tool["name"])
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    task_upload = request.files.get("task_file")
    address_upload = request.files.get("address_file")
    upload_count = int(bool(task_upload and getattr(task_upload, "filename", ""))) + int(
        bool(address_upload and getattr(address_upload, "filename", ""))
    )
    update_result = None

    with tempfile.TemporaryDirectory(prefix="purchase_supplier_addresses_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            task_path = deps.save_uploaded_workbook(task_upload, workdir, "生产任务单 Excel")
            if address_upload and str(getattr(address_upload, "filename", "") or "").strip():
                address_path = deps.save_uploaded_workbook(address_upload, workdir, "供应商列表 Excel")
                update_result = update_supplier_address_book(
                    ensure_purchase_supplier_address_book_path(deps.runtime),
                    address_path,
                )
            address_rows = load_purchase_supplier_address_rows(deps.runtime)
            result = fill_production_task_supplier_addresses(task_path, address_rows)
            if result.matched_supplier_count == 0:
                raise ValueError("生产任务单里的供应商都没有在地址库里匹配到，请先更新供应商列表。")
        except Exception as exc:
            deps.record_tool_run_event(
                tool_key=tool_key,
                tool_name=tool_name,
                source_kind="official_tool",
                status="failed",
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=upload_count,
                output_names=[],
                error_message=str(exc),
            )
            flash(f"生产任务单补供应商地址失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    metadata = {
        "sheet_name": result.sheet_name,
        "header_block_count": result.header_block_count,
        "supplier_row_count": result.supplier_row_count,
        "updated_count": result.updated_count,
        "matched_supplier_count": result.matched_supplier_count,
        "missing_supplier_count": result.missing_supplier_count,
        "missing_suppliers": result.missing_suppliers[:20],
    }
    if update_result is not None:
        metadata.update(
            {
                "address_book_added_count": update_result.added_count,
                "address_book_updated_count": update_result.updated_count,
                "address_book_imported_count": update_result.imported_count,
            }
        )
    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[result.output_name],
        metadata=metadata,
    )
    response = deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
        metadata={"tool_key": tool_key, **metadata},
    )
    missing_message = _missing_supplier_address_message(result.missing_supplier_count, result.missing_suppliers)
    if missing_message and hasattr(response, "headers"):
        response.headers["X-Portal-Result-Severity"] = "warning"
        response.headers["X-Portal-Result-Message"] = quote(missing_message, safe="")
    return response
