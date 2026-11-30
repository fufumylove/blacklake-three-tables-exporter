from __future__ import annotations

import io
import mimetypes
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from flask import Flask, abort, flash, redirect, render_template, request, send_file, url_for

from portal_tools.product_library.inbox import ProductLibraryInboxSaveResult, save_product_library_inbox_files
from portal_tools.product_library.thumbnails import PRODUCT_LIBRARY_THUMBNAIL_SIZES, product_library_thumbnail_path
from portal_tools.product_library.view_model import (
    product_library_asset_filters,
    PRODUCT_LIBRARY_LIFECYCLE_LABELS,
    PRODUCT_LIBRARY_LIFECYCLE_OPTIONS,
    PRODUCT_LIBRARY_MODEL_ACCEPT,
    product_library_public_field_options,
)


TOOL_KEY = "product_library"
TOOL_NAME = "产品资料库"
IMPORT_TOOL_KEY = "product_library_import"
IMPORT_TOOL_NAME = "产品资料库导入"
INBOX_TOOL_KEY = "product_library_inbox"
INBOX_TOOL_NAME = "产品资料库原始资料"
XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@dataclass(frozen=True)
class ProductLibraryRouteDeps:
    tool_map: Mapping[str, dict[str, object]]
    script_directory: Callable[[], object]
    base_template_context: Callable[[object], dict[str, object]]
    catalog_entry_by_key: Callable[..., dict[str, object] | None]
    official_catalog_key: Callable[[str], str]
    tool_route: Callable[[dict[str, object]], str]
    tool_usage_guide: Callable[[dict[str, object]], object]
    view_model: Callable[[], dict[str, object]]
    xlsx_bytes: Callable[[list[str], list[list[object]]], bytes]
    template_headers: list[str]
    send_archived_bytes: Callable[..., object]
    ensure_db: Callable[[], Path]
    list_products: Callable[..., list[dict[str, object]]]
    assets_by_product: Callable[[], dict[int, list[dict[str, object]]]]
    public_field_labels: Mapping[str, str]
    public_field_keys: Callable[[dict[str, object]], list[str]]
    public_pdf_url: Callable[[dict[str, object]], str]
    require_editor: Callable[[], object | None]
    set_audit_context: Callable[..., None]
    upsert_product: Callable[..., tuple[dict[str, object], bool]]
    public_fields_from_form: Callable[..., list[str]]
    current_user_id: Callable[[], int | None]
    save_upload_as_asset: Callable[[int, object, str, str], dict[str, object] | None]
    record_tool_run_event: Callable[..., None]
    update_product: Callable[..., dict[str, object]]
    update_all_public_fields: Callable[..., int]
    get_product: Callable[..., dict[str, object] | None]
    qr_pdf_bytes: Callable[[dict[str, object], str], bytes]
    safe_path_component: Callable[..., str]
    soft_delete_product: Callable[..., object]
    get_asset: Callable[..., dict[str, object] | None]
    asset_path: Callable[[dict[str, object]], Path | None]
    delete_asset: Callable[..., dict[str, object]]
    get_product_by_public_token: Callable[..., dict[str, object] | None]
    list_assets: Callable[..., list[dict[str, object]]]
    public_pdf_bytes: Callable[[dict[str, object], list[dict[str, object]]], bytes]
    inbox_dir: Path
    workbook_extensions: set[str]
    safe_filename: Callable[..., str]
    log_saved_upload: Callable[..., None]
    create_import_batch: Callable[..., dict[str, object]]
    import_from_workbook: Callable[[Path, Path | None, Path], tuple[dict[str, object], str]]
    update_import_batch: Callable[..., object]
    save_inbox_files: Callable[..., ProductLibraryInboxSaveResult]
    format_storage_bytes: Callable[[int], str]
    csrf_token: Callable[[], str]
    csrf_validator: Callable[[str], bool]
    list_categories: Callable[..., list[dict[str, object]]] = lambda *_args, **_kwargs: []
    create_category: Callable[..., dict[str, object]] = lambda *_args, **_kwargs: {}
    update_category: Callable[..., dict[str, object]] = lambda *_args, **_kwargs: {}
    merge_category: Callable[..., dict[str, object]] = lambda *_args, **_kwargs: {}
    queue_reindex: Callable[[bool], int] = lambda _force: 0
    list_category_suggestions: Callable[..., list[dict[str, object]]] = lambda *_args, **_kwargs: []
    resolve_category_suggestion: Callable[..., dict[str, object]] = lambda *_args, **_kwargs: {}
    resolve_category: Callable[..., dict[str, object] | None] = lambda *_args, **_kwargs: None
    set_product_category: Callable[..., dict[str, object]] = lambda *_args, **_kwargs: {}


def register_product_library_routes(app: Flask, deps: ProductLibraryRouteDeps) -> None:
    app.add_url_rule("/product-library", endpoint="product_library_home", view_func=lambda: product_library_home(deps), methods=["GET"])
    app.add_url_rule("/product-library/template", endpoint="download_product_library_template", view_func=lambda: download_product_library_template(deps), methods=["GET"])
    app.add_url_rule("/product-library/export", endpoint="export_product_library_data", view_func=lambda: export_product_library_data(deps), methods=["GET"])
    app.add_url_rule("/product-library/products", endpoint="create_product_library_product_route", view_func=lambda: create_product_library_product_route(deps), methods=["POST"])
    app.add_url_rule("/product-library/products/<int:product_id>", endpoint="update_product_library_product_route", view_func=lambda product_id: update_product_library_product_route(deps, product_id), methods=["POST"])
    app.add_url_rule("/product-library/products/<int:product_id>/editor", endpoint="product_library_product_editor", view_func=lambda product_id: product_library_product_editor(deps, product_id), methods=["GET"])
    app.add_url_rule("/product-library/public-fields", endpoint="update_product_library_public_fields_route", view_func=lambda: update_product_library_public_fields_route(deps), methods=["POST"])
    app.add_url_rule("/product-library/products/<int:product_id>/qr", endpoint="download_product_library_qr_pdf", view_func=lambda product_id: download_product_library_qr_pdf(deps, product_id), methods=["GET"])
    app.add_url_rule("/product-library/products/<int:product_id>/delete", endpoint="delete_product_library_product_route", view_func=lambda product_id: delete_product_library_product_route(deps, product_id), methods=["POST"])
    app.add_url_rule("/product-library/assets/<int:asset_id>/delete", endpoint="delete_product_library_asset_route", view_func=lambda asset_id: delete_product_library_asset_route(deps, asset_id), methods=["POST"])
    app.add_url_rule("/product-library/public/<token>.pdf", endpoint="public_product_library_pdf", view_func=lambda token: public_product_library_pdf(deps, token), methods=["GET"])
    app.add_url_rule("/product-library/import", endpoint="import_product_library_products", view_func=lambda: import_product_library_products(deps), methods=["POST"])
    app.add_url_rule("/product-library/inbox", endpoint="upload_product_library_inbox", view_func=lambda: upload_product_library_inbox(deps), methods=["POST"])
    app.add_url_rule("/product-library/assets/<int:asset_id>/download", endpoint="download_product_library_asset", view_func=lambda asset_id: download_product_library_asset(deps, asset_id), methods=["GET"])
    app.add_url_rule("/product-library/assets/<int:asset_id>/preview", endpoint="preview_product_library_asset", view_func=lambda asset_id: preview_product_library_asset(deps, asset_id), methods=["GET"])
    app.add_url_rule("/product-library/assets/<int:asset_id>/thumbnail/<variant>", endpoint="thumbnail_product_library_asset", view_func=lambda asset_id, variant: thumbnail_product_library_asset(deps, asset_id, variant), methods=["GET"])
    app.add_url_rule("/product-library/categories", endpoint="create_product_library_category_route", view_func=lambda: create_product_library_category_route(deps), methods=["POST"])
    app.add_url_rule("/product-library/categories/<int:category_id>", endpoint="update_product_library_category_route", view_func=lambda category_id: update_product_library_category_route(deps, category_id), methods=["POST"])
    app.add_url_rule("/product-library/categories/<int:category_id>/merge", endpoint="merge_product_library_category_route", view_func=lambda category_id: merge_product_library_category_route(deps, category_id), methods=["POST"])
    app.add_url_rule("/product-library/search-index/rebuild", endpoint="rebuild_product_library_search_index", view_func=lambda: rebuild_product_library_search_index(deps), methods=["POST"])
    app.add_url_rule("/product-library/category-suggestions/<int:suggestion_id>/accept", endpoint="accept_product_library_category_suggestion", view_func=lambda suggestion_id: accept_product_library_category_suggestion(deps, suggestion_id), methods=["POST"])
    app.add_url_rule("/product-library/category-suggestions/<int:suggestion_id>/reject", endpoint="reject_product_library_category_suggestion", view_func=lambda suggestion_id: reject_product_library_category_suggestion(deps, suggestion_id), methods=["POST"])


def product_library_home(deps: ProductLibraryRouteDeps):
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
    product_library = deps.view_model()
    product_library["csrf_token"] = _csrf_token(deps)
    context["product_library"] = product_library
    return render_template("product_library.html", **context)


def _csrf_token(deps: ProductLibraryRouteDeps) -> str:
    try:
        token = str(deps.csrf_token() or "")
    except Exception as exc:
        raise RuntimeError("产品资料库 CSRF token 未配置。") from exc
    if not token or len(token) > 512:
        raise RuntimeError("产品资料库 CSRF token 未配置。")
    return token


def _csrf_gate(deps: ProductLibraryRouteDeps) -> None:
    supplied = str(request.form.get("csrf_token") or "")
    if not supplied or len(supplied) > 512:
        abort(403)
    try:
        valid = bool(deps.csrf_validator(supplied))
    except Exception:
        valid = False
    if not valid:
        abort(403)


def download_product_library_template(deps: ProductLibraryRouteDeps):
    payload = deps.xlsx_bytes(deps.template_headers, [])
    return deps.send_archived_bytes(
        payload,
        download_name="产品资料库导入模板.xlsx",
        mimetype=XLSX_MIMETYPE,
    )


def export_product_library_data(deps: ProductLibraryRouteDeps):
    db_path = deps.ensure_db()
    query = str(request.args.get("q") or "").strip()
    lifecycle_status = str(request.args.get("category") or "").strip().lower()
    if lifecycle_status not in PRODUCT_LIBRARY_LIFECYCLE_LABELS:
        lifecycle_status = ""
    category_id = request.args.get("category_id", type=int)
    index_status = str(request.args.get("index_status") or "").strip().lower()
    products = deps.list_products(
        db_path,
        query=query,
        lifecycle_status=lifecycle_status,
        category_id=category_id,
        index_status=index_status,
        asset_filters=product_library_asset_filters(),
        limit=None,
    )
    assets_by_product = deps.assets_by_product()
    headers = ["keycode", "产品阶段", "产品品类", "产品条码", "中文品名", "英文品名", "材质", "售价", "客户PDF字段", "客户PDF链接", "图片数量", "3D图数量", "图片文件名", "3D图文件名"]
    rows = []
    for product in products:
        assets = assets_by_product.get(int(product["id"]), [])
        names_by_type = {"image": [], "stp": []}
        for asset in assets:
            asset_type = str(asset.get("asset_type") or "")
            target_type = "stp" if asset_type in {"stp", "cad", "model3d"} else asset_type
            names_by_type.setdefault(target_type, []).append(str(asset.get("original_name") or ""))
        rows.append(
            [
                product.get("keycode", ""),
                PRODUCT_LIBRARY_LIFECYCLE_LABELS.get(str(product.get("lifecycle_status") or ""), "打样中"),
                product.get("category_name", ""),
                product.get("barcode", ""),
                product.get("name_zh", ""),
                product.get("name_en", ""),
                product.get("material", ""),
                product.get("price", ""),
                " / ".join(deps.public_field_labels.get(field, field) for field in deps.public_field_keys(product)),
                deps.public_pdf_url(product),
                len(names_by_type["image"]),
                len(names_by_type["stp"]),
                "; ".join(names_by_type["image"]),
                "; ".join(names_by_type["stp"]),
            ]
        )

    payload = deps.xlsx_bytes(headers, rows)
    return deps.send_archived_bytes(
        payload,
        download_name="产品资料库导出.xlsx",
        mimetype=XLSX_MIMETYPE,
    )


def create_product_library_product_route(deps: ProductLibraryRouteDeps):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    started_at = time.time()
    deps.set_audit_context(tool_key=TOOL_KEY, tool_name=TOOL_NAME, source_kind="official_tool")
    try:
        product, _created = deps.upsert_product(
            deps.ensure_db(),
            keycode=request.form.get("keycode", ""),
            barcode=request.form.get("barcode", ""),
            name_zh=request.form.get("name_zh", ""),
            name_en=request.form.get("name_en", ""),
            material=request.form.get("material", ""),
            price=request.form.get("price", ""),
            lifecycle_status=request.form.get("lifecycle_status", "sampling"),
            category_id=request.form.get("category_id") or None,
            category_source=("manual" if request.form.get("category_id") else ""),
            public_fields=deps.public_fields_from_form(),
            user_id=deps.current_user_id(),
        )
        uploaded_assets = []
        for field_name, asset_type, label in [
            ("image_file", "image", "产品图片"),
            ("stp_file", "stp", "3D图"),
        ]:
            asset = deps.save_upload_as_asset(int(product["id"]), request.files.get(field_name), asset_type, label)
            if asset:
                uploaded_assets.append(asset)
        deps.record_tool_run_event(
            tool_key=TOOL_KEY,
            tool_name=TOOL_NAME,
            source_kind="official_tool",
            status="success",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=len(uploaded_assets),
            output_names=[],
            metadata={"action": "save_product", "keycode": product.get("keycode", "")},
        )
        flash("产品资料已保存。")
    except Exception as exc:
        deps.record_tool_run_event(
            tool_key=TOOL_KEY,
            tool_name=TOOL_NAME,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message=str(exc),
            metadata={"action": "save_product"},
        )
        flash(f"产品资料保存失败：{exc}")
    return redirect(url_for(
        "product_library_home",
        q=request.args.get("q", ""),
        view=request.args.get("view", "table"),
        category=request.args.get("category", ""),
        page=request.args.get("page", "1"),
    ))


def product_library_product_editor(deps: ProductLibraryRouteDeps, product_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    product = deps.get_product(deps.ensure_db(), product_id)
    if product is None or not product.get("is_active"):
        abort(404)
    return render_template(
        "product_library/_editor.html",
        product=product,
        lifecycle_options=PRODUCT_LIBRARY_LIFECYCLE_OPTIONS,
        categories=getattr(deps, "list_categories", lambda *_args, **_kwargs: [])(deps.ensure_db()),
        public_field_options=product_library_public_field_options(product.get("public_fields")),
        model_accept=PRODUCT_LIBRARY_MODEL_ACCEPT,
        csrf_token=_csrf_token(deps),
        editor_id=f"product-edit-form-{int(product_id)}",
        update_route=url_for(
            "update_product_library_product_route",
            product_id=product_id,
            q=request.args.get("q", ""),
            view=request.args.get("view", "gallery"),
            category=request.args.get("category", ""),
            page=request.args.get("page", "1"),
        ),
        delete_route=url_for(
            "delete_product_library_product_route",
            product_id=product_id,
            q=request.args.get("q", ""),
            view=request.args.get("view", "gallery"),
            category=request.args.get("category", ""),
            page=request.args.get("page", "1"),
        ),
    )


def update_product_library_product_route(deps: ProductLibraryRouteDeps, product_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    try:
        product = deps.update_product(
            deps.ensure_db(),
            product_id,
            keycode=request.form.get("keycode", ""),
            barcode=request.form.get("barcode", ""),
            name_zh=request.form.get("name_zh", ""),
            name_en=request.form.get("name_en", ""),
            material=request.form.get("material", ""),
            price=request.form.get("price", ""),
            lifecycle_status=request.form.get("lifecycle_status"),
            category_id=request.form.get("category_id") or None,
            category_source=("manual" if request.form.get("category_id") else ""),
            public_fields=deps.public_fields_from_form(),
            user_id=deps.current_user_id(),
        )
        for field_name, asset_type, label in [
            ("image_file", "image", "产品图片"),
            ("stp_file", "stp", "3D图"),
        ]:
            deps.save_upload_as_asset(int(product["id"]), request.files.get(field_name), asset_type, label)
        flash("产品资料已更新。")
    except Exception as exc:
        flash(f"产品资料更新失败：{exc}")
    return redirect(f"{url_for('product_library_home', q=request.args.get('q', ''), view=request.args.get('view', 'table'), category=request.args.get('category', ''), page=request.args.get('page', '1'))}#product-{int(product_id)}")


def create_product_library_category_route(deps: ProductLibraryRouteDeps):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    try:
        category = deps.create_category(
            deps.ensure_db(),
            name=request.form.get("name", ""),
            aliases=request.form.get("aliases", ""),
            user_id=deps.current_user_id(),
        )
        flash(f"产品品类已创建：{category.get('name', '')}。")
    except Exception as exc:
        flash(f"产品品类创建失败：{exc}")
    return redirect(url_for("product_library_home"))


def update_product_library_category_route(deps: ProductLibraryRouteDeps, category_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    try:
        category = deps.update_category(
            deps.ensure_db(),
            category_id,
            name=request.form.get("name", ""),
            aliases=request.form.get("aliases", ""),
            user_id=deps.current_user_id(),
        )
        flash(f"产品品类已更新：{category.get('name', '')}。")
    except Exception as exc:
        flash(f"产品品类更新失败：{exc}")
    return redirect(url_for("product_library_home"))


def merge_product_library_category_route(deps: ProductLibraryRouteDeps, category_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    try:
        target_id = int(request.form.get("target_category_id") or 0)
        category = deps.merge_category(
            deps.ensure_db(),
            category_id,
            target_id,
            user_id=deps.current_user_id(),
        )
        flash(f"产品品类已合并到：{category.get('name', '')}。")
    except Exception as exc:
        flash(f"产品品类合并失败：{exc}")
    return redirect(url_for("product_library_home"))


def rebuild_product_library_search_index(deps: ProductLibraryRouteDeps):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    try:
        queued = deps.queue_reindex(True)
        flash(f"已把 {queued} 个产品加入智能检索索引队列。")
    except Exception as exc:
        flash(f"检索索引任务启动失败：{exc}")
    return redirect(url_for("product_library_home"))


def _pending_category_suggestion(deps: ProductLibraryRouteDeps, suggestion_id: int) -> dict[str, object] | None:
    suggestions = deps.list_category_suggestions(deps.ensure_db(), status="pending", limit=500)
    return next(
        (item for item in suggestions if int(item.get("id") or 0) == int(suggestion_id)),
        None,
    )


def accept_product_library_category_suggestion(deps: ProductLibraryRouteDeps, suggestion_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    try:
        suggestion = _pending_category_suggestion(deps, suggestion_id)
        if suggestion is None:
            raise ValueError("品类建议不存在或已经处理。")
        if (
            str(suggestion.get("category_source") or "") == "manual"
            and suggestion.get("category_id")
            and request.form.get("override_manual") != "1"
        ):
            deps.resolve_category_suggestion(
                deps.ensure_db(),
                suggestion_id,
                status="blocked_manual",
            )
            flash("该产品已有人工品类，AI 建议已记录但没有覆盖。")
            return redirect(url_for("product_library_home"))

        requested_category_id = request.form.get("category_id", type=int)
        category = None
        if requested_category_id:
            category = next(
                (
                    item
                    for item in deps.list_categories(deps.ensure_db())
                    if int(item.get("id") or 0) == requested_category_id
                ),
                None,
            )
            if category is None:
                raise ValueError("指定的产品品类不存在。")
        else:
            suggested_name = str(suggestion.get("suggested_name") or "").strip()
            category = deps.resolve_category(deps.ensure_db(), suggested_name)
            if category is None:
                category = deps.create_category(
                    deps.ensure_db(),
                    name=suggested_name,
                    user_id=deps.current_user_id(),
                )
        product = deps.set_product_category(
            deps.ensure_db(),
            int(suggestion["product_id"]),
            category_id=int(category["id"]),
            source="manual",
            user_id=deps.current_user_id(),
        )
        deps.resolve_category_suggestion(
            deps.ensure_db(),
            suggestion_id,
            status="accepted",
            resolved_category_id=int(category["id"]),
        )
        flash(f"已确认 {product.get('keycode', '')} 的品类：{category.get('name', '')}。")
    except Exception as exc:
        flash(f"品类建议确认失败：{exc}")
    return redirect(url_for("product_library_home"))


def reject_product_library_category_suggestion(deps: ProductLibraryRouteDeps, suggestion_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    try:
        deps.resolve_category_suggestion(
            deps.ensure_db(),
            suggestion_id,
            status="rejected",
        )
        flash("品类建议已忽略。")
    except Exception as exc:
        flash(f"品类建议处理失败：{exc}")
    return redirect(url_for("product_library_home"))


def update_product_library_public_fields_route(deps: ProductLibraryRouteDeps):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    query = str(request.args.get("q") or "").strip()
    view_mode = str(request.args.get("view") or "gallery").strip().lower()
    if view_mode not in {"table", "gallery"}:
        view_mode = "gallery"
    lifecycle_status = str(request.args.get("category") or "").strip().lower()
    if lifecycle_status not in PRODUCT_LIBRARY_LIFECYCLE_LABELS:
        lifecycle_status = ""
    try:
        fields = deps.public_fields_from_form()
        updated_count = deps.update_all_public_fields(
            deps.ensure_db(),
            public_fields=fields,
            user_id=deps.current_user_id(),
        )
        labels = [deps.public_field_labels.get(field, field) for field in fields]
        flash(f"已把客户扫码 PDF 显示应用到 {updated_count} 个产品：{'、'.join(labels)}。")
    except Exception as exc:
        flash(f"批量更新客户扫码 PDF 显示失败：{exc}")
    return redirect(url_for("product_library_home", q=query, view=view_mode, category=lifecycle_status, page=request.args.get("page", "1")))


def download_product_library_qr_pdf(deps: ProductLibraryRouteDeps, product_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    product = deps.get_product(deps.ensure_db(), product_id)
    if product is None or not product.get("is_active"):
        flash("产品不存在，无法生成二维码。")
        return redirect(url_for("product_library_home"))
    public_url = deps.public_pdf_url(product)
    payload = deps.qr_pdf_bytes(product, public_url)
    safe_code = deps.safe_path_component(product.get("keycode"), fallback="product")
    response = send_file(
        io.BytesIO(payload),
        as_attachment=False,
        download_name=f"{safe_code}_产品资料二维码条码.pdf",
        mimetype="application/pdf",
    )
    response.headers["Cache-Control"] = "private, max-age=60"
    return response


def delete_product_library_product_route(deps: ProductLibraryRouteDeps, product_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    query = str(request.args.get("q") or "").strip()
    view_mode = str(request.args.get("view") or "gallery").strip().lower()
    if view_mode not in {"table", "gallery"}:
        view_mode = "gallery"
    lifecycle_status = str(request.args.get("category") or "").strip().lower()
    if lifecycle_status not in PRODUCT_LIBRARY_LIFECYCLE_LABELS:
        lifecycle_status = ""
    try:
        deps.soft_delete_product(deps.ensure_db(), product_id, user_id=deps.current_user_id())
        flash("产品资料已移出当前列表，附件文件仍保留在资料库 runtime 中。")
    except Exception as exc:
        flash(f"产品删除失败：{exc}")
    return redirect(url_for("product_library_home", q=query, view=view_mode, category=lifecycle_status, page=request.args.get("page", "1")))


def delete_product_library_asset_route(deps: ProductLibraryRouteDeps, asset_id: int):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    query = str(request.args.get("q") or "").strip()
    view_mode = str(request.args.get("view") or "gallery").strip().lower()
    if view_mode not in {"table", "gallery"}:
        view_mode = "gallery"
    lifecycle_status = str(request.args.get("category") or "").strip().lower()
    if lifecycle_status not in PRODUCT_LIBRARY_LIFECYCLE_LABELS:
        lifecycle_status = ""
    product_anchor = ""
    try:
        asset = deps.get_asset(deps.ensure_db(), asset_id)
        if asset is None:
            raise ValueError("附件不存在。")
        product_anchor = f"#product-{int(asset.get('product_id') or 0)}"
        asset_path = deps.asset_path(asset)
        deleted_asset = deps.delete_asset(deps.ensure_db(), asset_id, user_id=deps.current_user_id())
        if asset_path is not None and asset_path.exists():
            try:
                asset_path.unlink()
            except OSError:
                pass
        flash(f"附件已删除：{deleted_asset.get('original_name') or asset_id}")
    except Exception as exc:
        flash(f"附件删除失败：{exc}")
    return redirect(f"{url_for('product_library_home', q=query, view=view_mode, category=lifecycle_status, page=request.args.get('page', '1'))}{product_anchor}")


def public_product_library_pdf(deps: ProductLibraryRouteDeps, token: str):
    product = deps.get_product_by_public_token(deps.ensure_db(), token)
    if product is None or not product.get("is_active"):
        return "产品资料 PDF 不存在。", 404
    assets = deps.list_assets(deps.ensure_db(), product_id=int(product["id"]))
    payload = deps.public_pdf_bytes(product, assets)
    safe_code = deps.safe_path_component(product.get("keycode"), fallback="product")
    response = send_file(
        io.BytesIO(payload),
        as_attachment=False,
        download_name=f"{safe_code}_产品资料.pdf",
        mimetype="application/pdf",
    )
    response.headers["Cache-Control"] = "private, max-age=300"
    return response


def import_product_library_products(deps: ProductLibraryRouteDeps):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    started_at = time.time()
    deps.set_audit_context(tool_key=IMPORT_TOOL_KEY, tool_name=IMPORT_TOOL_NAME, source_kind="official_tool")
    batch_token = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    batch_dir = deps.inbox_dir / batch_token
    batch_dir.mkdir(parents=True, exist_ok=True)
    zip_path: Path | None = None
    batch = None
    batch_finished = False
    try:
        workbook_upload = request.files.get("product_workbook")
        zip_upload = request.files.get("asset_zip")
        workbook_name = str(getattr(workbook_upload, "filename", "") or "").strip()
        if not workbook_name:
            raise ValueError("请先上传产品资料 Excel。")
        if Path(workbook_name).suffix.lower() not in deps.workbook_extensions:
            raise ValueError("产品资料需要是 Excel 文件。")
        workbook_safe_name = deps.safe_filename(workbook_name)
        workbook_path = batch_dir / workbook_safe_name
        workbook_upload.save(workbook_path)
        deps.log_saved_upload(workbook_path, field_name="产品资料 Excel", original_name=workbook_name)

        zip_name = str(getattr(zip_upload, "filename", "") or "").strip()
        if zip_name:
            if Path(zip_name).suffix.lower() != ".zip":
                raise ValueError("附件包需要是 zip 文件。")
            zip_safe_name = deps.safe_filename(zip_name)
            zip_path = batch_dir / zip_safe_name
            zip_upload.save(zip_path)
            deps.log_saved_upload(zip_path, field_name="产品资料附件包 ZIP", original_name=zip_name)

        batch = deps.create_import_batch(
            deps.ensure_db(),
            batch_token=batch_token,
            batch_kind="import",
            source_workbook_name=workbook_name,
            source_zip_name=zip_name,
            inbox_relpath=batch_dir.relative_to(deps.inbox_dir).as_posix(),
            status="processing",
            created_by_user_id=deps.current_user_id(),
        )
        summary, log_text = deps.import_from_workbook(workbook_path, zip_path, batch_dir)
        deps.update_import_batch(
            deps.ensure_db(),
            int(batch["id"]),
            status="success" if int(summary.get("errors") or 0) == 0 else "partial",
            summary=summary,
            log_text=log_text,
        )
        batch_finished = True
        deps.record_tool_run_event(
            tool_key=IMPORT_TOOL_KEY,
            tool_name=IMPORT_TOOL_NAME,
            source_kind="official_tool",
            status="success",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=2 if zip_path else 1,
            output_names=[],
            metadata=summary,
        )
        flash(f"导入完成：新增 {summary['created']} 条，更新 {summary['updated']} 条，附件 {summary['assets_added']} 个。")
    except Exception as exc:
        if batch is not None and not batch_finished:
            deps.update_import_batch(
                deps.ensure_db(),
                int(batch["id"]),
                status="failed",
                summary={"error": str(exc)},
                log_text=str(exc),
            )
        deps.record_tool_run_event(
            tool_key=IMPORT_TOOL_KEY,
            tool_name=IMPORT_TOOL_NAME,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=0,
            output_names=[],
            error_message=str(exc),
        )
        flash(f"导入失败：{exc}")
    return redirect(url_for("product_library_home"))


def upload_product_library_inbox(deps: ProductLibraryRouteDeps):
    redirect_response = deps.require_editor()
    if redirect_response is not None:
        return redirect_response
    _csrf_gate(deps)
    started_at = time.time()
    deps.set_audit_context(tool_key=INBOX_TOOL_KEY, tool_name=INBOX_TOOL_NAME, source_kind="official_tool")
    batch_token = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    saved_files: list[str] = []
    try:
        result = deps.save_inbox_files(
            batch_token=batch_token,
            inbox_dir=deps.inbox_dir,
            uploads=request.files.getlist("inbox_files"),
            submitted_relpaths=request.form.getlist("inbox_relpaths"),
            log_saved_upload=deps.log_saved_upload,
            format_storage_bytes=deps.format_storage_bytes,
        )
        saved_files = result.saved_files
        deps.create_import_batch(
            deps.ensure_db(),
            batch_token=batch_token,
            batch_kind="inbox",
            inbox_relpath=result.batch_dir.relative_to(deps.inbox_dir).as_posix(),
            status="stored",
            created_by_user_id=deps.current_user_id(),
            summary=result.summary,
            log_text=result.log_text,
        )
        deps.record_tool_run_event(
            tool_key=INBOX_TOOL_KEY,
            tool_name=INBOX_TOOL_NAME,
            source_kind="official_tool",
            status="success",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=len(saved_files),
            output_names=[],
            metadata=result.summary,
        )
        skipped_note = f"，跳过 {len(result.skipped_files)} 个系统或危险文件" if result.skipped_files else ""
        flash(f"原始资料已保存到导入区，共 {len(saved_files)} 个文件，{result.summary['total_label']}{skipped_note}。")
    except Exception as exc:
        deps.record_tool_run_event(
            tool_key=INBOX_TOOL_KEY,
            tool_name=INBOX_TOOL_NAME,
            source_kind="official_tool",
            status="failed",
            duration_ms=int((time.time() - started_at) * 1000),
            upload_count=len(saved_files),
            output_names=[],
            error_message=str(exc),
        )
        flash(f"原始资料保存失败：{exc}")
    return redirect(url_for("product_library_home"))


def download_product_library_asset(deps: ProductLibraryRouteDeps, asset_id: int):
    asset = deps.get_asset(deps.ensure_db(), asset_id)
    if asset is None:
        flash("附件不存在。")
        return redirect(url_for("product_library_home"))
    asset_path = deps.asset_path(asset)
    if asset_path is None or not asset_path.exists():
        flash("附件文件不存在。")
        return redirect(url_for("product_library_home"))
    return send_file(
        asset_path,
        as_attachment=True,
        download_name=str(asset.get("original_name") or asset_path.name),
        mimetype=str(asset.get("mimetype") or "application/octet-stream"),
    )


def preview_product_library_asset(deps: ProductLibraryRouteDeps, asset_id: int):
    asset = deps.get_asset(deps.ensure_db(), asset_id)
    if asset is None or asset.get("asset_type") != "image":
        return redirect(url_for("product_library_home"))
    asset_path = deps.asset_path(asset)
    if asset_path is None or not asset_path.exists():
        return redirect(url_for("product_library_home"))
    response = send_file(
        asset_path,
        as_attachment=False,
        mimetype=str(asset.get("mimetype") or mimetypes.guess_type(str(asset_path))[0] or "image/png"),
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


def thumbnail_product_library_asset(deps: ProductLibraryRouteDeps, asset_id: int, variant: str):
    normalized_variant = str(variant or "").strip().lower()
    if normalized_variant not in PRODUCT_LIBRARY_THUMBNAIL_SIZES:
        abort(404)
    db_path = deps.ensure_db()
    asset = deps.get_asset(db_path, asset_id)
    if asset is None or asset.get("asset_type") != "image":
        abort(404)
    asset_path = deps.asset_path(asset)
    if asset_path is None or not asset_path.is_file():
        abort(404)
    try:
        thumbnail_path = product_library_thumbnail_path(
            asset_path,
            asset_id,
            normalized_variant,
            cache_dir=db_path.parent / "thumbnails",
        )
    except (OSError, ValueError):
        abort(404)
    response = send_file(
        thumbnail_path,
        as_attachment=False,
        mimetype="image/webp",
        conditional=True,
        max_age=604800,
    )
    response.headers["Cache-Control"] = "private, max-age=604800"
    return response
