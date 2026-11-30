from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tempfile
import time
from typing import Callable

from flask import Flask, flash, redirect, request, url_for

from processors.formula_simplifier import simplify_formula_workbook
from processors.paper_grid_transfer import transfer_paper_grid_workbook
from processors.process_performance_merge import merge_process_performance_workbooks


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_UPLOAD_BYTES = 80 * 1024 * 1024


@dataclass(frozen=True)
class MiscellaneousRouteDeps:
    set_audit_context: Callable[..., None]
    save_uploaded_workbook: Callable[..., Path]
    record_tool_run_event: Callable[..., None]
    send_archived_bytes: Callable[..., object]


def register_miscellaneous_routes(app: Flask, deps: MiscellaneousRouteDeps) -> None:
    app.add_url_rule(
        "/run/paper-grid-transfer",
        endpoint="run_paper_grid_transfer",
        view_func=lambda: run_paper_grid_transfer(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/formula-simplifier",
        endpoint="run_formula_simplifier",
        view_func=lambda: run_formula_simplifier(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/process-performance-merge",
        endpoint="run_process_performance_merge",
        view_func=lambda: run_process_performance_merge(deps),
        methods=["POST"],
    )


def run_paper_grid_transfer(deps: MiscellaneousRouteDeps):
    started_at = time.time()
    tool_key = "paper_grid_transfer"
    tool_name = "转纸格"
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    upload = request.files.get("paper_grid_file")
    upload_name = str(getattr(upload, "filename", "") or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not upload or not upload_name:
        return _fail(
            deps,
            started_at=started_at,
            message="请先选择需要转换的 .xlsx Excel 文件。",
            upload_count=0,
        )
    if Path(upload_name).suffix.lower() != ".xlsx":
        return _fail(
            deps,
            started_at=started_at,
            message="只支持 .xlsx 格式的 Excel 文件。",
            upload_count=1,
        )

    with tempfile.TemporaryDirectory(prefix="paper_grid_transfer_portal_") as tmpdir:
        try:
            saved_path = deps.save_uploaded_workbook(upload, Path(tmpdir), "纸格 Excel")
            if saved_path.stat().st_size > MAX_UPLOAD_BYTES:
                return _fail(
                    deps,
                    started_at=started_at,
                    message="上传文件超过 80 MB，请拆分后再处理。",
                    upload_count=1,
                )
            result = transfer_paper_grid_workbook(saved_path, source_name=upload_name)
        except Exception as exc:
            return _fail(
                deps,
                started_at=started_at,
                message=f"转纸格失败：{exc}",
                upload_count=1,
            )

    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[result.output_name],
        metadata={
            "removed_rows": result.removed_rows,
            "main_material_rows": result.main_material_rows,
            "packaging_rows": result.packaging_rows,
        },
    )
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
    )


def run_formula_simplifier(deps: MiscellaneousRouteDeps):
    started_at = time.time()
    tool_key = "formula_simplifier"
    tool_name = "公式简略版"
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    upload = request.files.get("formula_template_file")
    upload_name = str(getattr(upload, "filename", "") or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not upload or not upload_name:
        return _fail(
            deps,
            started_at=started_at,
            message="请先选择已完成的 .xlsx 或 .xltx 公式模板。",
            upload_count=0,
            tool_key=tool_key,
            tool_name=tool_name,
            tool_id=tool_key,
        )
    if Path(upload_name).suffix.lower() not in {".xlsx", ".xltx"}:
        return _fail(
            deps,
            started_at=started_at,
            message="只支持 .xlsx 或 .xltx 格式的 Excel 文件。",
            upload_count=1,
            tool_key=tool_key,
            tool_name=tool_name,
            tool_id=tool_key,
        )

    with tempfile.TemporaryDirectory(prefix="formula_simplifier_portal_") as tmpdir:
        try:
            saved_path = deps.save_uploaded_workbook(upload, Path(tmpdir), "已完成的公式模板")
            if saved_path.stat().st_size > MAX_UPLOAD_BYTES:
                return _fail(
                    deps,
                    started_at=started_at,
                    message="上传文件超过 80 MB，请拆分后再处理。",
                    upload_count=1,
                    tool_key=tool_key,
                    tool_name=tool_name,
                    tool_id=tool_key,
                )
            result = simplify_formula_workbook(saved_path, source_name=upload_name)
        except Exception as exc:
            return _fail(
                deps,
                started_at=started_at,
                message=f"公式简化失败：{exc}",
                upload_count=1,
                tool_key=tool_key,
                tool_name=tool_name,
                tool_id=tool_key,
            )

    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[result.output_name],
        metadata={
            "main_material_rows": result.main_material_rows,
            "removed_main_rows": result.removed_main_rows,
        },
    )
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
    )


def run_process_performance_merge(deps: MiscellaneousRouteDeps):
    started_at = time.time()
    tool_key = "process_performance_merge"
    tool_name = "工序绩效合并"
    deps.set_audit_context(tool_key=tool_key, tool_name=tool_name, source_kind="official_tool")

    process_upload = request.files.get("process_file")
    performance_upload = request.files.get("performance_file")
    process_name = str(getattr(process_upload, "filename", "") or "").replace("\\", "/").rsplit("/", 1)[-1]
    performance_name = str(getattr(performance_upload, "filename", "") or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not process_upload or not process_name:
        return _fail(
            deps,
            started_at=started_at,
            message="请先选择工序文件。",
            upload_count=0,
            tool_key=tool_key,
            tool_name=tool_name,
            tool_id=tool_key,
        )
    if not performance_upload or not performance_name:
        return _fail(
            deps,
            started_at=started_at,
            message="请先选择绩效工资配置文件。",
            upload_count=1,
            tool_key=tool_key,
            tool_name=tool_name,
            tool_id=tool_key,
        )
    if Path(process_name).suffix.lower() != ".xlsx" or Path(performance_name).suffix.lower() != ".xlsx":
        return _fail(
            deps,
            started_at=started_at,
            message="工序文件和绩效工资配置文件都需要是 .xlsx 格式。",
            upload_count=2,
            tool_key=tool_key,
            tool_name=tool_name,
            tool_id=tool_key,
        )

    with tempfile.TemporaryDirectory(prefix="process_performance_merge_portal_") as tmpdir:
        try:
            target_dir = Path(tmpdir)
            process_path = deps.save_uploaded_workbook(process_upload, target_dir / "process", "工序文件")
            performance_path = deps.save_uploaded_workbook(
                performance_upload,
                target_dir / "performance",
                "绩效工资配置文件",
            )
            if process_path.stat().st_size > MAX_UPLOAD_BYTES or performance_path.stat().st_size > MAX_UPLOAD_BYTES:
                return _fail(
                    deps,
                    started_at=started_at,
                    message="单个上传文件不能超过 80 MB，请拆分后再处理。",
                    upload_count=2,
                    tool_key=tool_key,
                    tool_name=tool_name,
                    tool_id=tool_key,
                )
            result = merge_process_performance_workbooks(process_path, performance_path)
        except Exception as exc:
            return _fail(
                deps,
                started_at=started_at,
                message=f"工序绩效合并失败：{exc}",
                upload_count=2,
                tool_key=tool_key,
                tool_name=tool_name,
                tool_id=tool_key,
            )

    deps.record_tool_run_event(
        tool_key=tool_key,
        tool_name=tool_name,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=2,
        output_names=[result.output_name],
        metadata={
            "process_rows": result.process_rows,
            "matched_rows": result.matched_rows,
            "unmatched_rows": result.unmatched_rows,
            "duplicate_keys": result.duplicate_keys,
        },
    )
    return deps.send_archived_bytes(
        result.workbook_bytes,
        download_name=result.output_name,
        mimetype=EXCEL_MIMETYPE,
    )


def _fail(
    deps: MiscellaneousRouteDeps,
    *,
    started_at: float,
    message: str,
    upload_count: int,
    tool_key: str = "paper_grid_transfer",
    tool_name: str = "转纸格",
    tool_id: str = "paper_grid_transfer",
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
    flash(message)
    return redirect(url_for("tool_page", tool_id=tool_id))
