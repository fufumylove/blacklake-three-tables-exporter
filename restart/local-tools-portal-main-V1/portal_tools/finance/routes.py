from __future__ import annotations

import tempfile
import time
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Callable

from flask import Flask, flash, redirect, request, url_for

from processors import (
    ExcelHeaderMergeSourceReport,
    build_customs_workbook_bytes,
    build_domestic_invoice_workbook_bytes,
    build_excel_header_merge_workbook_bytes,
    build_pdf_to_excel_output_files,
    customs_output_name,
    domestic_output_name,
    pdf_to_excel_archive_name,
    pdf_to_excel_output_name,
    should_skip_generated_workbook,
)


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ZIP_MIMETYPE = "application/zip"
EXCEL_HEADER_MERGE_ALLOWED_SUFFIXES = {".xlsx", ".xlsm"}


@dataclass(frozen=True)
class FinanceToolRouteDeps:
    set_audit_context: Callable[..., None]
    save_uploaded_pdfs: Callable[..., tuple[int, str]]
    save_uploaded_workbook: Callable[..., Path]
    sanitize_folder_name: Callable[[str], str]
    record_tool_run_event: Callable[..., None]
    send_archived_bytes: Callable[..., object]


def register_finance_tool_routes(app: Flask, deps: FinanceToolRouteDeps) -> None:
    from .bank_project_merge import run_bank_project_merge
    app.add_url_rule(
        "/run/bank-project-merge", endpoint="run_bank_project_merge",
        view_func=lambda: run_bank_project_merge(deps), methods=["POST"],
    )
    from .invoice_name_merge import run_invoice_name_merge
    app.add_url_rule("/run/invoice-name-merge", endpoint="run_invoice_name_merge",
                     view_func=lambda: run_invoice_name_merge(deps), methods=["POST"])
    app.add_url_rule(
        "/run/customs",
        endpoint="run_customs",
        view_func=lambda: run_customs(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/domestic",
        endpoint="run_domestic",
        view_func=lambda: run_domestic(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/pdf-to-excel",
        endpoint="run_pdf_to_excel",
        view_func=lambda: run_pdf_to_excel(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/excel-header-merge",
        endpoint="run_excel_header_merge",
        view_func=lambda: run_excel_header_merge(deps),
        methods=["POST"],
    )


def run_customs(deps: FinanceToolRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key="customs", tool_name="海关单汇总", source_kind="official_tool")
    files = request.files.getlist("files")
    if not files:
        deps.record_tool_run_event(tool_key="customs", tool_name="海关单汇总", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先选择海关单 PDF 文件。")
        flash("请先选择海关单 PDF 文件。")
        return redirect(url_for("tool_page", tool_id="customs"))

    with tempfile.TemporaryDirectory(prefix="customs_portal_") as tmpdir:
        workdir = Path(tmpdir)
        count, folder_hint = deps.save_uploaded_pdfs(files, workdir)
        if count == 0:
            deps.record_tool_run_event(tool_key="customs", tool_name="海关单汇总", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="没有收到可用的 PDF 文件。")
            flash("没有收到可用的 PDF 文件。")
            return redirect(url_for("tool_page", tool_id="customs"))

        selected_name = (request.form.get("folder_name") or "").strip()
        folder_name = deps.sanitize_folder_name(selected_name or folder_hint or "海关单")
        try:
            workbook_bytes = build_customs_workbook_bytes(workdir)
        except Exception as exc:
            deps.record_tool_run_event(tool_key="customs", tool_name="海关单汇总", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=count, output_names=[], error_message=str(exc))
            flash(f"海关单汇总失败：{exc}")
            return redirect(url_for("tool_page", tool_id="customs"))
        output_name = customs_output_name(folder_name)

    deps.record_tool_run_event(tool_key="customs", tool_name="海关单汇总", source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=count, output_names=[output_name])
    return deps.send_archived_bytes(
        workbook_bytes,
        download_name=output_name,
        mimetype=EXCEL_MIMETYPE,
    )


def run_domestic(deps: FinanceToolRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key="domestic", tool_name="国内发票汇总", source_kind="official_tool")
    files = request.files.getlist("files")
    if not files:
        deps.record_tool_run_event(tool_key="domestic", tool_name="国内发票汇总", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先选择国内发票 PDF 文件。")
        flash("请先选择国内发票 PDF 文件。")
        return redirect(url_for("tool_page", tool_id="domestic"))

    with tempfile.TemporaryDirectory(prefix="domestic_invoice_portal_") as tmpdir:
        workdir = Path(tmpdir)
        count, folder_hint = deps.save_uploaded_pdfs(files, workdir)
        if count == 0:
            deps.record_tool_run_event(tool_key="domestic", tool_name="国内发票汇总", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="没有收到可用的 PDF 文件。")
            flash("没有收到可用的 PDF 文件。")
            return redirect(url_for("tool_page", tool_id="domestic"))

        selected_name = (request.form.get("folder_name") or "").strip()
        folder_name = deps.sanitize_folder_name(selected_name or folder_hint or "国内")
        try:
            workbook_bytes = build_domestic_invoice_workbook_bytes(workdir)
        except Exception as exc:
            deps.record_tool_run_event(tool_key="domestic", tool_name="国内发票汇总", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=count, output_names=[], error_message=str(exc))
            flash(f"国内发票汇总失败：{exc}")
            return redirect(url_for("tool_page", tool_id="domestic"))
        output_name = domestic_output_name(folder_name)

    deps.record_tool_run_event(tool_key="domestic", tool_name="国内发票汇总", source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=count, output_names=[output_name])
    return deps.send_archived_bytes(
        workbook_bytes,
        download_name=output_name,
        mimetype=EXCEL_MIMETYPE,
    )


def run_pdf_to_excel(deps: FinanceToolRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key="pdf_to_excel", tool_name="PDF 转 Excel", source_kind="official_tool")
    files = request.files.getlist("files")
    if not files:
        deps.record_tool_run_event(tool_key="pdf_to_excel", tool_name="PDF 转 Excel", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="请先选择 PDF 文件。")
        flash("请先选择 PDF 文件。")
        return redirect(url_for("tool_page", tool_id="pdf_to_excel"))

    with tempfile.TemporaryDirectory(prefix="pdf_to_excel_portal_") as tmpdir:
        workdir = Path(tmpdir)
        count, folder_hint = deps.save_uploaded_pdfs(files, workdir)
        if count == 0:
            deps.record_tool_run_event(tool_key="pdf_to_excel", tool_name="PDF 转 Excel", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=0, output_names=[], error_message="没有收到可用的 PDF 文件。")
            flash("没有收到可用的 PDF 文件。")
            return redirect(url_for("tool_page", tool_id="pdf_to_excel"))

        selected_name = (request.form.get("folder_name") or "").strip()
        folder_name = deps.sanitize_folder_name(selected_name or folder_hint or "PDF")
        try:
            output_files = build_pdf_to_excel_output_files(workdir)
        except Exception as exc:
            deps.record_tool_run_event(tool_key="pdf_to_excel", tool_name="PDF 转 Excel", source_kind="official_tool", status="failed", duration_ms=int((time.time() - started_at) * 1000), upload_count=count, output_names=[], error_message=str(exc))
            flash(f"PDF 转 Excel 失败：{exc}")
            return redirect(url_for("tool_page", tool_id="pdf_to_excel"))
        if len(output_files) == 1:
            output_name = output_files[0].filename or pdf_to_excel_output_name(folder_name)
            response_bytes = output_files[0].content
            mimetype = EXCEL_MIMETYPE
        else:
            output_name = pdf_to_excel_archive_name(folder_name)
            archive = BytesIO()
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
                for output_file in output_files:
                    zip_file.writestr(output_file.filename, output_file.content)
            response_bytes = archive.getvalue()
            mimetype = ZIP_MIMETYPE

    deps.record_tool_run_event(tool_key="pdf_to_excel", tool_name="PDF 转 Excel", source_kind="official_tool", status="success", duration_ms=int((time.time() - started_at) * 1000), upload_count=count, output_names=[output_name])
    return deps.send_archived_bytes(
        response_bytes,
        download_name=output_name,
        mimetype=mimetype,
    )


def run_excel_header_merge(deps: FinanceToolRouteDeps):
    started_at = time.time()
    tool_key = "excel_header_merge"
    tool_name = "合并"
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    uploads = [
        upload
        for upload in request.files.getlist("merge_files")
        if str(getattr(upload, "filename", "") or "").strip()
    ]
    upload_count = len(uploads)
    skipped_reports: list[ExcelHeaderMergeSourceReport] = []
    workbook_uploads: list[tuple[object, str]] = []
    for upload in uploads:
        original_name = str(getattr(upload, "filename", "") or "").replace("\\", "/").strip()
        display_name = original_name.rsplit("/", 1)[-1] or original_name or "未命名文件"
        suffix = Path(display_name).suffix.lower()
        if should_skip_generated_workbook(display_name):
            skipped_reports.append(
                ExcelHeaderMergeSourceReport(display_name, "跳过", 0, "这是已生成的汇总结果或临时文件。")
            )
            continue
        if suffix not in EXCEL_HEADER_MERGE_ALLOWED_SUFFIXES:
            skipped_reports.append(
                ExcelHeaderMergeSourceReport(display_name, "跳过", 0, "只处理 .xlsx 或 .xlsm Excel 文件。")
            )
            continue
        workbook_uploads.append((upload, display_name))

    if not workbook_uploads:
        message = "请先上传 .xlsx 或 .xlsm 格式的 Excel，可以多选文件，也可以选择文件夹。"
        deps.record_tool_run_event(
            tool_key=tool_key,
            tool_name=tool_name,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=upload_count,
            output_names=[],
            error_message=message,
        )
        flash(message)
        return redirect(url_for("tool_page", tool_id=tool_key))

    if len(workbook_uploads) > 300:
        message = "一次最多处理 300 份 Excel，请分批上传。"
        deps.record_tool_run_event(
            tool_key=tool_key,
            tool_name=tool_name,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=upload_count,
            output_names=[],
            error_message=message,
        )
        flash(message)
        return redirect(url_for("tool_page", tool_id=tool_key))

    with tempfile.TemporaryDirectory(prefix="excel_header_merge_") as tmpdir:
        workdir = Path(tmpdir)
        saved_paths: list[Path] = []
        for index, (upload, display_name) in enumerate(workbook_uploads, start=1):
            original_filename = getattr(upload, "filename", "")
            try:
                setattr(upload, "filename", display_name)
                saved_paths.append(deps.save_uploaded_workbook(upload, workdir / f"{index:03d}", "Excel 合并源文件"))
            except Exception as exc:
                skipped_reports.append(
                    ExcelHeaderMergeSourceReport(display_name, "失败", 0, f"上传保存失败：{exc}")
                )
            finally:
                setattr(upload, "filename", original_filename)

        try:
            result = build_excel_header_merge_workbook_bytes(saved_paths)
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
                metadata={"skipped_before_merge": len(skipped_reports)},
            )
            flash(f"Excel 合并失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    skipped_count = result.skipped_count + len(skipped_reports)
    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[result.output_name],
        metadata={
            "source_count": result.source_count,
            "merged_row_count": result.merged_row_count,
            "skipped_count": skipped_count,
        },
    )
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
        metadata={
            "source_count": result.source_count,
            "merged_row_count": result.merged_row_count,
            "skipped_count": skipped_count,
        },
    )
