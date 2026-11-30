"""View-model, PDF, and file helpers for the product library."""

from __future__ import annotations

import io
import mimetypes
import re
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from flask import request, url_for
from openpyxl import Workbook
from werkzeug.routing import BuildError


PRODUCT_LIBRARY_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
PRODUCT_LIBRARY_CAD_EXTENSIONS = {".dwg", ".dxf", ".ai", ".eps", ".cdr", ".pdf"}
PRODUCT_LIBRARY_ASSET_FILTER_OPTIONS = (
    ("has_model", "有 3D 文件"), ("no_model", "无 3D 文件"),
    ("has_image", "有图片"), ("no_image", "无图片"),
)


def product_library_asset_filters():
    allowed = {key for key, _label in PRODUCT_LIBRARY_ASSET_FILTER_OPTIONS}
    return list(dict.fromkeys(value for value in request.args.getlist("asset_filter") if value in allowed))


PRODUCT_LIBRARY_MODEL_EXTENSIONS = {".stp", ".step", ".stl", ".obj", ".fbx", ".glb", ".gltf", ".3dm", ".skp", ".igs", ".iges", ".3ds", ".zip"}
PRODUCT_LIBRARY_WORKBOOK_EXTENSIONS = {".xlsx", ".xlsm", ".xls"}
PRODUCT_LIBRARY_MODEL_ACCEPT = ",".join(sorted(PRODUCT_LIBRARY_MODEL_EXTENSIONS))
PRODUCT_LIBRARY_PAGE_SIZE = 48
PRODUCT_LIBRARY_TEMPLATE_HEADERS = ["keycode", "产品阶段", "产品品类", "产品条码", "中文品名", "英文品名", "材质", "售价", "图片文件名", "3D图文件名"]
PRODUCT_LIBRARY_LIFECYCLE_OPTIONS = [
    {"key": "sampling", "label": "打样中"},
    {"key": "shipped", "label": "已出货"},
]
PRODUCT_LIBRARY_LIFECYCLE_LABELS = {
    "candidate": "历史候选（只读）",
    **{str(item["key"]): str(item["label"]) for item in PRODUCT_LIBRARY_LIFECYCLE_OPTIONS},
}
PRODUCT_LIBRARY_PUBLIC_FIELD_OPTIONS = [
    {"key": "keycode", "label": "keycode"},
    {"key": "barcode", "label": "条码"},
    {"key": "name_zh", "label": "中文名"},
    {"key": "name_en", "label": "英文名"},
    {"key": "image", "label": "图片"},
    {"key": "material", "label": "材质"},
    {"key": "price", "label": "售价"},
    {"key": "stp_files", "label": "3D图文件名"},
]
PRODUCT_LIBRARY_DEFAULT_PUBLIC_FIELDS = ["keycode", "name_zh", "name_en", "image", "material", "price"]
PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS = {
    str(item["key"]): str(item["label"]) for item in PRODUCT_LIBRARY_PUBLIC_FIELD_OPTIONS
}


@dataclass(frozen=True)
class ProductLibraryRuntimeDeps:
    asset_dir: Path
    ensure_db: Callable[[], Path]
    add_asset: Callable[..., dict[str, object]]
    current_user_id: Callable[[], int | None]
    log_saved_upload: Callable[..., None]


@dataclass(frozen=True)
class ProductLibraryPdfDeps:
    company_name: str
    asset_path: Callable[[dict[str, object]], Path | None]


@dataclass(frozen=True)
class ProductLibraryViewModelDeps:
    ensure_db: Callable[[], Path]
    list_products: Callable[..., list[dict[str, object]]]
    assets_by_product: Callable[[], dict[int, list[dict[str, object]]]]
    product_stats: Callable[..., dict[str, object]]
    can_edit: Callable[[], bool]
    list_import_batches: Callable[..., list[dict[str, object]]]
    public_pdf_url: Callable[[dict[str, object]], str]
    max_upload_mb: int
    list_categories: Callable[..., list[dict[str, object]]] = lambda *_args, **_kwargs: []
    list_category_suggestions: Callable[..., list[dict[str, object]]] = lambda *_args, **_kwargs: []


def _optional_url_for(endpoint: str, **values: object) -> str:
    try:
        return url_for(endpoint, **values)
    except BuildError:
        return ""


def _safe_upload_name(name: str) -> str:
    cleaned = re.sub(r"[\\/]+", "_", name).strip()
    return cleaned or "file"


def product_library_xlsx_bytes(headers: list[str], rows: list[list[object]]) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "产品资料"
    worksheet.append(headers)
    for row in rows:
        worksheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def product_library_public_fields_from_form(default: list[str] | None = None) -> list[str]:
    allowed = set(PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS)
    if "public_fields_present" not in request.form:
        return list(default or PRODUCT_LIBRARY_DEFAULT_PUBLIC_FIELDS)
    fields = [str(field or "").strip() for field in request.form.getlist("public_fields")]
    fields = [field for field in fields if field in allowed]
    return fields or list(default or PRODUCT_LIBRARY_DEFAULT_PUBLIC_FIELDS)


def product_library_public_field_options(selected: object = None) -> list[dict[str, object]]:
    selected_fields = selected if isinstance(selected, list) else []
    selected_set = {str(field or "").strip() for field in selected_fields}
    if not selected_set:
        selected_set = set(PRODUCT_LIBRARY_DEFAULT_PUBLIC_FIELDS)
    return [
        {
            **option,
            "checked": str(option["key"]) in selected_set,
        }
        for option in PRODUCT_LIBRARY_PUBLIC_FIELD_OPTIONS
    ]


def product_library_public_field_keys(product: dict[str, object]) -> list[str]:
    allowed = set(PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS)
    fields = [
        str(field or "").strip()
        for field in (product.get("public_fields") if isinstance(product.get("public_fields"), list) else [])
    ]
    fields = [field for field in fields if field in allowed]
    return fields or list(PRODUCT_LIBRARY_DEFAULT_PUBLIC_FIELDS)


def product_library_public_pdf_path(product: dict[str, object]) -> str:
    token = str(product.get("public_token") or "").strip()
    return url_for("public_product_library_pdf", token=token) if token else ""


def product_library_public_pdf_url(product: dict[str, object], external_url_for: Callable[..., str]) -> str:
    token = str(product.get("public_token") or "").strip()
    if not token:
        return ""
    return external_url_for("public_product_library_pdf", token=token)


def _product_library_pdf_font_name() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    font_name = "STSong-Light"
    try:
        pdfmetrics.registerFont(UnicodeCIDFont(font_name))
        return font_name
    except Exception:
        return "Helvetica"


def _product_library_wrap_text(text: object, max_chars: int = 34) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return [""]
    lines: list[str] = []
    for paragraph in raw.splitlines() or [raw]:
        current = ""
        for char in paragraph:
            current += char
            if len(current) >= max_chars:
                lines.append(current)
                current = ""
        if current:
            lines.append(current)
    return lines or [""]


def _product_library_first_image_path(assets: list[dict[str, object]], deps: ProductLibraryPdfDeps) -> Path | None:
    for asset in assets:
        if asset.get("asset_type") != "image":
            continue
        asset_path = deps.asset_path(asset)
        if asset_path is not None and asset_path.exists():
            return asset_path
    return None


def _product_library_stp_asset_names(assets: list[dict[str, object]]) -> list[str]:
    names = []
    for asset in assets:
        if str(asset.get("asset_type") or "") in {"stp", "cad", "model3d"}:
            names.append(str(asset.get("original_name") or "").strip())
    return [name for name in names if name]


def _product_library_draw_image(pdf, image_path: Path, x: float, y: float, width: float, height: float) -> None:
    from reportlab.lib import colors
    from reportlab.lib.utils import ImageReader

    try:
        image = ImageReader(str(image_path))
        image_width, image_height = image.getSize()
        scale = min(width / max(image_width, 1), height / max(image_height, 1))
        draw_width = image_width * scale
        draw_height = image_height * scale
        pdf.drawImage(
            image,
            x + (width - draw_width) / 2,
            y + (height - draw_height) / 2,
            draw_width,
            draw_height,
            preserveAspectRatio=True,
            mask="auto",
        )
    except Exception:
        pdf.setFillColor(colors.HexColor("#6b7280"))
        pdf.drawCentredString(x + width / 2, y + height / 2, "图片无法预览")
        pdf.setFillColor(colors.black)


def _product_library_draw_qr(pdf, value: str, x: float, y: float, size: float) -> None:
    from reportlab.graphics import renderPDF
    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing

    qr = QrCodeWidget(value)
    bounds = qr.getBounds()
    qr_width = max(bounds[2] - bounds[0], 1)
    qr_height = max(bounds[3] - bounds[1], 1)
    drawing = Drawing(size, size, transform=[size / qr_width, 0, 0, size / qr_height, 0, 0])
    drawing.add(qr)
    renderPDF.draw(drawing, pdf, x, y)


def _product_library_barcode_value(product: dict[str, object]) -> str:
    barcode = str(product.get("barcode") or "").strip()
    if barcode:
        return barcode
    return str(product.get("keycode") or "").strip()


def _product_library_code128_value(value: str) -> str:
    return "".join(char for char in str(value or "").strip() if 32 <= ord(char) <= 126)


def _product_library_draw_code128(pdf, value: str, x: float, y: float, width: float, height: float) -> bool:
    from reportlab.graphics.barcode import code128
    from reportlab.lib import colors
    from reportlab.lib.units import mm

    code_value = _product_library_code128_value(value)
    if not code_value:
        return False
    try:
        barcode = code128.Code128(code_value, barHeight=height, barWidth=0.35 * mm, humanReadable=False)
        barcode_width = max(float(barcode.width), 1.0)
        scale_x = min(1.0, width / barcode_width)
        draw_width = barcode_width * scale_x
        pdf.saveState()
        pdf.translate(x + (width - draw_width) / 2, y)
        pdf.scale(scale_x, 1)
        barcode.drawOn(pdf, 0, 0)
        pdf.restoreState()
        return True
    except Exception:
        pdf.setFillColor(colors.HexColor("#ef4444"))
        pdf.drawCentredString(x + width / 2, y + height / 2, "条码生成失败")
        pdf.setFillColor(colors.black)
        return False


def product_library_public_pdf_bytes(
    product: dict[str, object],
    assets: list[dict[str, object]],
    deps: ProductLibraryPdfDeps,
) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as pdf_canvas

    buffer = io.BytesIO()
    pdf = pdf_canvas.Canvas(buffer, pagesize=A4)
    font_name = _product_library_pdf_font_name()
    page_width, page_height = A4
    margin = 18 * mm
    right_x = page_width - margin
    keycode = str(product.get("keycode") or "")
    public_fields = set(product_library_public_field_keys(product))
    image_path = _product_library_first_image_path(assets, deps) if "image" in public_fields else None
    stp_names = _product_library_stp_asset_names(assets)

    pdf.setTitle(f"{keycode} 产品资料")
    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.setFont(font_name, 20)
    pdf.drawString(margin, page_height - margin, "产品资料")
    pdf.setFont("Helvetica", 9)
    pdf.setFillColor(colors.HexColor("#6b7280"))
    pdf.drawRightString(right_x, page_height - margin + 4, keycode)
    pdf.setStrokeColor(colors.HexColor("#d1d5db"))
    pdf.line(margin, page_height - margin - 8, right_x, page_height - margin - 8)

    top_y = page_height - margin - 24
    image_box_width = 72 * mm
    image_box_height = 72 * mm
    text_width_chars = 32 if image_path else 56
    if image_path:
        image_x = right_x - image_box_width
        image_y = top_y - image_box_height
        pdf.setStrokeColor(colors.HexColor("#e5e7eb"))
        pdf.setFillColor(colors.HexColor("#f9fafb"))
        pdf.roundRect(image_x, image_y, image_box_width, image_box_height, 5, stroke=1, fill=1)
        _product_library_draw_image(pdf, image_path, image_x + 5 * mm, image_y + 5 * mm, image_box_width - 10 * mm, image_box_height - 10 * mm)

    field_values = {
        "keycode": keycode,
        "barcode": str(product.get("barcode") or ""),
        "name_zh": str(product.get("name_zh") or ""),
        "name_en": str(product.get("name_en") or ""),
        "material": str(product.get("material") or ""),
        "price": str(product.get("price") or ""),
        "stp_files": "\n".join(stp_names),
    }
    rows = [
        (PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS[key], field_values.get(key, ""))
        for key in PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS
        if key in public_fields and key != "image"
    ]
    if not rows:
        rows = [("keycode", keycode)]

    y = top_y
    for label, value in rows:
        if y < margin + 34 * mm:
            pdf.showPage()
            y = page_height - margin
            pdf.setFillColor(colors.HexColor("#111827"))
        pdf.setFont(font_name, 10)
        pdf.setFillColor(colors.HexColor("#6b7280"))
        pdf.drawString(margin, y, label)
        y -= 6 * mm
        pdf.setFont(font_name, 12)
        pdf.setFillColor(colors.HexColor("#111827"))
        for line in _product_library_wrap_text(value or "未填写", text_width_chars):
            pdf.drawString(margin, y, line)
            y -= 6 * mm
        y -= 3 * mm

    pdf.setFont(font_name, 8)
    pdf.setFillColor(colors.HexColor("#9ca3af"))
    pdf.drawString(margin, 12 * mm, f"{deps.company_name} · {time.strftime('%Y-%m-%d')}")
    pdf.save()
    return buffer.getvalue()


def product_library_qr_pdf_bytes(product: dict[str, object], public_url: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as pdf_canvas

    buffer = io.BytesIO()
    pdf = pdf_canvas.Canvas(buffer, pagesize=A4)
    font_name = _product_library_pdf_font_name()
    page_width, page_height = A4
    margin = 24 * mm
    keycode = str(product.get("keycode") or "")
    barcode_value = _product_library_barcode_value(product)
    code128_value = _product_library_code128_value(barcode_value)
    selected_labels = [
        PRODUCT_LIBRARY_PUBLIC_FIELD_LABELS.get(field, field)
        for field in product_library_public_field_keys(product)
    ]

    pdf.setTitle(f"{keycode} 产品资料二维码条码")
    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.setFont(font_name, 22)
    pdf.drawCentredString(page_width / 2, page_height - margin, "产品资料二维码 / 条码")
    pdf.setFont(font_name, 13)
    pdf.drawCentredString(page_width / 2, page_height - margin - 12 * mm, f"ITEM NO.: {keycode}")

    qr_size = 76 * mm
    qr_x = (page_width - qr_size) / 2
    qr_y = page_height / 2 - qr_size / 2 + 28 * mm
    _product_library_draw_qr(pdf, public_url, qr_x, qr_y, qr_size)

    pdf.setFont(font_name, 12)
    pdf.drawCentredString(page_width / 2, qr_y - 10 * mm, "扫码查看客户版 PDF")

    barcode_width = 118 * mm
    barcode_height = 22 * mm
    barcode_x = (page_width - barcode_width) / 2
    barcode_y = qr_y - 46 * mm
    pdf.setStrokeColor(colors.HexColor("#d1d5db"))
    pdf.setFillColor(colors.HexColor("#ffffff"))
    pdf.roundRect(barcode_x - 8 * mm, barcode_y - 9 * mm, barcode_width + 16 * mm, barcode_height + 23 * mm, 5, stroke=1, fill=1)
    pdf.setFillColor(colors.HexColor("#6b7280"))
    pdf.setFont(font_name, 9)
    pdf.drawCentredString(page_width / 2, barcode_y + barcode_height + 5 * mm, "产品条码")
    if _product_library_draw_code128(pdf, barcode_value, barcode_x, barcode_y, barcode_width, barcode_height):
        pdf.setFillColor(colors.HexColor("#111827"))
        pdf.setFont("Helvetica", 10)
        pdf.drawCentredString(page_width / 2, barcode_y - 5 * mm, code128_value)
    else:
        pdf.setFillColor(colors.HexColor("#6b7280"))
        pdf.setFont(font_name, 10)
        pdf.drawCentredString(page_width / 2, barcode_y + 6 * mm, barcode_value or "未填写条码")

    pdf.setFont(font_name, 9)
    pdf.setFillColor(colors.HexColor("#6b7280"))
    pdf.drawCentredString(page_width / 2, barcode_y - 17 * mm, f"公开字段：{'、'.join(selected_labels)}")
    pdf.setFont("Helvetica", 7)
    for index, line in enumerate(_product_library_wrap_text(public_url, 82)[:2]):
        pdf.drawCentredString(page_width / 2, margin + (8 - index * 4) * mm, line)
    pdf.save()
    return buffer.getvalue()


def product_library_safe_filename(filename: object, *, fallback: str = "file") -> str:
    raw = str(filename or "").replace("\\", "/").strip()
    name = Path(raw).name
    cleaned = _safe_upload_name(name)
    return cleaned or fallback


def product_library_safe_path_component(value: object, *, fallback: str = "item") -> str:
    raw = str(value or "").replace("\x00", "").strip()
    cleaned = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", raw)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" .")
    if cleaned in {"", ".", ".."}:
        cleaned = fallback
    return cleaned[:160]


def product_library_allowed_asset_suffix(asset_type: str, suffix: str) -> bool:
    normalized = str(suffix or "").strip().lower()
    if asset_type == "image":
        return normalized in PRODUCT_LIBRARY_IMAGE_EXTENSIONS
    if asset_type == "cad":
        return normalized in PRODUCT_LIBRARY_CAD_EXTENSIONS
    if asset_type == "model3d":
        return normalized in PRODUCT_LIBRARY_MODEL_EXTENSIONS
    if asset_type == "stp":
        return normalized in PRODUCT_LIBRARY_MODEL_EXTENSIONS
    return False


def product_library_asset_type_label(asset_type: object) -> str:
    return {
        "image": "图片",
        "cad": "3D图",
        "model3d": "3D图",
        "stp": "3D图",
    }.get(str(asset_type or ""), "附件")


def product_library_asset_relpath(product_id: int, asset_type: str, original_name: str) -> str:
    safe_name = product_library_safe_filename(original_name)
    stem = Path(safe_name).stem or "asset"
    suffix = Path(safe_name).suffix
    token = secrets.token_hex(6)
    return f"{int(product_id)}/{asset_type}/{token}_{stem}{suffix}"


def product_library_store_asset_file(
    *,
    product_id: int,
    asset_type: str,
    original_name: str,
    deps: ProductLibraryRuntimeDeps,
    source_path: Path | None = None,
    file_bytes: bytes | None = None,
) -> dict[str, object]:
    suffix = Path(original_name).suffix.lower()
    if not product_library_allowed_asset_suffix(asset_type, suffix):
        raise ValueError(f"{original_name} 不是支持的{product_library_asset_type_label(asset_type)}文件。")

    relpath = product_library_asset_relpath(product_id, asset_type, original_name)
    target_path = deps.asset_dir / relpath
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path is not None:
        shutil.copy2(source_path, target_path)
    else:
        target_path.write_bytes(file_bytes or b"")

    mimetype = mimetypes.guess_type(str(target_path))[0] or "application/octet-stream"
    return deps.add_asset(
        deps.ensure_db(),
        product_id=product_id,
        asset_type=asset_type,
        original_name=original_name,
        stored_relpath=relpath,
        mimetype=mimetype,
        size_bytes=target_path.stat().st_size,
        uploaded_by_user_id=deps.current_user_id(),
    )


def product_library_save_upload_as_asset(
    product_id: int,
    upload,
    asset_type: str,
    label: str,
    deps: ProductLibraryRuntimeDeps,
) -> dict[str, object] | None:
    filename = str(getattr(upload, "filename", "") or "").strip()
    if not filename:
        return None
    original_name = product_library_safe_filename(filename)
    suffix = Path(original_name).suffix.lower()
    if not product_library_allowed_asset_suffix(asset_type, suffix):
        raise ValueError(f"{label} 不是支持的文件类型。")
    with tempfile.TemporaryDirectory(prefix="product_library_asset_") as tmpdir:
        temp_path = Path(tmpdir) / original_name
        upload.save(temp_path)
        deps.log_saved_upload(temp_path, field_name=label, original_name=filename)
        return product_library_store_asset_file(
            product_id=product_id,
            asset_type=asset_type,
            original_name=original_name,
            source_path=temp_path,
            deps=deps,
        )


def product_library_asset_path(asset: dict[str, object], asset_dir: Path) -> Path | None:
    relpath = str(asset.get("stored_relpath") or "").strip()
    if not relpath:
        return None
    asset_path = (asset_dir / relpath).resolve()
    try:
        asset_path.relative_to(asset_dir.resolve())
    except Exception:
        return None
    return asset_path


def product_library_assets_by_product(
    ensure_db: Callable[[], Path],
    list_assets: Callable[..., list[dict[str, object]]],
) -> dict[int, list[dict[str, object]]]:
    grouped: dict[int, list[dict[str, object]]] = {}
    for asset in list_assets(ensure_db()):
        grouped.setdefault(int(asset["product_id"]), []).append(asset)
    return grouped


def product_library_product_view(
    product: dict[str, object],
    assets: list[dict[str, object]],
    *,
    query: str = "",
    view_mode: str = "gallery",
    lifecycle_status: str = "",
    category_id: int | None = None,
    index_status: str = "",
    page: int = 1,
    public_pdf_url: Callable[[dict[str, object]], str],
) -> dict[str, object]:
    typed_assets = []
    for asset in assets:
        typed_assets.append(
            {
                **asset,
                "type_label": product_library_asset_type_label(asset.get("asset_type")),
                "download_route": url_for("download_product_library_asset", asset_id=asset["id"]),
                "delete_route": url_for(
                    "delete_product_library_asset_route",
                    asset_id=asset["id"],
                    q=query,
                    view=view_mode,
                    category=lifecycle_status,
                    category_id=category_id or "",
                    index_status=index_status,
                    page=page,
                ),
                "preview_route": url_for("preview_product_library_asset", asset_id=asset["id"]) if asset.get("asset_type") == "image" else "",
                "thumbnail_table_route": url_for("thumbnail_product_library_asset", asset_id=asset["id"], variant="table") if asset.get("asset_type") == "image" else "",
                "thumbnail_gallery_route": url_for("thumbnail_product_library_asset", asset_id=asset["id"], variant="gallery") if asset.get("asset_type") == "image" else "",
            }
        )
    image_assets = [asset for asset in typed_assets if asset.get("asset_type") == "image"]
    first_image = image_assets[0] if image_assets else None
    product_status = str(product.get("lifecycle_status") or "sampling")
    return {
        **product,
        "lifecycle_label": PRODUCT_LIBRARY_LIFECYCLE_LABELS.get(product_status, "打样中"),
        "assets": typed_assets,
        "image_assets": image_assets,
        "first_image": first_image,
        "public_field_options": product_library_public_field_options(product.get("public_fields")),
        "public_pdf_route": product_library_public_pdf_path(product),
        "public_pdf_url": public_pdf_url(product),
        "qr_pdf_route": url_for("download_product_library_qr_pdf", product_id=product["id"]),
        "editor_route": url_for(
            "product_library_product_editor",
            product_id=product["id"],
            q=query,
            view=view_mode,
            category=lifecycle_status,
            category_id=category_id or "",
            index_status=index_status,
            page=page,
        ),
    }


def build_product_library_view_model(deps: ProductLibraryViewModelDeps) -> dict[str, object]:
    db_path = deps.ensure_db()
    query = str(request.args.get("q") or "").strip()
    view_mode = str(request.args.get("view") or "gallery").strip().lower()
    if view_mode not in {"table", "gallery"}:
        view_mode = "gallery"
    lifecycle_status = str(request.args.get("category") or "").strip().lower()
    if lifecycle_status not in PRODUCT_LIBRARY_LIFECYCLE_LABELS:
        lifecycle_status = ""
    requested_category_id = request.args.get("category_id", type=int)
    category_id = requested_category_id if requested_category_id is not None and requested_category_id >= 0 else None
    category_query_value: object = "" if category_id is None else category_id
    index_status = str(request.args.get("index_status") or "").strip().lower()
    if index_status not in {"pending", "processing", "ready", "failed"}:
        index_status = ""
    asset_filters = product_library_asset_filters()
    stats = deps.product_stats(db_path)
    filtered_total = len(
        deps.list_products(
            db_path,
            query=query,
            lifecycle_status=lifecycle_status,
            category_id=category_id,
            index_status=index_status,
            asset_filters=asset_filters,
            limit=None,
        )
    )
    page_count = max(1, (filtered_total + PRODUCT_LIBRARY_PAGE_SIZE - 1) // PRODUCT_LIBRARY_PAGE_SIZE)
    requested_page = request.args.get("page", type=int) or 1
    page = min(max(requested_page, 1), page_count)
    products = deps.list_products(
        db_path,
        query=query,
        lifecycle_status=lifecycle_status,
        category_id=category_id,
        index_status=index_status,
        asset_filters=asset_filters,
        limit=PRODUCT_LIBRARY_PAGE_SIZE,
        offset=(page - 1) * PRODUCT_LIBRARY_PAGE_SIZE,
    )
    assets_by_product = deps.assets_by_product()
    product_views = [
        product_library_product_view(
            product,
            assets_by_product.get(int(product["id"]), []),
            query=query,
            view_mode=view_mode,
            lifecycle_status=lifecycle_status,
            category_id=category_id,
            index_status=index_status,
            page=page,
            public_pdf_url=deps.public_pdf_url,
        )
        for product in products
    ]
    return {
        "query": query,
        "view_mode": view_mode,
        "lifecycle_status": lifecycle_status,
        "lifecycle_options": PRODUCT_LIBRARY_LIFECYCLE_OPTIONS,
        "categories": deps.list_categories(db_path),
        "category_suggestions": deps.list_category_suggestions(db_path, status="pending", limit=100),
        "category_id": category_id,
        "index_status": index_status,
        "asset_filters": asset_filters,
        "asset_filter_options": PRODUCT_LIBRARY_ASSET_FILTER_OPTIONS,
        "products": product_views,
        "stats": stats,
        "filtered_total": filtered_total,
        "page": page,
        "page_count": page_count,
        "page_size": PRODUCT_LIBRARY_PAGE_SIZE,
        "page_start": ((page - 1) * PRODUCT_LIBRARY_PAGE_SIZE + 1) if filtered_total else 0,
        "page_end": min(page * PRODUCT_LIBRARY_PAGE_SIZE, filtered_total),
        "previous_page_route": url_for("product_library_home", q=query, view=view_mode, category=lifecycle_status, category_id=category_query_value, index_status=index_status, asset_filter=asset_filters, page=page - 1) if page > 1 else "",
        "next_page_route": url_for("product_library_home", q=query, view=view_mode, category=lifecycle_status, category_id=category_query_value, index_status=index_status, asset_filter=asset_filters, page=page + 1) if page < page_count else "",
        "page_links": [
            {
                "page": target_page,
                "route": url_for("product_library_home", q=query, view=view_mode, category=lifecycle_status, category_id=category_query_value, index_status=index_status, asset_filter=asset_filters, page=target_page),
                "current": target_page == page,
            }
            for target_page in range(max(1, page - 2), min(page_count, page + 2) + 1)
        ],
        "can_edit": deps.can_edit(),
        "template_route": url_for("download_product_library_template"),
        "export_route": url_for("export_product_library_data", q=query, category=lifecycle_status, category_id=category_query_value, index_status=index_status, asset_filter=asset_filters),
        "create_route": url_for("create_product_library_product_route", q=query, view=view_mode, category=lifecycle_status, category_id=category_query_value, index_status=index_status, asset_filter=asset_filters, page=page),
        "bulk_public_fields_route": url_for("update_product_library_public_fields_route", q=query, view=view_mode, category=lifecycle_status, category_id=category_query_value, index_status=index_status, asset_filter=asset_filters, page=page),
        "category_create_route": _optional_url_for("create_product_library_category_route"),
        "import_route": url_for("import_product_library_products"),
        "inbox_route": url_for("upload_product_library_inbox"),
        "model_accept": PRODUCT_LIBRARY_MODEL_ACCEPT,
        "recent_batches": deps.list_import_batches(db_path, limit=10),
        "max_upload_mb": deps.max_upload_mb,
        "public_field_options": product_library_public_field_options(PRODUCT_LIBRARY_DEFAULT_PUBLIC_FIELDS),
    }
