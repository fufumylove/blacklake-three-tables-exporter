from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from flask import Flask, flash, redirect, render_template, request, url_for

from ecosurety_components_tool import (
    csv_bytes_for_rows,
    csv_template_bytes,
    export_filename,
    parse_csv_upload,
    rows_from_form,
)


TOOL_KEY = "ecosurety_components"
TOOL_NAME = "Ecosurety 组件填报导出"


@dataclass(frozen=True)
class EcosuretyComponentsRouteDeps:
    page_context: Callable[..., dict[str, object]]
    set_audit_context: Callable[..., None]
    record_tool_run_event: Callable[..., None]
    save_uploaded_file: Callable[..., Path]
    send_archived_bytes: Callable[..., object]


def register_ecosurety_components_routes(app: Flask, deps: EcosuretyComponentsRouteDeps) -> None:
    app.add_url_rule(
        "/run/ecosurety-components",
        endpoint="run_ecosurety_components",
        view_func=lambda: run_ecosurety_components(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/tools/ecosurety-components",
        endpoint="ecosurety_components_home",
        view_func=lambda: ecosurety_components_home(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/tools/ecosurety-components/template",
        endpoint="download_ecosurety_components_template",
        view_func=lambda: download_ecosurety_components_template(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/tools/ecosurety-components/import",
        endpoint="import_ecosurety_components",
        view_func=lambda: import_ecosurety_components(deps),
        methods=["POST"],
    )


def run_ecosurety_components(deps: EcosuretyComponentsRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key=TOOL_KEY, tool_name=TOOL_NAME, source_kind="official_tool")
    rows = rows_from_form(request.form)
    if not rows:
        deps.record_tool_run_event(
            tool_key=TOOL_KEY,
            tool_name=TOOL_NAME,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="没有可导出的组件行。",
        )
        flash("没有可导出的组件行，请至少填写一个组件。")
        return redirect(url_for("ecosurety_components_home"))

    csv_bytes = csv_bytes_for_rows(rows)
    output_name = export_filename(request.form.get("export_filename"))
    deps.record_tool_run_event(
        tool_key=TOOL_KEY,
        tool_name=TOOL_NAME,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=0,
        output_names=[output_name],
        metadata={"component_rows": len(rows)},
    )
    return deps.send_archived_bytes(
        csv_bytes,
        download_name=output_name,
        mimetype="text/csv",
    )


def ecosurety_components_home(deps: EcosuretyComponentsRouteDeps):
    return render_template(
        "ecosurety_components.html",
        **deps.page_context(),
    )


def download_ecosurety_components_template(deps: EcosuretyComponentsRouteDeps):
    return deps.send_archived_bytes(
        csv_template_bytes(),
        download_name="ecosurety_components_template.csv",
        mimetype="text/csv",
    )


def import_ecosurety_components(deps: EcosuretyComponentsRouteDeps):
    deps.set_audit_context(tool_key=TOOL_KEY, tool_name=TOOL_NAME, source_kind="official_tool")
    file = request.files.get("component_csv")
    if file is None or not str(file.filename or "").strip():
        flash("请先选择 Ecosurety CSV 文件。")
        return redirect(url_for("ecosurety_components_home"))

    with tempfile.TemporaryDirectory(prefix="ecosurety_components_import_") as tmpdir:
        try:
            source_path = deps.save_uploaded_file(file, Path(tmpdir), "Ecosurety CSV 文件", allowed_suffixes={".csv"})
            with source_path.open("rb") as saved_file:
                rows, warnings = parse_csv_upload(saved_file)
        except Exception as exc:
            flash(f"CSV 导入失败：{exc}")
            return redirect(url_for("ecosurety_components_home"))

    context = deps.page_context(
        rows,
        warnings=warnings,
        source_name=str(file.filename or ""),
    )
    return render_template("ecosurety_components.html", **context)
