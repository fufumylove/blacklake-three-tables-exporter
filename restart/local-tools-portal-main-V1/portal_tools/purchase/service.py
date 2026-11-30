from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import shutil
from typing import Callable

from flask import session, url_for

from processors import (
    SUPPLIER_MAP_HEADERS,
    load_supplier_map_rows,
    load_supplier_address_rows,
    preview_inbound_no,
    save_supplier_address_rows,
    save_supplier_map_rows,
    supplier_address_book_stats,
    supplier_map_stats,
    supplier_short_conflicts,
)


@dataclass(frozen=True)
class PurchaseInboundRuntimeDeps:
    state_dir: Path
    supplier_map_path: Path
    supplier_map_seed_path: Path
    supplier_address_book_path: Path
    inbound_template_path: Path
    inbound_template_seed_path: Path
    detail_template_path: Path
    detail_template_seed_path: Path
    doc_template_path: Path
    doc_template_seed_path: Path
    ensure_seeded_runtime_file: Callable[[Path, Path], Path | None]


@dataclass(frozen=True)
class PurchaseInboundViewModelDeps:
    runtime: PurchaseInboundRuntimeDeps


def ensure_purchase_supplier_map_path(deps: PurchaseInboundRuntimeDeps) -> Path:
    deps.state_dir.mkdir(parents=True, exist_ok=True)
    if deps.supplier_map_path.exists():
        return deps.supplier_map_path

    if deps.supplier_map_seed_path.exists():
        shutil.copy2(deps.supplier_map_seed_path, deps.supplier_map_path)
    else:
        save_supplier_map_rows(deps.supplier_map_path, [])
    return deps.supplier_map_path


def ensure_purchase_supplier_address_book_path(deps: PurchaseInboundRuntimeDeps) -> Path:
    deps.state_dir.mkdir(parents=True, exist_ok=True)
    if deps.supplier_address_book_path.exists():
        return deps.supplier_address_book_path
    save_supplier_address_rows(deps.supplier_address_book_path, [])
    return deps.supplier_address_book_path


def ensure_purchase_inbound_template_path(deps: PurchaseInboundRuntimeDeps) -> Path | None:
    deps.state_dir.mkdir(parents=True, exist_ok=True)
    if deps.inbound_template_path.exists():
        return deps.inbound_template_path

    if deps.inbound_template_seed_path.exists():
        shutil.copy2(deps.inbound_template_seed_path, deps.inbound_template_path)
        return deps.inbound_template_path

    return None


def ensure_purchase_detail_template_path(deps: PurchaseInboundRuntimeDeps) -> Path | None:
    return deps.ensure_seeded_runtime_file(deps.detail_template_path, deps.detail_template_seed_path)


def ensure_purchase_doc_template_path(deps: PurchaseInboundRuntimeDeps) -> Path | None:
    return deps.ensure_seeded_runtime_file(deps.doc_template_path, deps.doc_template_seed_path)


def purchase_booking_code_hint() -> str:
    booking_code = str(session.get("purchase_inbound_booking_code_hint") or "").strip()
    return booking_code or "MMDD"


def load_purchase_supplier_rows(deps: PurchaseInboundRuntimeDeps) -> list[dict[str, str]]:
    return load_supplier_map_rows(ensure_purchase_supplier_map_path(deps))


def save_purchase_supplier_rows(deps: PurchaseInboundRuntimeDeps, rows: list[dict[str, str]]) -> None:
    save_supplier_map_rows(deps.supplier_map_path, rows)


def load_purchase_supplier_address_rows(deps: PurchaseInboundRuntimeDeps):
    return load_supplier_address_rows(ensure_purchase_supplier_address_book_path(deps))


def purchase_supplier_short_conflict_messages(rows: list[dict[str, str]]) -> list[str]:
    messages: list[str] = []
    for supplier_short, supplier_names in supplier_short_conflicts(rows):
        supplier_preview = "、".join(supplier_names)
        messages.append(
            f"供应商简称“{supplier_short}”已被多个供应商使用：{supplier_preview}。请改成唯一简称后再保存。"
        )
    return messages


def purchase_supplier_form_rows(
    rows: list[dict[str, str]],
    booking_code: str,
    extra_blank_rows: int = 6,
) -> list[dict[str, str]]:
    form_rows: list[dict[str, str]] = []
    for row in rows:
        supplier_name = str(row.get("供应商全称") or "").strip()
        supplier_short = str(row.get("供应商简称") or "").strip()
        form_rows.append(
            {
                "供应商全称": supplier_name,
                "供应商简称": supplier_short,
                "预览进仓编号": preview_inbound_no(booking_code, supplier_short),
            }
        )

    for _ in range(extra_blank_rows):
        form_rows.append(
            {
                "供应商全称": "",
                "供应商简称": "",
                "预览进仓编号": "",
            }
        )

    return form_rows


def build_purchase_supplier_map_view_model(deps: PurchaseInboundViewModelDeps) -> dict[str, object]:
    rows = load_purchase_supplier_rows(deps.runtime)
    booking_code = purchase_booking_code_hint()
    return {
        "rows": purchase_supplier_form_rows(rows, booking_code),
        "stats": supplier_map_stats(rows),
        "conflict_messages": purchase_supplier_short_conflict_messages(rows),
        "booking_code_hint": booking_code,
        "headers": SUPPLIER_MAP_HEADERS,
        "download_route": url_for("download_purchase_supplier_map"),
        "generate_route": url_for("tool_page", tool_id="purchase_inbound"),
    }


def build_purchase_supplier_address_view_model(deps: PurchaseInboundViewModelDeps) -> dict[str, object]:
    book_path = ensure_purchase_supplier_address_book_path(deps.runtime)
    rows = load_supplier_address_rows(book_path)
    updated_at = ""
    if book_path.exists():
        updated_at = datetime.fromtimestamp(book_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    return {
        "stats": supplier_address_book_stats(rows),
        "updated_at": updated_at,
        "download_route": url_for("download_purchase_supplier_address_book"),
        "update_route": url_for("update_purchase_supplier_address_book"),
    }


def build_purchase_inbound_view_model(deps: PurchaseInboundViewModelDeps) -> dict[str, object]:
    rows = load_purchase_supplier_rows(deps.runtime)
    stats = supplier_map_stats(rows)
    detail_template_ready = ensure_purchase_detail_template_path(deps.runtime) is not None
    doc_template_ready = ensure_purchase_doc_template_path(deps.runtime) is not None
    return {
        "supplier_stats": stats,
        "supplier_map_route": url_for("tool_page", tool_id="purchase_supplier_map"),
        "supplier_download_route": url_for("download_purchase_supplier_map"),
        "booking_code_hint": purchase_booking_code_hint(),
        "dispatch_route": url_for("run_purchase_dispatch"),
        "detail_template_ready": detail_template_ready,
        "doc_template_ready": doc_template_ready,
    }
