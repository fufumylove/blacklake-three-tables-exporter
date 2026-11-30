from __future__ import annotations

from dataclasses import dataclass
import io
import json
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Callable

from flask import Flask, flash, jsonify, redirect, request, send_file, url_for

from processors import build_label_index, build_label_split_pdf_bytes, resolve_label_selection
from .service import (
    LabelSplitterRuntimeDeps,
    create_label_split_job,
    ensure_label_split_product_map_dir,
    label_split_index_path,
    label_split_job_path,
    load_label_product_lookup,
    load_label_split_index,
    read_label_product_map_rows,
    resolve_label_product_name,
)


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@dataclass(frozen=True)
class LabelSplitterRouteDeps:
    runtime: LabelSplitterRuntimeDeps
    set_audit_context: Callable[..., None]
    save_uploaded_pdfs: Callable[..., tuple[int, str]]
    save_uploaded_workbook: Callable[..., Path]
    sanitize_folder_name: Callable[[str], str]
    record_tool_run_event: Callable[..., None]
    send_archived_bytes: Callable[..., object]


def register_label_splitter_routes(app: Flask, deps: LabelSplitterRouteDeps) -> None:
    app.add_url_rule(
        "/api/label-split/index",
        endpoint="label_split_index",
        view_func=lambda: label_split_index(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/run/label-split",
        endpoint="run_label_split",
        view_func=lambda: run_label_split(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/tools/label-split/product-map/download",
        endpoint="download_label_product_map",
        view_func=lambda: download_label_product_map(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/run/label-split/product-map",
        endpoint="save_label_product_map",
        view_func=lambda: save_label_product_map(deps),
        methods=["POST"],
    )


def label_split_index(deps: LabelSplitterRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key="label_splitter", tool_name="标贴拆分", source_kind="official_tool")
    files = request.files.getlist("files")
    if not files:
        deps.record_tool_run_event(
            tool_key="label_splitter",
            tool_name="标贴拆分",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message="请先选择客户标贴 PDF。",
        )
        return jsonify({"ok": False, "error": "请先选择客户标贴 PDF。"}), 400

    job_id, job_dir, upload_dir = create_label_split_job(deps.runtime)
    try:
        count, folder_hint = deps.save_uploaded_pdfs(files, upload_dir)
        if count == 0:
            raise ValueError("没有收到可用的 PDF 文件。")

        selected_name = (request.form.get("folder_name") or "").strip()
        upload_name = deps.sanitize_folder_name(selected_name or folder_hint or "标贴")
        index_data = build_label_index(upload_dir)
        index_data["upload_name"] = upload_name
        label_split_index_path(job_dir).write_text(
            json.dumps(index_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        deps.record_tool_run_event(
            tool_key="label_splitter",
            tool_name="标贴拆分",
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=len(files),
            output_names=[],
            error_message=str(exc),
        )
        return jsonify({"ok": False, "error": f"标贴读取失败：{exc}"}), 400

    deps.record_tool_run_event(
        tool_key="label_splitter",
        tool_name="标贴拆分",
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=count,
        output_names=[],
        metadata={"job_id": job_id, "upload_name": upload_name},
    )
    return jsonify(
        {
            "ok": True,
            "job_id": job_id,
            "upload_name": upload_name,
            "source_files": index_data.get("source_files", []),
            "skipped_files": index_data.get("skipped_files", []),
            "po_numbers": index_data.get("po_numbers", []),
            "total_pages": index_data.get("total_pages", 0),
            "matched_pages": index_data.get("matched_pages", 0),
            "unmatched_pages": index_data.get("unmatched_pages", 0),
            "keycodes": index_data.get("keycodes", []),
        }
    )


def run_label_split(deps: LabelSplitterRouteDeps):
    async_request = request.headers.get("X-Portal-Async", "") == "1"
    deps.set_audit_context(tool_key="label_splitter", tool_name="标贴拆分", source_kind="official_tool")
    job_id = (request.form.get("job_id") or "").strip()
    export_mode = (request.form.get("export_mode") or "selected").strip().lower()
    keycode_queries = []
    for value in request.form.getlist("keycode_query"):
        text = (value or "").strip()
        if text:
            keycode_queries.append(text)

    def fail(message: str, status_code: int = 400):
        if async_request:
            return jsonify({"ok": False, "error": message}), status_code
        flash(message)
        return redirect(url_for("tool_page", tool_id="label_splitter"))

    if not job_id:
        return fail("请先上传并读取客户标贴 PDF。")
    if export_mode != "all" and not keycode_queries:
        return fail("请至少填写 1 个 keycode / CPID。")

    if export_mode != "all":
        normalized_counts: dict[str, int] = {}
        normalized_labels: dict[str, str] = {}
        for query in keycode_queries:
            normalized = re.sub(r"[^0-9A-Z]+", "", query.upper())
            if not normalized:
                continue
            normalized_counts[normalized] = normalized_counts.get(normalized, 0) + 1
            normalized_labels.setdefault(normalized, query)

        duplicate_labels = [normalized_labels[key] for key, count in normalized_counts.items() if count > 1]
        if duplicate_labels:
            preview = "、".join(duplicate_labels[:5])
            suffix = " 等" if len(duplicate_labels) > 5 else ""
            return fail(f"款号不能重复，检测到重复项：{preview}{suffix}。请删除或修改后再导出。")

    job_dir = label_split_job_path(deps.runtime, job_id)
    if job_dir is None:
        return fail("这次上传的标贴缓存已经过期，请重新读取一次 PDF。")

    try:
        index_data = load_label_split_index(job_dir)
        product_entries = load_label_product_lookup(deps.runtime)
        upload_name = deps.sanitize_folder_name(str(index_data.get("upload_name") or "标贴"))
        outputs: list[tuple[str, str, bytes]] = []
        seen_keys: set[tuple[str, str]] = set()
        unmatched_items: list[dict[str, object]] = []

        selections = []
        if export_mode == "all":
            selections = list(index_data.get("keycodes", []))
        else:
            for query in keycode_queries:
                selections.append(resolve_label_selection(index_data, query))

        for selection in selections:
            dedupe_key = (str(selection.get("po") or ""), str(selection.get("keycode") or ""))
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)

            matched_product_name = resolve_label_product_name(selection.get("keycode") or "", product_entries)
            product_name = matched_product_name or "未匹配品名"
            if not matched_product_name:
                unmatched_items.append(
                    {
                        "po": str(selection.get("po") or ""),
                        "keycode": str(selection.get("keycode") or ""),
                        "page_count": int(selection.get("page_count") or 0),
                    }
                )
            output_stem = deps.sanitize_folder_name(
                f"{selection.get('po', '')}_{selection.get('keycode', '')}_{product_name}_{selection.get('page_count', 0)}页"
            )
            pdf_bytes = build_label_split_pdf_bytes(
                job_dir / "uploads",
                index_data,
                selection,
            )
            outputs.append((str(selection.get("po") or ""), f"{output_stem}.pdf", pdf_bytes))
    except Exception as exc:
        return fail(f"标贴拆分失败：{exc}")

    if not outputs:
        return fail("没有生成可下载的标贴 PDF。")

    if len(outputs) == 1:
        _po, filename, pdf_bytes = outputs[0]
        response = deps.send_archived_bytes(
            pdf_bytes,
            download_name=filename,
            mimetype="application/pdf",
            metadata={"job_id": job_id, "export_mode": export_mode},
        )
        if unmatched_items:
            response.headers["X-Label-Split-Unmatched"] = json.dumps(unmatched_items, ensure_ascii=False)
        return response

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for po, filename, pdf_bytes in outputs:
            po_folder = deps.sanitize_folder_name(str(po or "未知PO"))
            archive.writestr(f"{po_folder}/{filename}", pdf_bytes)
    zip_buffer.seek(0)

    response = deps.send_archived_bytes(
        zip_buffer.getvalue(),
        download_name=f"{upload_name}_{'全部款号标贴结果' if export_mode == 'all' else '标贴结果'}.zip",
        mimetype="application/zip",
        metadata={"job_id": job_id, "export_mode": export_mode},
    )
    if unmatched_items:
        response.headers["X-Label-Split-Unmatched"] = json.dumps(unmatched_items, ensure_ascii=False)
    return response


def download_label_product_map(deps: LabelSplitterRouteDeps):
    if not deps.runtime.product_map_path.exists():
        flash("当前还没有上传产品资料。")
        return redirect(url_for("tool_page", tool_id="label_splitter"))
    return send_file(
        deps.runtime.product_map_path,
        as_attachment=True,
        download_name="产品资料.xlsx",
        mimetype=EXCEL_MIMETYPE,
    )


def save_label_product_map(deps: LabelSplitterRouteDeps):
    source_upload = request.files.get("product_map_file")
    if not source_upload or not str(getattr(source_upload, "filename", "") or "").strip():
        flash("请先上传产品资料 Excel。")
        return redirect(url_for("tool_page", tool_id="label_splitter"))

    saved_rows: list[dict[str, str]] = []
    file_bytes = b""
    with tempfile.TemporaryDirectory(prefix="label_split_product_map_") as tmpdir:
        workdir = Path(tmpdir)
        try:
            source_path = deps.save_uploaded_workbook(source_upload, workdir, "产品资料 Excel")
            saved_rows = read_label_product_map_rows(source_path)
            file_bytes = source_path.read_bytes()
        except Exception as exc:
            flash(f"产品资料更新失败：{exc}")
            return redirect(url_for("tool_page", tool_id="label_splitter"))

    ensure_label_split_product_map_dir(deps.runtime)
    deps.runtime.product_map_path.write_bytes(file_bytes)
    flash(f"产品资料已更新，共载入 {len(saved_rows)} 条产品编号和中文品名对应关系。")
    return redirect(url_for("tool_page", tool_id="label_splitter"))
