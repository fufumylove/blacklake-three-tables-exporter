from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tempfile
import time
from typing import Callable

from flask import Flask, flash, redirect, request, url_for

from processors.bts_mark import bts_templates_ready, generate_bts_mark_files


@dataclass(frozen=True)
class BtsMarkRouteDeps:
    set_audit_context: Callable
    record_tool_run_event: Callable
    save_uploaded_workbook: Callable
    filename_fields_from_request: Callable
    download_generated_workbooks: Callable


def register_bts_mark_routes(app: Flask, deps: BtsMarkRouteDeps) -> None:
    app.add_url_rule("/run/mark-tools/bts", endpoint="run_bts_mark", methods=["POST"],
                     view_func=lambda: run_bts_mark(deps))


def run_bts_mark(deps: BtsMarkRouteDeps):
    started = time.time()
    context = dict(tool_key="bts_mark", tool_name="BTS唛头", source_kind="official_tool")
    deps.set_audit_context(**context)
    upload = request.files.get("source_file")
    upload_count = int(bool(upload and str(upload.filename or "").strip()))
    with tempfile.TemporaryDirectory(prefix="bts_mark_") as tmp:
        try:
            if not upload_count:
                raise ValueError("请先上传BTS唛头的订单汇总表。")
            if not bts_templates_ready():
                raise RuntimeError("BTS唛头模板尚未就绪，请联系管理员。")
            source = deps.save_uploaded_workbook(upload, Path(tmp), "BTS唛头订单汇总表")
            outputs, issues = generate_bts_mark_files(source, Path(tmp) / "outputs",
                filename_fields=deps.filename_fields_from_request())
        except Exception as exc:
            deps.record_tool_run_event(**context, status="failed", duration_ms=int((time.time()-started)*1000),
                upload_count=upload_count, output_names=[], error_message=str(exc))
            flash(f"BTS唛头生成失败：{exc}")
            return redirect(url_for("tool_page", tool_id="bts_mark"))
        deps.record_tool_run_event(**context, status="success", duration_ms=int((time.time()-started)*1000),
            upload_count=1, output_names=[p.name for p in outputs], metadata={"issues": issues})
        return deps.download_generated_workbooks(outputs, issues, f"{source.stem}_BTS唛头结果")
