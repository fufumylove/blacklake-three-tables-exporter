"""Routes for maintaining the current product list and converting BOMs."""

from __future__ import annotations

import io
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from flask import Flask, flash, redirect, render_template, request, url_for

from .service import XLSX_MIMETYPE
from .store import (
    convert_current_bom,
    current_catalog_status,
    current_purchase_order_status,
    replace_current_catalog,
    replace_current_purchase_orders,
)


TOOL_KEY = "product_import_conversion"
TOOL_NAME = "商品导入转换"
ZIP_MIMETYPE = "application/zip"


@dataclass(frozen=True)
class ProductImportConversionRouteDeps:
    runtime_dir: Path
    tool_map: Mapping[str, dict[str, object]]
    script_directory: Callable[[], dict[str, object]]
    base_template_context: Callable[[dict[str, object]], dict[str, object]]
    catalog_entry_by_key: Callable[..., dict[str, object] | None]
    official_catalog_key: Callable[[str], str]
    tool_route: Callable[[dict[str, object]], str]
    tool_usage_guide: Callable[[dict[str, object]], dict[str, object]]
    set_audit_context: Callable[..., None]
    save_uploaded_workbook: Callable[..., Path]
    record_tool_run_event: Callable[..., None]
    send_archived_bytes: Callable[..., object]


def register_product_import_conversion_routes(app: Flask, deps: ProductImportConversionRouteDeps) -> None:
    app.add_url_rule(
        "/product-import-conversion",
        endpoint="product_import_conversion_home",
        view_func=lambda: home(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-import-conversion/catalog",
        endpoint="update_product_import_conversion_catalog",
        view_func=lambda: update_catalog(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/product-import-conversion/convert",
        endpoint="run_product_import_conversion",
        view_func=lambda: run_conversion(deps),
        methods=["POST"],
    )


def _redirect_home():
    return redirect(url_for("product_import_conversion_home"))


def _count_change_text(value: int | None) -> str:
    if value is None:
        return "已建立当前基线"
    if value == 0:
        return "较上次无变化"
    return f"较上次 {value:+d}"


def _tool(deps: ProductImportConversionRouteDeps) -> dict[str, object]:
    tool = dict(deps.tool_map[TOOL_KEY])
    script_directory = deps.script_directory()
    catalog_tool = deps.catalog_entry_by_key(script_directory, deps.official_catalog_key(TOOL_KEY)) or {}
    return {
        **tool,
        **catalog_tool,
        "route": deps.tool_route(tool),
        "run_route": url_for("run_product_import_conversion"),
        "source_kind": "official",
    }


def home(deps: ProductImportConversionRouteDeps):
    script_directory = deps.script_directory()
    context = deps.base_template_context(script_directory)
    context["tool"] = _tool(deps)
    context["tool_usage"] = deps.tool_usage_guide(deps.tool_map[TOOL_KEY])
    context["product_import_catalog"] = current_catalog_status(deps.runtime_dir)
    context["product_import_purchase_orders"] = current_purchase_order_status(deps.runtime_dir)
    context["catalog_update_route"] = url_for("update_product_import_conversion_catalog")
    return render_template("product_import_conversion.html", **context)


def _record_failure(
    deps: ProductImportConversionRouteDeps,
    *,
    started_at: float,
    upload_count: int,
    error: Exception | str,
    action: str,
) -> None:
    deps.record_tool_run_event(
        tool_key=TOOL_KEY,
        tool_name=TOOL_NAME,
        source_kind="official_tool",
        status="failed",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=upload_count,
        output_names=[],
        error_message=str(error),
        metadata={"action": action},
    )


def _save_catalog_upload(upload, target_path: Path) -> tuple[Path, str]:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError("请先选择金蝶引出的完整商品列表。")
    if Path(filename).suffix.lower() != ".xlsx":
        raise ValueError("完整商品列表需要是 `.xlsx` 文件。")
    upload.save(target_path)
    if not target_path.is_file() or target_path.stat().st_size == 0:
        raise ValueError("完整商品列表为空或上传失败。")
    return target_path, filename


def _save_purchase_order_upload(upload, target_path: Path) -> tuple[Path, str]:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        raise ValueError("请先选择金蝶引出的采购订单列表。")
    if Path(filename).suffix.lower() != ".xlsx":
        raise ValueError("采购订单列表需要是 `.xlsx` 文件。")
    upload.save(target_path)
    if not target_path.is_file() or target_path.stat().st_size == 0:
        raise ValueError("采购订单列表为空或上传失败。")
    return target_path, filename


def update_catalog(deps: ProductImportConversionRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key=TOOL_KEY, tool_name=TOOL_NAME, source_kind="official_tool")
    catalog_upload = request.files.get("catalog_file")
    purchase_order_upload = request.files.get("purchase_order_file")
    has_catalog = bool(catalog_upload and getattr(catalog_upload, "filename", ""))
    has_purchase_orders = bool(purchase_order_upload and getattr(purchase_order_upload, "filename", ""))
    upload_count = int(has_catalog) + int(has_purchase_orders)
    action = "catalog_update" if has_catalog else "purchase_order_update"
    with tempfile.TemporaryDirectory(prefix="product_import_catalog_") as temp_dir:
        try:
            if upload_count != 1:
                raise ValueError("请一次只选择完整商品列表或采购订单列表中的一种资料。")
            if has_catalog:
                staged_path, source_name = _save_catalog_upload(
                    catalog_upload,
                    Path(temp_dir) / "catalog.xlsx",
                )
                status = replace_current_catalog(deps.runtime_dir, staged_path, source_name)
            else:
                staged_path, source_name = _save_purchase_order_upload(
                    purchase_order_upload,
                    Path(temp_dir) / "purchase-orders.xlsx",
                )
                status = replace_current_purchase_orders(deps.runtime_dir, staged_path, source_name)
        except Exception as exc:
            _record_failure(deps, started_at=started_at, upload_count=upload_count, error=exc, action=action)
            label = "商品库" if has_catalog else "采购订单参考库"
            flash(f"{label}更新失败：{exc}")
            return _redirect_home()

    deps.record_tool_run_event(
        tool_key=TOOL_KEY,
        tool_name=TOOL_NAME,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[],
        metadata=(
            {
                "action": action,
                "source_name": status.source_name,
                "item_count": status.item_count,
                "item_count_delta": status.item_count_delta,
            }
            if has_catalog
            else {
                "action": action,
                "source_name": status.source_name,
                "record_count": status.record_count,
                "reference_count": status.reference_count,
                "record_count_delta": status.record_count_delta,
                "reference_count_delta": status.reference_count_delta,
            }
        ),
    )
    if has_catalog:
        flash(
            f"商品库已更新：{status.item_count} 条商品，"
            f"{_count_change_text(status.item_count_delta)}。当前只保留这一个版本，旧商品库已替换。"
        )
    else:
        flash(
            f"采购订单参考库已更新：{status.record_count} 条有效记录、"
            f"{status.reference_count} 个商品编码；有效记录{_count_change_text(status.record_count_delta)}，"
            f"商品编码{_count_change_text(status.reference_count_delta)}。旧采购订单文件已替换。"
        )
    return _redirect_home()


def run_conversion(deps: ProductImportConversionRouteDeps):
    started_at = time.time()
    deps.set_audit_context(tool_key=TOOL_KEY, tool_name=TOOL_NAME, source_kind="official_tool")
    upload = request.files.get("bom_file")
    upload_count = int(bool(upload and getattr(upload, "filename", "")))
    with tempfile.TemporaryDirectory(prefix="product_import_conversion_") as temp_dir:
        try:
            source_path = deps.save_uploaded_workbook(upload, Path(temp_dir), "BOM 文件")
            result = convert_current_bom(deps.runtime_dir, source_path)
        except Exception as exc:
            _record_failure(deps, started_at=started_at, upload_count=upload_count, error=exc, action="convert")
            flash(f"商品导入转换失败：{exc}")
            return _redirect_home()

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr(result.completed_bom_name, result.completed_bom_bytes)
        zipped.writestr(result.import_template_name, result.import_template_bytes)
    download_name = f"{Path(result.completed_bom_name).stem.replace('_完整BOM_补齐编号', '')}_商品导入转换结果.zip"
    deps.record_tool_run_event(
        tool_key=TOOL_KEY,
        tool_name=TOOL_NAME,
        source_kind="official_tool",
        status="success",
        duration_ms=int((time.time() - started_at) * 1000),
        upload_count=1,
        output_names=[result.completed_bom_name, result.import_template_name],
        metadata={
            "action": "convert",
            "newly_allocated_count": result.newly_allocated_count,
            "line_multi_unit_count": result.line_multi_unit_count,
            "purchase_reference_fill_count": result.purchase_reference_fill_count,
            "barcode_count": result.barcode_count,
        },
    )
    return deps.send_archived_bytes(
        archive.getvalue(),
        download_name=download_name,
        mimetype=ZIP_MIMETYPE,
        metadata={
            "tool_key": TOOL_KEY,
            "newly_allocated_count": result.newly_allocated_count,
            "line_multi_unit_count": result.line_multi_unit_count,
            "purchase_reference_fill_count": result.purchase_reference_fill_count,
            "barcode_count": result.barcode_count,
            "files": [result.completed_bom_name, result.import_template_name],
        },
    )
