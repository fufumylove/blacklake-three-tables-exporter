from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Callable, Mapping

from flask import Flask, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for

from processors import (
    compress_excel_workbook,
    InspectionApplicationSourceReport,
    build_inspection_application_merge_workbook_bytes,
    build_inspection_spot_report_workbook_bytes,
)
from .service import (
    InspectionSpotRuntimeDeps,
    ensure_inspection_spot_auditor_registry_path,
    ensure_inspection_spot_template_path,
    load_quality_job_access_status,
    load_inspection_spot_auditor_rows,
    load_inspection_spot_factory_auditor_rows,
    load_inspection_spot_result,
    quality_job_download_lease,
    remember_inspection_spot_factory_auditors,
    save_inspection_spot_auditor_rows as save_inspection_spot_auditor_registry_rows,
    store_inspection_spot_result,
)

EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
INSPECTION_APPLICATION_ALLOWED_SUFFIXES = {".xlsx", ".xlsm"}
EXCEL_COMPRESSOR_ALLOWED_SUFFIXES = {".xlsx", ".xlsm"}
EXCEL_COMPRESSOR_TARGETS_MB = {5, 8}
EXCEL_COMPRESSOR_DEFAULT_TARGET_MB = 8


@dataclass(frozen=True)
class QualityToolRouteDeps:
    runtime: InspectionSpotRuntimeDeps
    tool_map: Mapping[str, dict[str, object]]
    script_directory: Callable[[], dict[str, object]]
    base_template_context: Callable[[dict[str, object]], dict[str, object]]
    catalog_entry_by_key: Callable[[dict[str, object], str], dict[str, object] | None]
    official_catalog_key: Callable[[str], str]
    tool_route: Callable[[dict[str, object]], str]
    tool_usage_guide: Callable[[dict[str, object]], list[str]]
    set_audit_context: Callable[..., None]
    save_uploaded_workbook: Callable[..., Path]
    save_uploaded_pdf: Callable[..., Path]
    record_tool_run_event: Callable[..., None]
    send_archived_bytes: Callable[..., object]
    generated_file_archive_dir: Path
    download_archived_user_file: Callable[..., object | None]
    current_user_id: Callable[[], int | None]


@dataclass(frozen=True)
class QualityAiRouteDeps:
    tool_map: Mapping[str, dict[str, object]]
    set_audit_context: Callable[..., None]
    record_tool_run_event: Callable[..., None]
    current_user_id: Callable[[], int | None]
    assistant_ready_status: Callable[[], tuple[bool, str]]
    assistant_api_key: Callable[[], str]
    assistant_base_url: Callable[[], str]
    assistant_model: Callable[[], str]
    checklist_template_root: Path
    checklist_template_knowledge_path: Path
    checklist_learning_upload_dir: Path
    create_checklist_spec_job: Callable[[], tuple[str, Path]]
    checklist_spec_job_path: Callable[[str], Path | None]
    load_checklist_spec_job_status: Callable[[Path], dict[str, object]]
    save_checklist_spec_reference_upload: Callable[[object, Path, str], Path]
    save_checklist_spec_learning_template: Callable[[object, str], Path]
    save_uploaded_image: Callable[[object, Path, str], Path]
    enqueue_checklist_spec_job: Callable[..., dict[str, object]]
    cancel_checklist_spec_job: Callable[[Path], dict[str, object]]
    build_template_knowledge: Callable[..., dict[str, object]]
    create_translation_job: Callable[[], tuple[str, Path]]
    translation_job_path: Callable[[str], Path | None]
    translation_job_result_path: Callable[[Path], Path]
    load_translation_job_status: Callable[[Path], dict[str, object]]
    enqueue_translation_job: Callable[..., dict[str, object]]
    cancel_translation_job: Callable[[Path], dict[str, object]]
    wake_quality_job_worker: Callable[[], None]
    save_uploaded_pdf: Callable[[object, Path, str], Path]
    sanitize_folder_name: Callable[[str], str]
    translation_output_name: Callable[[str], str]
    build_translation_pdf_bytes: Callable[..., bytes]
    send_archived_file: Callable[..., object]
    send_archived_bytes: Callable[..., object]


def register_quality_tool_routes(app: Flask, deps: QualityToolRouteDeps) -> None:
    app.add_url_rule(
        "/run/excel-compressor",
        endpoint="run_excel_compressor",
        view_func=lambda: run_excel_compressor(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/inspection-application-merge",
        endpoint="run_inspection_application_merge",
        view_func=lambda: run_inspection_application_merge(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/tools/inspection-spot-auditors/download",
        endpoint="download_inspection_spot_auditors",
        view_func=lambda: download_inspection_spot_auditors(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/run/inspection-spot-auditors",
        endpoint="save_inspection_spot_auditors",
        view_func=lambda: save_inspection_spot_auditors(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/tools/inspection-spot-report/template/download",
        endpoint="download_inspection_spot_template",
        view_func=lambda: download_inspection_spot_template(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/tools/inspection-spot-report/results/<token>/download",
        endpoint="download_inspection_spot_result",
        view_func=lambda token: download_inspection_spot_result(deps, token),
        methods=["GET"],
    )
    app.add_url_rule(
        "/run/inspection-spot-report",
        endpoint="run_inspection_spot_report",
        view_func=lambda: run_inspection_spot_report(deps),
        methods=["POST"],
    )


def register_quality_ai_routes(app: Flask, deps: QualityAiRouteDeps) -> None:
    app.add_url_rule(
        "/api/quality-checklist-spec/jobs",
        endpoint="start_quality_checklist_spec_job",
        view_func=lambda: start_quality_checklist_spec_job(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/quality-checklist-spec-agent",
        endpoint="run_quality_checklist_spec_agent",
        view_func=lambda: run_quality_checklist_spec_agent(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/api/quality-checklist-spec/template-learning",
        endpoint="upload_quality_checklist_spec_learning_templates",
        view_func=lambda: upload_quality_checklist_spec_learning_templates(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/api/quality-checklist-spec/jobs/<job_id>",
        endpoint="quality_checklist_spec_job_status",
        view_func=lambda job_id: quality_checklist_spec_job_status(deps, job_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/quality-checklist-spec/jobs/<job_id>/download",
        endpoint="download_quality_checklist_spec_job",
        view_func=lambda job_id: download_quality_checklist_spec_job(deps, job_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/quality-checklist-spec/jobs/<job_id>/cancel",
        endpoint="cancel_quality_checklist_spec_job",
        view_func=lambda job_id: cancel_quality_checklist_spec_job(deps, job_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/api/quality-translation/jobs",
        endpoint="start_quality_translation_job",
        view_func=lambda: start_quality_translation_job(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/api/quality-translation/jobs/<job_id>",
        endpoint="quality_translation_job_status",
        view_func=lambda job_id: quality_translation_job_status(deps, job_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/quality-translation/jobs/<job_id>/download",
        endpoint="download_quality_translation_job",
        view_func=lambda job_id: download_quality_translation_job(deps, job_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/quality-translation/jobs/<job_id>/cancel",
        endpoint="cancel_quality_translation_job",
        view_func=lambda job_id: cancel_quality_translation_job(deps, job_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/quality-translation-agent",
        endpoint="run_quality_translation_agent",
        view_func=lambda: run_quality_translation_agent(deps),
        methods=["POST"],
    )


def _excel_compressor_error(
    deps: QualityToolRouteDeps,
    *,
    started_at: float,
    tool_key: str,
    tool_name: str,
    upload_count: int,
    message: str,
):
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
    if request.headers.get("X-Requested-With") == "excel-compressor":
        return message, 400, {"Content-Type": "text/plain; charset=utf-8"}
    flash(message)
    return redirect(url_for("tool_page", tool_id=tool_key))


def run_excel_compressor(deps: QualityToolRouteDeps):
    started_at = time.time()
    tool_key = "excel_compressor"
    tool = deps.tool_map[tool_key]
    tool_name = str(tool["name"])
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    upload = request.files.get("excel_file")
    original_name = str(getattr(upload, "filename", "") or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not upload or not original_name:
        return _excel_compressor_error(
            deps,
            started_at=started_at,
            tool_key=tool_key,
            tool_name=tool_name,
            upload_count=0,
            message="请先选择需要压缩的 Excel 文件。",
        )
    if original_name.startswith("~$") or Path(original_name).suffix.lower() not in EXCEL_COMPRESSOR_ALLOWED_SUFFIXES:
        return _excel_compressor_error(
            deps,
            started_at=started_at,
            tool_key=tool_key,
            tool_name=tool_name,
            upload_count=1,
            message="只支持 .xlsx 或 .xlsm 文件，请不要上传 Excel 临时文件。",
        )

    try:
        target_mb = int(str(request.form.get("target_mb") or str(EXCEL_COMPRESSOR_DEFAULT_TARGET_MB)).strip())
    except ValueError:
        target_mb = EXCEL_COMPRESSOR_DEFAULT_TARGET_MB
    if target_mb not in EXCEL_COMPRESSOR_TARGETS_MB:
        target_mb = EXCEL_COMPRESSOR_DEFAULT_TARGET_MB

    with tempfile.TemporaryDirectory(prefix="excel_compressor_") as tmpdir:
        try:
            original_filename = getattr(upload, "filename", "")
            setattr(upload, "filename", original_name)
            source_path = deps.save_uploaded_workbook(upload, Path(tmpdir), "待压缩 Excel")
            result = compress_excel_workbook(source_path, target_size_bytes=target_mb * 1024 * 1024)
        except Exception as exc:
            return _excel_compressor_error(
                deps,
                started_at=started_at,
                tool_key=tool_key,
                tool_name=tool_name,
                upload_count=1,
                message=f"Excel 压缩失败：{exc}",
            )
        finally:
            if upload is not None and "original_filename" in locals():
                setattr(upload, "filename", original_filename)

    if not result.target_reached or result.compressed_size > result.target_size:
        compressed_mb = result.compressed_size / (1024 * 1024)
        return _excel_compressor_error(
            deps,
            started_at=started_at,
            tool_key=tool_key,
            tool_name=tool_name,
            upload_count=1,
            message=(
                f"这份 Excel 已尽最大压缩，但仍有 {compressed_mb:.1f} MB，无法达到 {target_mb} MB。"
                "系统没有生成超标下载文件；文件体积可能来自宏、OLE 附件或其它不可安全压缩内容。"
            ),
        )

    suffix = Path(original_name).suffix.lower()
    output_name = f"{Path(original_name).stem}-邮件压缩版{suffix}"
    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[output_name],
        metadata={
            "original_size": result.original_size,
            "compressed_size": result.compressed_size,
            "target_size": result.target_size,
            "target_reached": result.target_reached,
            "saved_percent": round(result.saved_percent, 2),
            "large_image_count": result.large_image_count,
            "large_image_bytes": result.large_image_bytes,
            "compressed_image_count": result.compressed_image_count,
            "strategy": result.strategy,
        },
    )
    mimetype = EXCEL_MIMETYPE if suffix == ".xlsx" else "application/vnd.ms-excel.sheet.macroEnabled.12"
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=output_name,
        mimetype=mimetype,
        metadata={
            "original_size": result.original_size,
            "compressed_size": result.compressed_size,
            "target_size": result.target_size,
            "target_reached": result.target_reached,
            "saved_percent": round(result.saved_percent, 2),
            "large_image_count": result.large_image_count,
            "large_image_bytes": result.large_image_bytes,
            "compressed_image_count": result.compressed_image_count,
        },
        extra_headers={
            "X-Excel-Original-Bytes": str(result.original_size),
            "X-Excel-Compressed-Bytes": str(result.compressed_size),
            "X-Excel-Target-Bytes": str(result.target_size),
            "X-Excel-Target-Reached": "1" if result.target_reached else "0",
            "X-Excel-Saved-Percent": f"{result.saved_percent:.2f}",
            "X-Excel-Large-Image-Count": str(result.large_image_count),
            "X-Excel-Large-Image-Bytes": str(result.large_image_bytes),
            "X-Excel-Compressed-Image-Count": str(result.compressed_image_count),
        },
    )


def download_inspection_spot_auditors(deps: QualityToolRouteDeps):
    map_path = ensure_inspection_spot_auditor_registry_path(deps.runtime)
    return send_file(
        map_path,
        as_attachment=True,
        download_name="验货员编号维护表.xlsx",
        mimetype=EXCEL_MIMETYPE,
    )


def save_inspection_spot_auditors(deps: QualityToolRouteDeps):
    chinese_names = request.form.getlist("auditor_chinese_name")
    report_names = request.form.getlist("auditor_report_names")
    display_names = request.form.getlist("auditor_display_name")
    certificate_numbers = request.form.getlist("auditor_certificate_no")
    enabled_values = request.form.getlist("auditor_enabled")

    row_count = max(
        len(chinese_names),
        len(report_names),
        len(display_names),
        len(certificate_numbers),
        len(enabled_values),
    )
    rows: list[dict[str, str]] = []
    for index in range(row_count):
        rows.append(
            {
                "验货员中文名": (chinese_names[index] if index < len(chinese_names) else "").strip(),
                "报告识别名": (report_names[index] if index < len(report_names) else "").strip(),
                "Excel显示名称": (display_names[index] if index < len(display_names) else "").strip(),
                "证书编号": (certificate_numbers[index] if index < len(certificate_numbers) else "").strip(),
                "启用": (enabled_values[index] if index < len(enabled_values) else "Y").strip() or "Y",
            }
        )

    try:
        save_inspection_spot_auditor_registry_rows(deps.runtime, rows)
    except Exception as exc:
        flash(f"验货员编号维护表保存失败：{exc}")
        return redirect(url_for("tool_page", tool_id="inspection_spot_auditors"))
    flash("验货员编号维护表已保存，抽查报告填表会直接读取这一份。")
    return redirect(url_for("tool_page", tool_id="inspection_spot_auditors"))


def download_inspection_spot_template(deps: QualityToolRouteDeps):
    template_path = ensure_inspection_spot_template_path(deps.runtime)
    if template_path is None:
        flash("当前网站还没有配置抽查报告模板。")
        return redirect(url_for("tool_page", tool_id="inspection_spot_report"))
    return send_file(
        template_path,
        as_attachment=True,
        download_name="抽查报告模板.xlsx",
        mimetype=EXCEL_MIMETYPE,
    )


def download_inspection_spot_result(deps: QualityToolRouteDeps, token: str):
    payload = load_inspection_spot_result(deps.runtime, token)
    if payload is None:
        flash("结果文件已经过期，请重新生成。")
        return redirect(url_for("tool_page", tool_id="inspection_spot_report"))

    owner_id = payload.get("user_id")
    current_user_id = deps.current_user_id()
    if owner_id and current_user_id and int(owner_id) != int(current_user_id):
        flash("你暂时不能下载这份结果文件。")
        return redirect(url_for("tool_page", tool_id="inspection_spot_report"))

    response = deps.download_archived_user_file(
        deps.generated_file_archive_dir,
        str(payload.get("archive_relpath") or ""),
        download_name=str(payload.get("output_name") or "抽查报告.xlsx"),
    )
    if response is None:
        return redirect(url_for("tool_page", tool_id="inspection_spot_report"))
    return response


def run_inspection_application_merge(deps: QualityToolRouteDeps):
    started_at = time.time()
    tool_key = "inspection_application_merge"
    tool = deps.tool_map[tool_key]
    tool_name = str(tool["name"])
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    uploads = [
        upload
        for upload in request.files.getlist("application_files")
        if str(getattr(upload, "filename", "") or "").strip()
    ]
    skipped_reports: list[InspectionApplicationSourceReport] = []
    workbook_uploads: list[tuple[object, str]] = []
    for upload in uploads:
        original_name = str(getattr(upload, "filename", "") or "").replace("\\", "/").strip()
        display_name = original_name.rsplit("/", 1)[-1] or original_name or "未命名文件"
        suffix = Path(display_name).suffix.lower()
        if display_name.startswith("~$"):
            skipped_reports.append(
                InspectionApplicationSourceReport(display_name, "跳过", 0, "这是 Excel 打开的临时文件。")
            )
            continue
        if suffix not in INSPECTION_APPLICATION_ALLOWED_SUFFIXES:
            skipped_reports.append(
                InspectionApplicationSourceReport(display_name, "跳过", 0, "只处理 .xlsx 或 .xlsm 验货申请。")
            )
            continue
        workbook_uploads.append((upload, display_name))

    upload_count = len(uploads)
    if not workbook_uploads:
        message = "请先上传 .xlsx 或 .xlsm 格式的验货申请，可以多选文件，也可以选择文件夹。"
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
        message = "一次最多处理 300 份验货申请，请分批上传。"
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

    with tempfile.TemporaryDirectory(prefix="inspection_application_merge_") as tmpdir:
        workdir = Path(tmpdir)
        saved_paths: list[Path] = []
        for index, (upload, display_name) in enumerate(workbook_uploads, start=1):
            original_filename = getattr(upload, "filename", "")
            try:
                setattr(upload, "filename", display_name)
                saved_paths.append(deps.save_uploaded_workbook(upload, workdir / f"{index:03d}", "验货申请 Excel"))
            except Exception as exc:
                skipped_reports.append(
                    InspectionApplicationSourceReport(display_name, "失败", 0, f"上传保存失败：{exc}")
                )
            finally:
                setattr(upload, "filename", original_filename)

        try:
            result = build_inspection_application_merge_workbook_bytes(
                saved_paths,
                skipped_reports=skipped_reports,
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
            flash(f"验货申请合并失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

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
            "skipped_count": result.skipped_count,
        },
    )
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
        metadata={
            "source_count": result.source_count,
            "merged_row_count": result.merged_row_count,
            "skipped_count": result.skipped_count,
        },
    )


def run_inspection_spot_report(deps: QualityToolRouteDeps):
    started_at = time.time()
    tool_key = "inspection_spot_report"
    tool = deps.tool_map[tool_key]
    tool_name = str(tool["name"])
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    template_upload = request.files.get("template_file")
    pdf_uploads = [
        upload
        for upload in request.files.getlist("pdf_files")
        if str(getattr(upload, "filename", "") or "").strip()
    ]
    upload_count = int(bool(template_upload and getattr(template_upload, "filename", ""))) + len(pdf_uploads)
    if not pdf_uploads:
        deps.record_tool_run_event(
            tool_key=tool_key,
            tool_name=tool_name,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=upload_count,
            output_names=[],
            error_message="请先上传 QCR PDF。",
        )
        flash("请先上传 QCR PDF。")
        return redirect(url_for("tool_page", tool_id=tool_key))
    if len(pdf_uploads) > 150:
        flash("一次最多上传 150 份 QCR PDF。")
        return redirect(url_for("tool_page", tool_id=tool_key))

    fyq = (request.form.get("fyq") or "").strip()
    period = (request.form.get("period") or "").strip()
    qc_auditor_office = (request.form.get("qc_auditor_office") or "").strip()
    qc_auditor = (request.form.get("qc_auditor") or "").strip()

    with tempfile.TemporaryDirectory(prefix="inspection_spot_report_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            if template_upload and str(getattr(template_upload, "filename", "") or "").strip():
                template_path = deps.save_uploaded_workbook(template_upload, workdir, "抽查报告 Excel 模板")
            else:
                template_path = ensure_inspection_spot_template_path(deps.runtime)
                if template_path is None:
                    raise ValueError("当前网站还没有配置抽查报告模板，请先上传一份模板。")
            pdf_paths = [
                deps.save_uploaded_pdf(upload, workdir / "pdfs", "QCR PDF")
                for upload in pdf_uploads
            ]
            result = build_inspection_spot_report_workbook_bytes(
                template_path,
                pdf_paths,
                load_inspection_spot_auditor_rows(deps.runtime),
                load_inspection_spot_factory_auditor_rows(deps.runtime),
                fyq=fyq,
                period=period,
                qc_auditor_office=qc_auditor_office,
                qc_auditor=qc_auditor,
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
            flash(f"抽查报告生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id=tool_key))

    try:
        remember_inspection_spot_factory_auditors(deps.runtime, result.records)
    except Exception as exc:
        current_app.logger.warning("Failed to save inspection spot factory auditor history: %s", exc)

    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[result.output_name],
        metadata={
            "report_count": result.report_count,
            "unresolved_auditor_count": len(result.unresolved_auditors),
        },
    )
    if result.unresolved_auditors:
        preview = "、".join(
            item.get("report_no") or item.get("source_file") or "未知报告"
            for item in result.unresolved_auditors[:5]
        )
        if len(result.unresolved_auditors) > 5:
            preview += " 等"
        try:
            stored_result = store_inspection_spot_result(deps.runtime, result)
        except Exception:
            current_app.logger.exception(
                "Failed to store inspection spot result page; returning maximum-completion workbook directly."
            )
            return deps.send_archived_bytes(
                result.workbook_bytes,
                download_name=result.output_name,
                mimetype=EXCEL_MIMETYPE,
                metadata={
                    "report_count": result.report_count,
                    "unresolved_auditor_count": len(result.unresolved_auditors),
                    "result_page_failed": True,
                },
            )
        script_directory = deps.script_directory()
        context = deps.base_template_context(script_directory)
        catalog_tool = deps.catalog_entry_by_key(script_directory, deps.official_catalog_key(tool_key)) or {}
        context["tool"] = {
            **tool,
            **catalog_tool,
            "route": deps.tool_route(tool),
            "run_route": url_for(str(tool["run_endpoint"])),
            "source_kind": "official",
        }
        context["tool_usage"] = deps.tool_usage_guide(tool)
        context["inspection_spot_result"] = {
            **stored_result,
            "preview": preview,
        }
        return render_template("inspection_spot_report_result.html", **context)

    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
    )


def _quality_route_user_id(deps: object) -> int:
    callback = getattr(deps, "current_user_id", None)
    if callback is None:
        # Lightweight route unit-test dependencies predate the authenticated
        # production dependency. System-owned jobs remain non-downloadable to
        # authenticated users because owner 0 never equals a real user id.
        return 0
    value = callback()
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("当前登录用户无效，请重新登录后再提交任务。")
    return value


def start_quality_checklist_spec_job(deps: QualityAiRouteDeps):
    started_at = time.time()
    tool = deps.tool_map["quality_checklist_spec_agent"]
    deps.set_audit_context(tool_key=str(tool["id"]), tool_name=str(tool["name"]), source_kind="official_tool")

    product_info = (request.form.get("product_info") or "").strip()
    output_mode = (request.form.get("output_mode") or "both").strip().lower()
    product_category = (request.form.get("product_category") or "other").strip().lower()
    extra_requirements = (request.form.get("extra_requirements") or "").strip()
    source_uploads = [
        upload
        for upload in request.files.getlist("source_files")
        if str(getattr(upload, "filename", "") or "").strip()
    ]
    image_uploads = [
        upload
        for upload in request.files.getlist("product_images")
        if str(getattr(upload, "filename", "") or "").strip()
    ]

    if output_mode not in {"both", "checklist", "specification"}:
        output_mode = "both"
    if product_category not in {"bottle", "lunch_bag", "bento_box", "tableware", "other"}:
        product_category = "other"

    if not product_info and not source_uploads:
        deps.record_tool_run_event(
            tool_key=str(tool["id"]),
            tool_name=str(tool["name"]),
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="请先填写产品资料，或上传可读取的参考文件。",
        )
        return jsonify({"ok": False, "error": "请先填写产品资料，或上传可读取的参考文件。"}), 400

    if len(source_uploads) > 20:
        return jsonify({"ok": False, "error": "一次最多上传 20 个参考资料文件。"}), 400
    if len(image_uploads) > 12:
        return jsonify({"ok": False, "error": "一次最多上传 12 张产品或包装图片。"}), 400

    ready, reason = deps.assistant_ready_status()
    if not ready:
        deps.record_tool_run_event(
            tool_key=str(tool["id"]),
            tool_name=str(tool["name"]),
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=len(source_uploads) + len(image_uploads),
            output_names=[],
            error_message=f"当前 AI 生成模型还不能使用：{reason}",
        )
        return jsonify({"ok": False, "error": f"当前 AI 生成模型还不能使用：{reason}"}), 400

    if not (deps.checklist_template_root / "MiniMax_Checklist_Specification_写作指南.md").exists():
        return jsonify({"ok": False, "error": "服务器上还没有 Checklist / Specification 写作指南。"}), 500

    try:
        created_by_user_id = _quality_route_user_id(deps)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403

    job_id, job_dir = deps.create_checklist_spec_job()
    upload_dir = job_dir / "uploads"
    image_dir = job_dir / "images"
    try:
        source_paths = [
            deps.save_checklist_spec_reference_upload(upload, upload_dir, "Checklist/规格书参考资料")
            for upload in source_uploads
        ]
        image_paths = [
            deps.save_uploaded_image(upload, image_dir, "Checklist/规格书产品图片")
            for upload in image_uploads
        ]
        deps.enqueue_checklist_spec_job(
            job_dir,
            job_id=job_id,
            source_paths=source_paths,
            image_paths=image_paths,
            product_info=product_info,
            output_mode=output_mode,
            product_category=product_category,
            extra_requirements=extra_requirements,
            created_by_user_id=created_by_user_id,
        )
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        deps.record_tool_run_event(
            tool_key=str(tool["id"]),
            tool_name=str(tool["name"]),
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=len(source_uploads) + len(image_uploads),
            output_names=[],
            error_message=str(exc),
        )
        return jsonify({"ok": False, "error": f"任务创建失败：{exc}"}), 400

    deps.record_tool_run_event(
        tool_key=str(tool["id"]),
        tool_name=str(tool["name"]),
        source_kind="official_tool",
        status="queued",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=len(source_paths) + len(image_paths),
        output_names=[],
        metadata={
            "mode": output_mode,
            "product_category": product_category,
            "model": deps.assistant_model(),
        },
    )
    deps.wake_quality_job_worker()

    return jsonify(
        {
            "ok": True,
            "job_id": job_id,
            "status_url": url_for("quality_checklist_spec_job_status", job_id=job_id),
            "download_url": url_for("download_quality_checklist_spec_job", job_id=job_id),
            "cancel_url": url_for("cancel_quality_checklist_spec_job", job_id=job_id),
        }
    )


def run_quality_checklist_spec_agent(deps: QualityAiRouteDeps):
    return start_quality_checklist_spec_job(deps)


def upload_quality_checklist_spec_learning_templates(deps: QualityAiRouteDeps):
    started_at = time.time()
    tool = deps.tool_map["quality_checklist_spec_agent"]
    deps.set_audit_context(tool_key=str(tool["id"]), tool_name=str(tool["name"]), source_kind="official_tool")

    category = (request.form.get("learning_category") or "other").strip().lower()
    if category not in {"bottle", "lunch_bag", "bento_box", "tableware", "other"}:
        category = "other"
    uploads = [
        upload
        for upload in request.files.getlist("learning_templates")
        if str(getattr(upload, "filename", "") or "").strip()
    ]
    if not uploads:
        flash("请先选择要加入学习库的 Checklist / Specification Excel 模板。")
        return redirect(url_for("tool_page", tool_id="quality_checklist_spec_agent"))
    if len(uploads) > 50:
        flash("一次最多上传 50 个模板文件。")
        return redirect(url_for("tool_page", tool_id="quality_checklist_spec_agent"))

    saved_paths: list[Path] = []
    try:
        for upload in uploads:
            saved_paths.append(deps.save_checklist_spec_learning_template(upload, category))
        knowledge = deps.build_template_knowledge(
            deps.checklist_template_root,
            deps.checklist_template_knowledge_path,
            extra_template_roots=[deps.checklist_learning_upload_dir],
        )
        template_count = int(knowledge.get("template_count") or 0)
    except Exception as exc:
        deps.record_tool_run_event(
            tool_key=str(tool["id"]),
            tool_name=str(tool["name"]),
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=len(uploads),
            output_names=[],
            error_message=str(exc),
            metadata={"mode": "template_learning", "product_category": category},
        )
        flash(f"模板学习失败：{exc}")
        return redirect(url_for("tool_page", tool_id="quality_checklist_spec_agent"))

    deps.record_tool_run_event(
        tool_key=str(tool["id"]),
        tool_name=str(tool["name"]),
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=len(saved_paths),
        output_names=[path.name for path in saved_paths],
        metadata={
            "mode": "template_learning",
            "product_category": category,
            "template_count": template_count,
        },
    )
    flash(f"已学习 {len(saved_paths)} 个新模板；当前模板学习库共 {template_count} 个模板。")
    return redirect(url_for("tool_page", tool_id="quality_checklist_spec_agent"))


def quality_checklist_spec_job_status(deps: QualityAiRouteDeps, job_id: str):
    job_dir = deps.checklist_spec_job_path(job_id)
    if job_dir is None:
        return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404

    try:
        payload = deps.load_checklist_spec_job_status(job_dir)
    except Exception as exc:
        if not job_dir.is_dir():
            return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
        return jsonify({"ok": False, "error": str(exc)}), 500

    if not _quality_job_owner_matches_request(deps, payload):
        return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
    return jsonify({"ok": True, **payload})


def cancel_quality_checklist_spec_job(deps: QualityAiRouteDeps, job_id: str):
    job_dir = deps.checklist_spec_job_path(job_id)
    if job_dir is None:
        return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
    try:
        payload = _quality_job_access_payload(
            deps,
            job_dir,
            loader_name="load_checklist_spec_job_status",
        )
        if not _quality_job_owner_matches_request(deps, payload):
            return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
        payload = deps.cancel_checklist_spec_job(job_dir)
    except (OSError, ValueError) as exc:
        if not job_dir.is_dir():
            return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
        return jsonify({"ok": False, "error": str(exc)}), 409
    deps.wake_quality_job_worker()
    return jsonify({"ok": True, **payload}), 202


def download_quality_checklist_spec_job(deps: QualityAiRouteDeps, job_id: str):
    tool = deps.tool_map["quality_checklist_spec_agent"]
    deps.set_audit_context(tool_key=str(tool["id"]), tool_name=str(tool["name"]), source_kind="official_tool")
    job_dir = deps.checklist_spec_job_path(job_id)
    if job_dir is None:
        flash("当前 Checklist / 规格书任务不存在或已过期，请重新提交。")
        return redirect(url_for("tool_page", tool_id="quality_checklist_spec_agent"))

    with quality_job_download_lease(job_dir) as acquired:
        if not acquired:
            flash("当前 Checklist / 规格书任务不存在或已过期，请重新提交。")
            return redirect(url_for("tool_page", tool_id="quality_checklist_spec_agent"))
        try:
            payload = deps.load_checklist_spec_job_status(job_dir)
        except Exception:
            payload = {}

        result_path = _completed_quality_job_result(
            job_dir,
            payload,
            **_quality_result_owner_kwargs(deps),
        )
        if result_path is None:
            flash("当前任务还没有生成文件，请稍后再试。")
            return redirect(url_for("tool_page", tool_id="quality_checklist_spec_agent"))

        return deps.send_archived_file(
            result_path,
            download_name=str(payload.get("download_name") or result_path.name),
            mimetype=str(payload.get("mimetype") or "application/octet-stream"),
            metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else None,
        )


def start_quality_translation_job(deps: QualityAiRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key="quality_translation_agent", tool_name="英文文件翻译", source_kind="official_tool")
    source_upload = request.files.get("source_file")
    target_language = (request.form.get("target_language") or "").strip() or "中文（简体）"
    translation_purpose = (request.form.get("translation_purpose") or "").strip()
    tone = (request.form.get("tone") or "").strip() or "专业、准确、术语统一、便于内部直接使用"
    glossary_text = (request.form.get("glossary_text") or "").strip()
    extra_requirements = (request.form.get("extra_requirements") or "").strip()

    if not source_upload or not str(getattr(source_upload, "filename", "") or "").strip():
        deps.record_tool_run_event(
            tool_key="quality_translation_agent",
            tool_name="英文文件翻译",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="请先选择要翻译的英文 PDF 文件。",
        )
        return jsonify({"ok": False, "error": "请先选择要翻译的英文 PDF 文件。"}), 400

    ready, reason = deps.assistant_ready_status()
    if not ready:
        deps.record_tool_run_event(
            tool_key="quality_translation_agent",
            tool_name="英文文件翻译",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message=f"当前翻译模型还不能使用：{reason}",
        )
        return jsonify({"ok": False, "error": f"当前翻译模型还不能使用：{reason}"}), 400

    try:
        created_by_user_id = _quality_route_user_id(deps)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403

    job_id, job_dir = deps.create_translation_job()
    try:
        source_path = deps.save_uploaded_pdf(source_upload, job_dir, "英文 PDF")
        output_name = deps.translation_output_name(deps.sanitize_folder_name(source_path.stem))
        deps.enqueue_translation_job(
            job_dir,
            job_id=job_id,
            source_path=source_path,
            target_language=target_language,
            translation_purpose=translation_purpose,
            tone=tone,
            glossary_text=glossary_text,
            extra_requirements=extra_requirements,
            output_name=output_name,
            created_by_user_id=created_by_user_id,
        )
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        deps.record_tool_run_event(
            tool_key="quality_translation_agent",
            tool_name="英文文件翻译",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=1,
            output_names=[],
            error_message=str(exc),
        )
        return jsonify({"ok": False, "error": f"任务创建失败：{exc}"}), 400

    deps.record_tool_run_event(
        tool_key="quality_translation_agent",
        tool_name="英文文件翻译",
        source_kind="official_tool",
        status="queued",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[output_name],
    )
    deps.wake_quality_job_worker()

    return jsonify(
        {
            "ok": True,
            "job_id": job_id,
            "status_url": url_for("quality_translation_job_status", job_id=job_id),
            "download_url": url_for("download_quality_translation_job", job_id=job_id),
            "cancel_url": url_for("cancel_quality_translation_job", job_id=job_id),
        }
    )


def quality_translation_job_status(deps: QualityAiRouteDeps, job_id: str):
    job_dir = deps.translation_job_path(job_id)
    if job_dir is None:
        return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404

    try:
        payload = deps.load_translation_job_status(job_dir)
    except Exception as exc:
        if not job_dir.is_dir():
            return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
        return jsonify({"ok": False, "error": str(exc)}), 500

    if not _quality_job_owner_matches_request(deps, payload):
        return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
    return jsonify({"ok": True, **payload})


def cancel_quality_translation_job(deps: QualityAiRouteDeps, job_id: str):
    job_dir = deps.translation_job_path(job_id)
    if job_dir is None:
        return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
    try:
        payload = _quality_job_access_payload(
            deps,
            job_dir,
            loader_name="load_translation_job_status",
        )
        if not _quality_job_owner_matches_request(deps, payload):
            return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
        payload = deps.cancel_translation_job(job_dir)
    except (OSError, ValueError) as exc:
        if not job_dir.is_dir():
            return jsonify({"ok": False, "error": "当前任务不存在或已过期。"}), 404
        return jsonify({"ok": False, "error": str(exc)}), 409
    deps.wake_quality_job_worker()
    return jsonify({"ok": True, **payload}), 202


def download_quality_translation_job(deps: QualityAiRouteDeps, job_id: str):
    deps.set_audit_context(tool_key="quality_translation_agent", tool_name="英文文件翻译", source_kind="official_tool")
    job_dir = deps.translation_job_path(job_id)
    if job_dir is None:
        flash("当前翻译任务不存在或已过期，请重新提交。")
        return redirect(url_for("tool_page", tool_id="quality_translation_agent"))

    with quality_job_download_lease(job_dir) as acquired:
        if not acquired:
            flash("当前翻译任务不存在或已过期，请重新提交。")
            return redirect(url_for("tool_page", tool_id="quality_translation_agent"))
        try:
            payload = deps.load_translation_job_status(job_dir)
        except Exception:
            payload = {}

        result_path = _completed_quality_job_result(
            job_dir,
            payload,
            **_quality_result_owner_kwargs(deps),
        )
        if result_path is None:
            flash("当前翻译任务还没有完成，请稍后再试。")
            return redirect(url_for("tool_page", tool_id="quality_translation_agent"))

        return deps.send_archived_file(
            result_path,
            download_name=str(payload.get("output_name") or "中文译文.pdf"),
            mimetype="application/pdf",
        )


def run_quality_translation_agent(deps: QualityAiRouteDeps):
    # The legacy form action is intentionally kept as a compatibility URL, but
    # it must use the same durable enqueue path rather than bypassing the queue
    # with a hidden synchronous model call.
    return start_quality_translation_job(deps)


_QUALITY_RESULT_OWNER_UNSET = object()


def _quality_result_owner_kwargs(deps: object) -> dict[str, object]:
    callback = getattr(deps, "current_user_id", None)
    if callable(callback):
        return {"created_by_user_id": callback()}
    return {}


def _quality_job_access_payload(
    deps: object,
    job_dir: Path,
    *,
    loader_name: str,
) -> dict[str, object]:
    loader = getattr(deps, loader_name, None)
    if callable(loader):
        return loader(job_dir)
    return load_quality_job_access_status(job_dir)


def _quality_job_owner_matches_request(deps: object, payload: Mapping[str, object]) -> bool:
    try:
        owner_kwargs = _quality_result_owner_kwargs(deps)
    except Exception:
        return False
    if not owner_kwargs:
        return True
    current_user_id = owner_kwargs.get("created_by_user_id")
    owner_id = payload.get("created_by_user_id")
    return (
        not isinstance(current_user_id, bool)
        and isinstance(current_user_id, int)
        and current_user_id > 0
        and not isinstance(owner_id, bool)
        and isinstance(owner_id, int)
        and owner_id > 0
        and current_user_id == owner_id
    )


def _completed_quality_job_result(
    job_dir: Path,
    payload: Mapping[str, object],
    *,
    created_by_user_id: object = _QUALITY_RESULT_OWNER_UNSET,
) -> Path | None:
    if str(payload.get("status") or "").strip().lower() != "completed":
        return None
    attempt = payload.get("attempt")
    result_attempt = payload.get("result_attempt")
    if (
        isinstance(attempt, bool)
        or not isinstance(attempt, int)
        or attempt <= 0
        or result_attempt != attempt
    ):
        return None

    owner_id = payload.get("created_by_user_id")
    if isinstance(owner_id, bool) or not isinstance(owner_id, int) or not 0 <= owner_id <= 2**63 - 1:
        return None
    if created_by_user_id is not _QUALITY_RESULT_OWNER_UNSET:
        if (
            isinstance(created_by_user_id, bool)
            or not isinstance(created_by_user_id, int)
            or created_by_user_id <= 0
            or created_by_user_id != owner_id
        ):
            return None

    relpath = payload.get("result_relpath")
    if not isinstance(relpath, str) or not relpath.strip() or Path(relpath).is_absolute():
        return None

    job_type = payload.get("job_type")
    if job_type == "translation":
        expected_pattern = rf"outputs/translation-a{attempt}-[0-9a-f]{{24}}\.pdf"
    elif job_type == "checklist_spec":
        expected_pattern = rf"outputs/checklist-a{attempt}-[0-9a-f]{{24}}\.[a-z0-9]{{1,10}}"
    else:
        return None
    if re.fullmatch(expected_pattern, relpath) is None:
        return None

    result_path = job_dir / relpath
    try:
        outputs_stat = (job_dir / "outputs").lstat()
        result_stat = result_path.lstat()
        resolved_result = result_path.resolve(strict=True)
        resolved_result.relative_to(job_dir.resolve())
    except (OSError, ValueError):
        return None
    if (
        not stat.S_ISDIR(outputs_stat.st_mode)
        or stat.S_ISLNK(outputs_stat.st_mode)
        or not stat.S_ISREG(result_stat.st_mode)
        or stat.S_ISLNK(result_stat.st_mode)
        or result_stat.st_nlink != 1
    ):
        return None
    return resolved_result
