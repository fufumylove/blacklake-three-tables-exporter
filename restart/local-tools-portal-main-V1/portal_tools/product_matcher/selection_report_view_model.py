from __future__ import annotations

"""View-model helpers for private trend selection report pages."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Sequence

from flask import request, url_for

from portal_tools.product_library.candidate_store import get_candidate_items_by_ids
from portal_tools.product_library.candidate_view_model import candidate_view
from portal_tools.product_library.view_model import PRODUCT_LIBRARY_LIFECYCLE_LABELS
from product_library_store import get_products_by_ids, list_assets_by_product_ids

from .selection_report_store import (
    SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
    SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
    load_selection_report,
    scan_selection_reports,
)


@dataclass(frozen=True)
class SelectionReportViewModelDeps:
    report_root: Callable[[], Path]
    product_db_path: Callable[[], Path]
    get_candidates: Callable[
        [Path, Sequence[object]], dict[str, dict[str, object]]
    ] = get_candidate_items_by_ids
    get_products: Callable[
        [Path, Sequence[object]], dict[int, dict[str, object]]
    ] = get_products_by_ids
    list_product_assets: Callable[
        [Path, Sequence[object]], dict[int, list[dict[str, object]]]
    ] = list_assets_by_product_ids


def _pages_label(pages: object) -> str:
    values = [int(value) for value in pages or []]
    return "、".join(str(value) for value in values) + "页" if values else "未标页码"


def _candidate_source_labels(candidate: Mapping[str, object]) -> list[str]:
    """Return compact, private source locators for a report card.

    Candidate sources intentionally remain locators rather than product names or
    supplier claims.  The database stores only relative references, and this
    projection keeps that provenance visible without exposing an absolute path.
    """

    labels: list[str] = []
    for raw_source in candidate.get("sources") or []:
        if not isinstance(raw_source, Mapping):
            continue
        reference = str(raw_source.get("source_ref") or "").strip()
        original_name = Path(str(raw_source.get("original_name") or "")).name
        if reference:
            source_path, marker, member = reference.partition("#")
            try:
                path_parts = PurePosixPath(source_path).parts
                path_label = " · ".join(part for part in path_parts if part not in {".", ".."})
            except (TypeError, ValueError):
                path_label = ""
            label = path_label or original_name
            if marker and member:
                label = f"{label} · {member}"
        else:
            label = original_name or "来源资料"
        if label and label not in labels:
            labels.append(label)
    return labels[:3]


def _report_summary(report: Mapping[str, object]) -> dict[str, object]:
    items = list(report.get("items") or [])
    schema_version = int(report.get("schema_version") or 1)
    matcher_provenance = (
        dict(report.get("matcher_provenance") or {})
        if schema_version == SELECTION_REPORT_MATCHER_SCHEMA_VERSION
        and isinstance(report.get("matcher_provenance"), Mapping)
        else {}
    )
    manual_provenance = (
        dict(report.get("manual_review_provenance") or {})
        if schema_version == SELECTION_REPORT_MANUAL_SCHEMA_VERSION
        and isinstance(report.get("manual_review_provenance"), Mapping)
        else {}
    )
    provenance = matcher_provenance or manual_provenance
    eligible_totals = (
        dict(provenance.get("eligible_totals") or {})
        if isinstance(provenance.get("eligible_totals"), Mapping)
        else {}
    )
    eligible_total = int(eligible_totals.get("total") or 0)
    product_total = sum(
        1 for item in items if item.get("entity_kind") == "product"
    )
    candidate_total = (
        sum(1 for item in items if item.get("entity_kind") == "candidate_item")
        if schema_version >= 2
        else len(items)
    )
    return {
        "report_id": str(report.get("report_id") or ""),
        "title": str(report.get("title") or ""),
        "subtitle": str(report.get("subtitle") or ""),
        "summary": str(report.get("summary") or ""),
        "created_at": str(report.get("created_at") or ""),
        "source_name": str((report.get("source_document") or {}).get("name") or ""),
        "item_total": len(items),
        "schema_version": schema_version,
        "is_mixed": schema_version >= 2,
        "is_matcher_report": schema_version == SELECTION_REPORT_MATCHER_SCHEMA_VERSION,
        "is_manual_review_report": schema_version == SELECTION_REPORT_MANUAL_SCHEMA_VERSION,
        "matcher_provenance": matcher_provenance,
        "manual_review_provenance": manual_provenance,
        "eligible_totals": eligible_totals,
        "eligible_total": eligible_total,
        "eligible_total_label": f"{eligible_total:,}",
        "match_total": int(matcher_provenance.get("match_total") or 0),
        "manual_image_totals": dict(manual_provenance.get("image_totals") or {}),
        "product_total": product_total,
        "candidate_total": candidate_total,
        "priority_a_total": sum(1 for item in items if item.get("priority") == "A"),
        "priority_b_total": sum(1 for item in items if item.get("priority") == "B"),
        "priority_c_total": sum(1 for item in items if item.get("priority") == "C"),
        "detail_route": url_for(
            "product_matcher_selection_report_detail",
            report_id=str(report.get("report_id") or ""),
        ),
    }


def _match_ref_view(item: Mapping[str, object]) -> dict[str, object] | None:
    raw = item.get("match_ref")
    if not isinstance(raw, Mapping):
        return None
    result: dict[str, object] = {"rank": int(raw.get("rank") or 0)}
    for field in (
        "score",
        "semantic_score",
        "attribute_score",
        "category_score",
        "lexical_score",
    ):
        value = float(raw.get(field) or 0)
        result[field] = value
        result[f"{field}_percent"] = int(round(value * 100))
    return result


def _review_ref_view(item: Mapping[str, object]) -> dict[str, object] | None:
    raw = item.get("review_ref")
    if not isinstance(raw, Mapping):
        return None
    return {
        "ledger_record_sha256": str(raw.get("ledger_record_sha256") or ""),
        "eligible_image_total": int(raw.get("eligible_image_total") or 0),
        "reviewed_image_total": int(raw.get("reviewed_image_total") or 0),
        "unreadable_image_total": int(raw.get("unreadable_image_total") or 0),
        "missing_image_total": int(raw.get("missing_image_total") or 0),
        "coverage_status": str(raw.get("coverage_status") or ""),
    }


def _trend_analysis_view(report: Mapping[str, object]) -> dict[str, object]:
    source_document = report.get("source_document") or {}
    signals = report.get("confirmed_signals") or {}
    confidence = signals.get("confidence")
    confidence_percent = None
    if confidence is not None:
        confidence_percent = int(round(float(confidence) * 100))
    evidence = [
        dict(row)
        for row in signals.get("evidence") or []
        if isinstance(row, Mapping)
    ]
    evidence_pages = {
        int(row["page"])
        for row in evidence
        if row.get("page") is not None
    }
    return {
        "source_name": str(source_document.get("name") or "趋势文件"),
        "page_count": int(source_document.get("page_count") or 0),
        "summary": str(signals.get("summary") or ""),
        "confidence_percent": confidence_percent,
        "confidence_label": (
            f"{confidence_percent}%" if confidence_percent is not None else "未提供"
        ),
        "evidence": evidence,
        "evidence_total": len(evidence),
        "evidence_page_total": len(evidence_pages),
    }


def build_selection_report_list_view_model(
    deps: SelectionReportViewModelDeps,
) -> dict[str, object]:
    scanned = scan_selection_reports(deps.report_root())
    reports = [
        _report_summary(report)
        for report in scanned["reports"]
        if isinstance(report, Mapping)
    ]
    return {
        "mode": "list",
        "reports": reports,
        "is_mixed": any(bool(report.get("is_mixed")) for report in reports),
        "invalid_report_total": len(scanned["errors"]),
        "product_library_route": url_for("product_library_home"),
        "candidate_pool_route": url_for("candidate_pool_home"),
    }


def _candidate_report_view(
    item: Mapping[str, object],
    candidate: Mapping[str, object] | None,
    *,
    mixed_schema: bool = False,
) -> dict[str, object]:
    candidate_id = str(
        item.get("entity_id") if mixed_schema else item.get("candidate_id") or ""
    )
    candidate_payload = candidate_view(candidate) if candidate is not None else None
    if mixed_schema and str((candidate_payload or {}).get("status") or "") != "active":
        candidate_payload = None
    category_name = (
        str(candidate_payload.get("category_name") or "")
        if candidate_payload is not None
        else ""
    ) or str(item.get("category_hint") or "") or "待分类"
    effective_tags = []
    if candidate_payload is not None:
        effective_tags = [
            str(tag.get("tag_value") or "")
            for tag in candidate_payload.get("tags") or []
            if str(tag.get("tag_value") or "")
        ][:6]
    return {
        "entity_kind": "candidate_item",
        "entity_id": candidate_id,
        "entity_key": f"candidate_item:{candidate_id}",
        "entity_type_label": "候选素材",
        "candidate_id": candidate_id,
        "position": str(item.get("position") or ""),
        "priority": str(item.get("priority") or "B"),
        "display_label": str(item.get("display_label") or "候选素材"),
        "category_name": category_name,
        "evidence_pages": list(item.get("evidence_pages") or []),
        "evidence_pages_label": _pages_label(item.get("evidence_pages")),
        "trend_keys": list(item.get("trend_keys") or []),
        "report_tags": list(item.get("tags") or []),
        "candidate_tags": effective_tags,
        "source_labels": _candidate_source_labels(candidate) if candidate is not None else [],
        "reasons": list(item.get("reasons") or []),
        "differences": list(item.get("differences") or []),
        "match_ref": _match_ref_view(item),
        "review_ref": _review_ref_view(item),
        "available": candidate_payload is not None,
        "status": str(candidate_payload.get("status") or "") if candidate_payload else "missing",
        "status_label": (
            str(candidate_payload.get("status_label") or "候选素材")
            if candidate_payload
            else "素材暂不可用"
        ),
        "primary_asset": candidate_payload.get("primary_asset") if candidate_payload else None,
        "candidate_route": (
            url_for("candidate_pool_detail", candidate_id=candidate_id)
            if candidate_payload
            else ""
        ),
        "detail_route": (
            url_for("candidate_pool_detail", candidate_id=candidate_id)
            if candidate_payload
            else ""
        ),
        "keycode": "",
        "name_zh": "",
        "name_en": "",
        "material": "",
        "lifecycle_label": "",
    }


def _product_report_view(
    item: Mapping[str, object],
    product: Mapping[str, object] | None,
    assets: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    product_id = int(str(item.get("entity_id") or "0"))
    lifecycle_status = str((product or {}).get("lifecycle_status") or "")
    available = bool(
        product
        and product.get("is_active")
        and lifecycle_status in {"sampling", "shipped"}
    )
    live_product = product if available else {}
    assets = assets if available else []
    image_asset = next(
        (
            asset
            for asset in assets
            if str(asset.get("asset_type") or "") == "image"
            and int(asset.get("id") or 0) > 0
        ),
        None,
    )
    primary_asset = None
    if image_asset is not None:
        asset_id = int(image_asset["id"])
        primary_asset = {
            "id": asset_id,
            "thumbnail_route": url_for(
                "thumbnail_product_library_asset",
                asset_id=asset_id,
                variant="gallery",
            ),
            "preview_route": url_for(
                "preview_product_library_asset", asset_id=asset_id
            ),
        }
    keycode = str(live_product.get("keycode") or "")
    name_zh = str(live_product.get("name_zh") or "")
    name_en = str(live_product.get("name_en") or "")
    live_label = name_zh or name_en or keycode
    detail_route = (
        url_for(
            "product_library_home",
            q=keycode,
            view="gallery",
        )
        if available and keycode
        else ""
    )
    return {
        "entity_kind": "product",
        "entity_id": str(product_id),
        "entity_key": f"product:{product_id}",
        "entity_type_label": "正式产品",
        "candidate_id": "",
        "position": str(item.get("position") or ""),
        "priority": str(item.get("priority") or "B"),
        "display_label": live_label or str(item.get("display_label") or "正式产品"),
        "report_display_label": str(item.get("display_label") or ""),
        "category_name": (
            str(live_product.get("category_name") or "")
            or str(item.get("category_hint") or "")
            or "待分类"
        ),
        "evidence_pages": list(item.get("evidence_pages") or []),
        "evidence_pages_label": _pages_label(item.get("evidence_pages")),
        "trend_keys": list(item.get("trend_keys") or []),
        "report_tags": list(item.get("tags") or []),
        "candidate_tags": [],
        "source_labels": ["正式产品资料库"] if available else [],
        "reasons": list(item.get("reasons") or []),
        "differences": list(item.get("differences") or []),
        "match_ref": _match_ref_view(item),
        "review_ref": _review_ref_view(item),
        "available": available,
        "status": lifecycle_status if available else "missing",
        "status_label": (
            PRODUCT_LIBRARY_LIFECYCLE_LABELS.get(lifecycle_status, "正式产品")
            if available
            else "产品暂不可用"
        ),
        "lifecycle_label": (
            PRODUCT_LIBRARY_LIFECYCLE_LABELS.get(lifecycle_status, "")
            if available
            else ""
        ),
        "primary_asset": primary_asset,
        "candidate_route": "",
        "detail_route": detail_route,
        "keycode": keycode if available else "",
        "name_zh": name_zh if available else "",
        "name_en": name_en if available else "",
        "material": str(live_product.get("material") or ""),
    }


def _comparison_group_view(
    group: Mapping[str, object],
    *,
    report_id: str,
    schema_version: int,
    item_by_reference: Mapping[str, Mapping[str, object]],
    visible_references: set[str],
) -> dict[str, object] | None:
    references = (
        group.get("item_positions")
        if schema_version >= 2
        else group.get("candidate_ids")
    ) or []
    items = [
        dict(item_by_reference[reference.casefold()])
        for reference in (str(value) for value in references)
        if reference.casefold() in item_by_reference
        and reference.casefold() in visible_references
    ]
    if not items:
        return None
    comparison_id = str(group.get("comparison_id") or "")
    return {
        "comparison_id": comparison_id,
        "title": str(group.get("title") or "趋势素材对照"),
        "summary": str(group.get("summary") or ""),
        "pages": list(group.get("pages") or []),
        "pages_label": _pages_label(group.get("pages")),
        "trend_keys": list(group.get("trend_keys") or []),
        "reference_route": url_for(
            "product_matcher_selection_report_reference",
            report_id=report_id,
            reference_id=comparison_id,
        ),
        "items": items,
        "candidates": items,
    }


def build_selection_report_detail_view_model(
    deps: SelectionReportViewModelDeps,
    report_id: object,
) -> dict[str, object] | None:
    report = load_selection_report(deps.report_root(), report_id)
    if report is None:
        return None
    schema_version = int(report.get("schema_version") or 1)
    priority = str(request.args.get("priority") or "all").strip().upper()
    allowed_priorities = (
        {"ALL", "A", "B", "C"}
        if schema_version == SELECTION_REPORT_MANUAL_SCHEMA_VERSION
        else {"ALL", "A", "B"}
    )
    if priority not in allowed_priorities:
        priority = "ALL"
    category = " ".join(str(request.args.get("category") or "all").strip().split())
    trend = " ".join(str(request.args.get("trend") or "all").strip().split())
    source = str(request.args.get("source") or "all").strip().lower()
    if schema_version < 2 or source not in {"all", "product", "candidate_item"}:
        source = "all"
    product_db_path = deps.product_db_path()
    report_items = [
        item for item in report.get("items") or [] if isinstance(item, Mapping)
    ]
    product_ids: list[int] = []
    candidate_ids: list[str] = []
    seen_product_ids: set[int] = set()
    seen_candidate_ids: set[str] = set()
    for item in report_items:
        if schema_version >= 2 and item.get("entity_kind") == "product":
            product_id = int(str(item.get("entity_id") or "0"))
            if product_id not in seen_product_ids:
                seen_product_ids.add(product_id)
                product_ids.append(product_id)
            continue
        candidate_id = str(
            item.get("entity_id")
            if schema_version >= 2
            else item.get("candidate_id") or ""
        )
        if candidate_id not in seen_candidate_ids:
            seen_candidate_ids.add(candidate_id)
            candidate_ids.append(candidate_id)

    # Projection budget is independent of report size: one candidate batch,
    # one product batch and one available-product asset batch at most.
    candidates = (
        deps.get_candidates(product_db_path, candidate_ids) if candidate_ids else {}
    )
    products = deps.get_products(product_db_path, product_ids) if product_ids else {}
    available_product_ids = [
        product_id
        for product_id in product_ids
        if products.get(product_id)
        and products[product_id].get("is_active")
        and str(products[product_id].get("lifecycle_status") or "")
        in {"sampling", "shipped"}
    ]
    product_assets = (
        deps.list_product_assets(product_db_path, available_product_ids)
        if available_product_ids
        else {}
    )
    all_items = []
    for item in report_items:
        if schema_version >= 2 and item.get("entity_kind") == "product":
            product_id = int(str(item.get("entity_id") or "0"))
            all_items.append(
                _product_report_view(
                    item,
                    products.get(product_id),
                    product_assets.get(product_id, []),
                )
            )
        else:
            candidate_id = str(
                item.get("entity_id")
                if schema_version >= 2
                else item.get("candidate_id") or ""
            )
            all_items.append(
                _candidate_report_view(
                    item,
                    candidates.get(candidate_id),
                    mixed_schema=schema_version >= 2,
                )
            )
    categories = sorted({str(item["category_name"]) for item in all_items})
    trend_options = list(report.get("trend_filters") or [])
    filtered_items = [
        item
        for item in all_items
        if (priority == "ALL" or item["priority"] == priority)
        and (category == "all" or item["category_name"] == category)
        and (trend == "all" or trend in item["trend_keys"])
        and (source == "all" or item["entity_kind"] == source)
    ]
    if schema_version >= 2:
        item_by_reference = {
            str(item["position"]).casefold(): item for item in all_items
        }
        visible_references = {
            str(item["position"]).casefold() for item in filtered_items
        }
    else:
        item_by_reference = {
            str(item["candidate_id"]).casefold(): item for item in all_items
        }
        visible_references = {
            str(item["candidate_id"]).casefold() for item in filtered_items
        }
    comparison_groups = []
    for group in report.get("comparison_groups") or []:
        if not isinstance(group, Mapping):
            continue
        view = _comparison_group_view(
            group,
            report_id=str(report["report_id"]),
            schema_version=schema_version,
            item_by_reference=item_by_reference,
            visible_references=visible_references,
        )
        if view is not None:
            comparison_groups.append(view)
    signals = report.get("confirmed_signals") or {}
    summary = _report_summary(report)
    summary.update(
        {
            "mode": "detail",
            "report": report,
            "signals": signals,
            "trend_analysis": _trend_analysis_view(report),
            "items": filtered_items,
            "comparison_groups": comparison_groups,
            "all_item_total": len(all_items),
            "filtered_total": len(filtered_items),
            "missing_total": sum(1 for item in all_items if not item["available"]),
            "product_total": sum(
                1 for item in all_items if item["entity_kind"] == "product"
            ),
            "candidate_total": sum(
                1 for item in all_items if item["entity_kind"] == "candidate_item"
            ),
            "categories": categories,
            "trend_options": trend_options,
            "priority": priority,
            "category": category,
            "trend": trend,
            "source": source,
            "list_route": url_for("product_matcher_selection_reports"),
            "product_library_route": url_for("product_library_home"),
            "candidate_pool_route": url_for("candidate_pool_home"),
            "reset_route": url_for(
                "product_matcher_selection_report_detail",
                report_id=str(report["report_id"]),
            ),
        }
    )
    return summary
