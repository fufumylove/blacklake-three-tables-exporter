from __future__ import annotations

"""View-model helpers for the image-first candidate material pool."""

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping

from flask import request, url_for


CANDIDATE_PAGE_SIZE_OPTIONS = (12, 24, 36, 72, 144)
CANDIDATE_PAGE_SIZE = 36
CANDIDATE_STATUS_LABELS = {
    "active": "可匹配",
    "promoted": "已转正式产品",
    "archived": "已归档",
}
CANDIDATE_INDEX_LABELS = {
    "pending": "待索引",
    "processing": "索引中",
    "ready": "索引完成",
    "failed": "索引失败",
}
CANDIDATE_SOURCE_LABELS = {
    "manual": "人工",
    "ai": "AI",
    "import": "导入",
}
# Older imports kept the exact source path, but a few staging roots used a
# descriptive folder name instead of the contact's canonical folder name.
# Keep this presentation-only: candidate_sources is part of the immutable
# import audit snapshot and must not be rewritten just to change its label.
CANDIDATE_SOURCE_CONTACT_ALIASES = {
    "王文昭整理": "王文昭",
    "夏柯杰-包型收集": "夏柯杰",
    "李锟-过往样品合集.xlsx": "李锟",
}
CANDIDATE_GROUPING_LABELS = {
    "single": "单图素材",
    "same_product_multiview": "同款多视图",
    "variant_family": "同系列素材",
}
CANDIDATE_TAG_TYPE_OPTIONS = (
    ("type", "类型"),
    ("style", "风格"),
    ("material", "材质"),
    ("color", "颜色"),
    ("shape", "造型"),
    ("pattern", "图案"),
    ("function", "功能"),
    ("scenario", "场景"),
    ("audience", "人群"),
    ("keywords", "关键词"),
)
CANDIDATE_TAG_TYPE_LABELS = dict(CANDIDATE_TAG_TYPE_OPTIONS)


@dataclass(frozen=True)
class CandidatePoolViewModelDeps:
    ensure_db: Callable[[], Path]
    list_candidates: Callable[..., list[dict[str, object]]]
    get_candidate: Callable[[Path, object], dict[str, object] | None]
    candidate_stats: Callable[[Path], dict[str, int]]
    list_categories: Callable[..., list[dict[str, object]]]
    can_edit: Callable[[], bool]
    csrf_token: Callable[[], str]


def candidate_asset_path(asset_root: Path, asset: Mapping[str, object]) -> Path | None:
    """Resolve a DB asset path without allowing absolute paths or traversal."""

    raw = str(asset.get("stored_relpath") or "").strip().replace("\\", "/")
    if not raw:
        return None
    relative = PurePosixPath(raw)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        return None
    try:
        root = Path(asset_root).resolve(strict=True)
        candidate = root.joinpath(*relative.parts)
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
        file_lstat = candidate.lstat()
        file_stat = resolved.stat()
    except (FileNotFoundError, OSError, RuntimeError, ValueError):
        return None
    if candidate.is_symlink() or not resolved.is_file():
        return None
    if (file_lstat.st_dev, file_lstat.st_ino) != (file_stat.st_dev, file_stat.st_ino):
        return None
    if int(file_stat.st_nlink) != 1:
        return None
    expected_size = asset.get("size_bytes")
    try:
        if expected_size not in (None, "") and int(expected_size) != int(file_stat.st_size):
            return None
    except (TypeError, ValueError):
        return None
    return resolved


def _normalized_filter(value: object, *, limit: int = 240) -> str:
    return " ".join(str(value or "").strip().split())[:limit]


def _category_filter() -> int | None:
    value = request.args.get("category_id", type=int)
    return value if value is not None and value >= 0 else None


def _candidate_page_size() -> int:
    value = request.args.get("page_size", type=int)
    if value in CANDIDATE_PAGE_SIZE_OPTIONS:
        return int(value)
    return CANDIDATE_PAGE_SIZE


def _all_candidates(
    deps: CandidatePoolViewModelDeps,
    db_path: Path,
    *,
    query: str,
    status: str,
    category_id: int | None,
    tag_type: str,
    tag_value: str,
    index_status: str,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    offset = 0
    while True:
        batch = deps.list_candidates(
            db_path,
            query=query,
            status="" if status == "all" else status,
            category_id=category_id,
            tag_type=tag_type,
            tag_value=tag_value,
            index_status=index_status,
            limit=5000,
            offset=offset,
        )
        rows.extend(batch)
        if len(batch) < 5000:
            break
        offset += len(batch)
    return rows


def _source_matches(candidate: Mapping[str, object], needle: str) -> bool:
    if not needle:
        return True
    marker = needle.casefold()
    for source in candidate.get("sources") or []:
        if not isinstance(source, Mapping):
            continue
        source_view = _source_view(source)
        searchable = " ".join(
            [
                str(source.get("source_type") or ""),
                str(source.get("source_ref") or ""),
                str(source.get("original_name") or ""),
                json.dumps(source.get("metadata") or {}, ensure_ascii=False, sort_keys=True),
                str(source_view.get("contact_label") or ""),
                str(source_view.get("display_name") or ""),
                str(source_view.get("path_label") or ""),
            ]
        ).casefold()
        if marker in searchable or marker in searchable.replace("-", " "):
            return True
    return False


def _tag_matches(
    candidate: Mapping[str, object],
    *,
    tag_type: str,
    tag_value: str,
    tag_source: str,
) -> bool:
    if not tag_source:
        return True
    value_marker = " ".join(tag_value.casefold().split())
    for tag in candidate.get("all_tags") or []:
        if not isinstance(tag, Mapping):
            continue
        if not tag.get("effective") or str(tag.get("decision") or "") != "accepted":
            continue
        if tag_source and str(tag.get("source") or "") != tag_source:
            continue
        if tag_type and str(tag.get("tag_type") or "") != tag_type:
            continue
        if value_marker and str(tag.get("normalized_value") or "") != value_marker:
            continue
        return True
    return False


def _confidence_label(value: object) -> str:
    if value is None:
        return "置信度未标注"
    try:
        return f"置信度 {float(value) * 100:.0f}%"
    except (TypeError, ValueError):
        return "置信度未标注"


def _source_path(source: Mapping[str, object]) -> str:
    metadata = source.get("metadata")
    if isinstance(metadata, Mapping):
        path = _normalized_filter(metadata.get("path"), limit=1000)
        if path:
            return path.replace("\\", "/")
    return _normalized_filter(source.get("source_ref"), limit=1000).replace(
        "\\", "/"
    )


def _source_contact_label(source: Mapping[str, object]) -> str:
    metadata = source.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("source_contact", "source_owner", "owner", "contact"):
            label = _normalized_filter(metadata.get(key), limit=120)
            if label:
                return label

    source_path = _source_path(source)
    source_root = source_path.split("/", 1)[0].split("#", 1)[0].strip()
    if source_root.casefold() == "sources":
        original_name = Path(str(source.get("original_name") or "")).name
        source_item_id = ""
        if isinstance(metadata, Mapping):
            source_item_id = _normalized_filter(
                metadata.get("source_item_id"), limit=1000
            )
        if source_item_id.startswith("qqsheet:") or "-sheet-" in original_name:
            return "腾讯文档"
        return "来源待确认"
    if source_root:
        return CANDIDATE_SOURCE_CONTACT_ALIASES.get(source_root, source_root)

    original_name = Path(str(source.get("original_name") or "")).name
    source_type = _normalized_filter(source.get("source_type"), limit=80)
    return original_name or source_type or "来源待确认"


def _source_reference_label(source: Mapping[str, object]) -> str:
    source_path = _source_path(source)
    metadata = source.get("metadata")
    locators: list[str] = []
    if isinstance(metadata, Mapping):
        member = _normalized_filter(metadata.get("member"), limit=1000).replace(
            "\\", "/"
        )
        if member and member not in source_path:
            locators.append(f"对象：{member}")
        source_item_id = _normalized_filter(
            metadata.get("source_item_id"), limit=1000
        )
        if source_item_id.startswith("qqsheet:"):
            parts = source_item_id.split(":", 4)
            if len(parts) >= 4:
                locators.append(f"文档ID：{parts[1]}")
                locators.append(f"工作表：{parts[2]}")
                locators.append(f"单元格：{parts[3]}")
    original_name = Path(str(source.get("original_name") or "")).name
    source_type = _normalized_filter(source.get("source_type"), limit=80)
    reference = source_path or original_name or source_type or "来源资料"
    return "｜".join([reference, *locators])


def _source_view(source: Mapping[str, object]) -> dict[str, object]:
    source_type = _normalized_filter(source.get("source_type"), limit=80)
    contact_label = _source_contact_label(source)
    reference_label = _source_reference_label(source)
    return {
        "source_type": source_type,
        "type_label": source_type or "资料来源",
        "contact_label": contact_label,
        "display_name": f"来源：{contact_label}",
        "path_label": reference_label,
        "reference_label": reference_label,
        "tooltip": f"来源：{contact_label}｜资料记录：{reference_label}",
    }


def _asset_source_view(
    blob_sha256: str,
    *,
    sources: list[dict[str, object]],
    sources_by_sha: Mapping[str, dict[str, object]],
) -> dict[str, object] | None:
    source = sources_by_sha.get(blob_sha256)
    if source is not None:
        return source
    if len(sources) == 1:
        return sources[0]
    return None


def _tag_view(tag: Mapping[str, object], candidate_id: str) -> dict[str, object]:
    tag_type = str(tag.get("tag_type") or "")
    tag_value = str(tag.get("tag_value") or "")
    source = str(tag.get("source") or "")
    return {
        "id": int(tag.get("id") or 0),
        "tag_type": tag_type,
        "type_label": CANDIDATE_TAG_TYPE_LABELS.get(tag_type, tag_type or "标签"),
        "tag_value": tag_value,
        "source": source,
        "source_label": CANDIDATE_SOURCE_LABELS.get(source, source or "未知"),
        "confidence": tag.get("confidence"),
        "confidence_label": _confidence_label(tag.get("confidence")),
        "decision": str(tag.get("decision") or "accepted"),
        "effective": bool(tag.get("effective", True)),
        "is_locked": bool(tag.get("is_locked")),
        "evidence": list(tag.get("evidence") or []),
        "decision_route": url_for(
            "candidate_pool_tag_decision", candidate_id=candidate_id
        ),
        "revision_route": (
            url_for(
                "candidate_pool_revise_tag",
                candidate_id=candidate_id,
                tag_id=int(tag.get("id") or 0),
            )
            if source == "manual" and int(tag.get("id") or 0) > 0
            else ""
        ),
    }


def candidate_view(candidate: Mapping[str, object], *, detail: bool = False) -> dict[str, object]:
    candidate_id = str(candidate.get("id") or "")
    sources: list[dict[str, object]] = []
    sources_by_sha: dict[str, dict[str, object]] = {}
    for raw_source in candidate.get("sources") or []:
        if not isinstance(raw_source, Mapping):
            continue
        source = _source_view(raw_source)
        sources.append(source)
        metadata = raw_source.get("metadata")
        if not isinstance(metadata, Mapping):
            continue
        sha256 = str(metadata.get("sha256") or "").strip().lower()
        if len(sha256) == 64:
            sources_by_sha.setdefault(sha256, source)

    assets: list[dict[str, object]] = []
    for asset in candidate.get("assets") or []:
        if not isinstance(asset, Mapping):
            continue
        asset_id = int(asset.get("id") or 0)
        mimetype = str(asset.get("mimetype") or "")
        blob_sha256 = str(asset.get("blob_sha256") or "").strip().lower()
        source = _asset_source_view(
            blob_sha256,
            sources=sources,
            sources_by_sha=sources_by_sha,
        )
        assets.append(
            {
                "id": asset_id,
                "original_name": Path(str(asset.get("original_name") or "")).name,
                "mimetype": mimetype,
                "source": source,
                "preview_route": url_for(
                    "candidate_pool_asset_preview",
                    candidate_id=candidate_id,
                    asset_id=asset_id,
                ),
                "thumbnail_route": url_for(
                    "candidate_pool_asset_thumbnail",
                    candidate_id=candidate_id,
                    asset_id=asset_id,
                    variant="gallery",
                ),
            }
        )
    tags = [
        _tag_view(tag, candidate_id)
        for tag in candidate.get("tags") or []
        if isinstance(tag, Mapping)
    ]
    all_tags = [
        _tag_view(tag, candidate_id)
        for tag in candidate.get("all_tags") or []
        if isinstance(tag, Mapping)
    ]
    category_source = str(candidate.get("category_source") or "")
    index_status = str((candidate.get("search_profile") or {}).get("index_status") or candidate.get("index_status") or "pending")
    candidate_status = str(candidate.get("status") or "active")
    has_product_links = bool(candidate.get("product_links"))
    return {
        "candidate_id": candidate_id,
        "category_id": candidate.get("category_id"),
        "category_name": str(candidate.get("category_name") or ""),
        "category_source": category_source,
        "category_source_label": CANDIDATE_SOURCE_LABELS.get(category_source, "未分类"),
        "category_confidence_label": _confidence_label(candidate.get("category_confidence")),
        "category_evidence": list(candidate.get("category_evidence") or []),
        "grouping_label": CANDIDATE_GROUPING_LABELS.get(
            str(candidate.get("grouping_kind") or "single"), "候选素材"
        ),
        "status": candidate_status,
        "status_label": CANDIDATE_STATUS_LABELS.get(
            candidate_status, "候选素材"
        ),
        "has_product_links": has_product_links,
        "can_archive": candidate_status == "active" and not has_product_links,
        "can_restore": candidate_status == "archived" and not has_product_links,
        "can_create_product": candidate_status == "active" and not has_product_links,
        "index_status": index_status,
        "index_label": CANDIDATE_INDEX_LABELS.get(index_status, "待索引"),
        "updated_at": candidate.get("updated_at"),
        "assets": assets,
        "primary_asset": assets[0] if assets else None,
        "primary_source": (
            assets[0].get("source") if assets else (sources[0] if sources else None)
        ),
        "tags": tags if detail else tags[:12],
        "all_tags": all_tags,
        "sources": sources,
        "detail_route": url_for(
            "candidate_pool_detail",
            candidate_id=candidate_id,
            **_filter_query_values(),
        ),
        "category_route": url_for(
            "candidate_pool_set_category", candidate_id=candidate_id
        ),
        "tag_decision_route": url_for(
            "candidate_pool_tag_decision", candidate_id=candidate_id
        ),
        "archive_route": url_for(
            "candidate_pool_archive", candidate_id=candidate_id
        ),
        "create_product_route": url_for(
            "candidate_pool_create_product", candidate_id=candidate_id
        ),
    }


def _filter_query_values(*, page: int | None = None) -> dict[str, object]:
    values: dict[str, object] = {}
    for key in (
        "q",
        "status",
        "category_id",
        "tag_type",
        "tag_value",
        "tag_source",
        "source",
        "index_status",
    ):
        value = request.args.get(key)
        if value not in (None, ""):
            values[key] = value
    if page is not None:
        values["page"] = page
    elif request.args.get("page"):
        values["page"] = request.args.get("page")
    values["page_size"] = _candidate_page_size()
    return values


def build_candidate_pool_view_model(
    deps: CandidatePoolViewModelDeps,
    *,
    detail_candidate_id: object | None = None,
) -> dict[str, object]:
    db_path = deps.ensure_db()
    csrf_token = str(deps.csrf_token() or "")
    if not csrf_token:
        raise RuntimeError("候选素材页面 CSRF token 未配置。")
    query = _normalized_filter(request.args.get("q"))
    status = str(request.args.get("status") or "active").strip().lower()
    if status not in {"all", *CANDIDATE_STATUS_LABELS}:
        status = "active"
    category_id = _category_filter()
    tag_type = str(request.args.get("tag_type") or "").strip().lower()
    if tag_type not in CANDIDATE_TAG_TYPE_LABELS:
        tag_type = ""
    tag_value = _normalized_filter(request.args.get("tag_value"))
    tag_source = str(request.args.get("tag_source") or "").strip().lower()
    if tag_source not in CANDIDATE_SOURCE_LABELS:
        tag_source = ""
    source_filter = _normalized_filter(request.args.get("source"))
    index_status = str(request.args.get("index_status") or "").strip().lower()
    if index_status not in CANDIDATE_INDEX_LABELS:
        index_status = ""

    summaries = _all_candidates(
        deps,
        db_path,
        query=query,
        status=status,
        category_id=category_id,
        tag_type=tag_type,
        tag_value=tag_value,
        index_status=index_status,
    )
    detail_cache: dict[str, dict[str, object]] = {}
    if source_filter or tag_source:
        filtered: list[dict[str, object]] = []
        for summary in summaries:
            candidate_id = str(summary.get("id") or "")
            detail = deps.get_candidate(db_path, candidate_id)
            if detail is None:
                continue
            detail_cache[candidate_id] = detail
            if not _source_matches(detail, source_filter):
                continue
            if not _tag_matches(
                detail,
                tag_type=tag_type,
                tag_value=tag_value,
                tag_source=tag_source,
            ):
                continue
            filtered.append(summary)
        summaries = filtered

    filtered_total = len(summaries)
    page_size = _candidate_page_size()
    page_count = max(1, (filtered_total + page_size - 1) // page_size)
    requested_page = request.args.get("page", type=int) or 1
    page = min(max(requested_page, 1), page_count)
    page_rows = summaries[(page - 1) * page_size : page * page_size]
    candidate_views: list[dict[str, object]] = []
    for summary in page_rows:
        candidate_id = str(summary.get("id") or "")
        detail = detail_cache.get(candidate_id) or deps.get_candidate(db_path, candidate_id)
        if detail is not None:
            candidate_views.append(candidate_view(detail))

    detail_view = None
    if detail_candidate_id not in (None, ""):
        detail = deps.get_candidate(db_path, detail_candidate_id)
        if detail is not None:
            detail_view = candidate_view(detail, detail=True)

    category_query_value: object = "" if category_id is None else category_id
    route_values = {
        "q": query,
        "status": status,
        "category_id": category_query_value,
        "tag_type": tag_type,
        "tag_value": tag_value,
        "tag_source": tag_source,
        "source": source_filter,
        "index_status": index_status,
        "page_size": page_size,
    }
    filter_query_values = {
        key: value
        for key, value in route_values.items()
        if key != "page_size" and value not in (None, "")
    }
    return {
        "query": query,
        "status": status,
        "status_labels": CANDIDATE_STATUS_LABELS,
        "category_id": category_id,
        "tag_type": tag_type,
        "tag_value": tag_value,
        "tag_source": tag_source,
        "source_filter": source_filter,
        "index_status": index_status,
        "index_labels": CANDIDATE_INDEX_LABELS,
        "source_labels": CANDIDATE_SOURCE_LABELS,
        "tag_type_options": CANDIDATE_TAG_TYPE_OPTIONS,
        "categories": deps.list_categories(db_path),
        "candidates": candidate_views,
        "detail": detail_view,
        "stats": deps.candidate_stats(db_path),
        "can_edit": deps.can_edit(),
        "csrf_token": csrf_token,
        "filtered_total": filtered_total,
        "page": page,
        "page_size": page_size,
        "page_size_options": CANDIDATE_PAGE_SIZE_OPTIONS,
        "filter_query_values": filter_query_values,
        "page_count": page_count,
        "page_start": ((page - 1) * page_size + 1) if filtered_total else 0,
        "page_end": min(page * page_size, filtered_total),
        "previous_page_route": (
            url_for("candidate_pool_home", **route_values, page=page - 1)
            if page > 1
            else ""
        ),
        "next_page_route": (
            url_for("candidate_pool_home", **route_values, page=page + 1)
            if page < page_count
            else ""
        ),
        "page_links": [
            {
                "page": target_page,
                "route": url_for(
                    "candidate_pool_home", **route_values, page=target_page
                ),
                "current": target_page == page,
            }
            for target_page in range(
                max(1, page - 2), min(page_count, page + 2) + 1
            )
        ],
        "reset_route": url_for("candidate_pool_home", page_size=page_size),
        "product_library_route": url_for("product_library_home"),
    }
