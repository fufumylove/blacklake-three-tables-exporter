from __future__ import annotations

import hmac
import io
import ipaddress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from flask import Flask, jsonify, request, send_file
from PIL import Image, UnidentifiedImageError

from portal_tools.product_library.candidate_view_model import candidate_asset_path

from .ai import has_substantive_trend_signals, normalize_trend_signals
from .documents import TrendDocumentError
from .service import ProductMatcherService, ProductMatcherServiceError, ProductMatcherWorker
from .store import confirm_case, get_candidate_item


PRODUCT_MATCHER_ENDPOINTS = {
    "product_matcher_status",
    "create_product_matcher_case",
    "get_product_matcher_case",
    "confirm_product_matcher_case",
    "list_product_matcher_matches",
    "get_product_matcher_product",
    "get_product_matcher_thumbnail",
    "get_product_matcher_candidate",
    "get_product_matcher_candidate_thumbnail",
}


@dataclass(frozen=True)
class ProductMatcherRouteDeps:
    service: ProductMatcherService
    worker: ProductMatcherWorker
    token: str
    allow_insecure_localhost: bool
    get_product: Callable[..., dict[str, object] | None]
    get_asset: Callable[..., dict[str, object] | None]
    list_assets: Callable[..., list[dict[str, object]]]
    asset_path: Callable[[dict[str, object]], Path | None]


def _json_error(message: object, status: int):
    return jsonify({"ok": False, "error": str(message or "请求失败。")}), status


def _secure_machine_response(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    vary = {
        item.strip()
        for item in str(response.headers.get("Vary") or "").split(",")
        if item.strip()
    }
    vary.add("Authorization")
    response.headers["Vary"] = ", ".join(sorted(vary))
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _is_loopback() -> bool:
    try:
        return ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


def _authorize(deps: ProductMatcherRouteDeps):
    configured = deps.token.strip()
    if len(configured) < 32:
        return _json_error("产品匹配机器令牌未配置或长度不足。", 503)
    if not request.is_secure and not (deps.allow_insecure_localhost and _is_loopback()):
        return _json_error("产品匹配接口只允许 HTTPS；本机 HTTP 必须显式开启。", 403)
    header = str(request.headers.get("Authorization") or "")
    if not header.startswith("Bearer "):
        return _json_error("未提供机器令牌。", 401)
    supplied = header[7:].strip()
    if not hmac.compare_digest(supplied, configured):
        return _json_error("机器令牌无效。", 401)
    return None


def _require_case(deps: ProductMatcherRouteDeps, case_id: str):
    case = deps.service.get_case(case_id)
    if case is None:
        return None, _json_error("趋势任务不存在。", 404)
    return case, None


def _public_case(case: dict[str, Any]) -> dict[str, Any]:
    return {
        key: case.get(key)
        for key in (
            "id",
            "original_name",
            "sha256",
            "size_bytes",
            "mimetype",
            "status",
            "page_count",
            "signals",
            "confirmed_signals",
            "warnings",
            "error_message",
            "vision_model",
            "embedding_model",
            "index_version",
            "created_at",
            "updated_at",
        )
    }


def register_product_matcher_routes(app: Flask, deps: ProductMatcherRouteDeps) -> None:
    @app.after_request
    def secure_product_matcher_response(response):
        if request.endpoint in PRODUCT_MATCHER_ENDPOINTS or request.path.startswith(
            "/api/product-matcher/"
        ):
            return _secure_machine_response(response)
        return response

    app.add_url_rule(
        "/api/product-matcher/status",
        endpoint="product_matcher_status",
        view_func=lambda: product_matcher_status(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/product-matcher/cases",
        endpoint="create_product_matcher_case",
        view_func=lambda: create_product_matcher_case(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/api/product-matcher/cases/<case_id>",
        endpoint="get_product_matcher_case",
        view_func=lambda case_id: get_product_matcher_case(deps, case_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/product-matcher/cases/<case_id>/confirm",
        endpoint="confirm_product_matcher_case",
        view_func=lambda case_id: confirm_product_matcher_case(deps, case_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/api/product-matcher/cases/<case_id>/matches",
        endpoint="list_product_matcher_matches",
        view_func=lambda case_id: list_product_matcher_matches(deps, case_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/product-matcher/products/<int:product_id>",
        endpoint="get_product_matcher_product",
        view_func=lambda product_id: get_product_matcher_product(deps, product_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/product-matcher/assets/<int:asset_id>/thumbnail",
        endpoint="get_product_matcher_thumbnail",
        view_func=lambda asset_id: get_product_matcher_thumbnail(deps, asset_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/product-matcher/candidates/<uuid:candidate_id>",
        endpoint="get_product_matcher_candidate",
        view_func=lambda candidate_id: get_product_matcher_candidate(deps, str(candidate_id)),
        methods=["GET"],
    )
    app.add_url_rule(
        "/api/product-matcher/candidates/<uuid:candidate_id>/assets/<int:asset_id>/thumbnail",
        endpoint="get_product_matcher_candidate_thumbnail",
        view_func=lambda candidate_id, asset_id: get_product_matcher_candidate_thumbnail(
            deps,
            str(candidate_id),
            asset_id,
        ),
        methods=["GET"],
    )


def product_matcher_status(deps: ProductMatcherRouteDeps):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    return jsonify({"ok": True, **deps.service.status(), "worker": deps.worker.health()})


def create_product_matcher_case(deps: ProductMatcherRouteDeps):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    upload = request.files.get("file")
    if upload is None or not str(upload.filename or "").strip():
        return _json_error("请用 multipart/form-data 的 file 字段上传趋势附件。", 400)
    try:
        case = deps.service.create_case_from_upload(
            filename=str(upload.filename),
            stream=upload.stream,
            mimetype=str(upload.mimetype or ""),
        )
    except (TrendDocumentError, ProductMatcherServiceError) as exc:
        return _json_error(exc, 400 if isinstance(exc, TrendDocumentError) else 503)
    deps.worker.wake()
    return jsonify({"ok": True, "case": _public_case(case)}), 202


def get_product_matcher_case(deps: ProductMatcherRouteDeps, case_id: str):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    case, error = _require_case(deps, case_id)
    if error is not None:
        return error
    return jsonify({"ok": True, "case": _public_case(case)})


def confirm_product_matcher_case(deps: ProductMatcherRouteDeps, case_id: str):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    case, error = _require_case(deps, case_id)
    if error is not None:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("signals"), dict):
        return _json_error("请求体必须包含确认后的 signals 对象。", 400)
    try:
        confirmed = normalize_trend_signals(payload["signals"])
        if not has_substantive_trend_signals(confirmed):
            return _json_error("确认后的趋势信号至少需要摘要或一项正向趋势条件。", 400)
        case = confirm_case(deps.service.matcher_db_path, case_id=case_id, signals=confirmed)
    except ValueError as exc:
        return _json_error(exc, 409)
    deps.worker.wake()
    return jsonify({"ok": True, "case": _public_case(case)}), 202


def list_product_matcher_matches(deps: ProductMatcherRouteDeps, case_id: str):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    case, error = _require_case(deps, case_id)
    if error is not None:
        return error
    limit = min(max(request.args.get("limit", default=30, type=int) or 30, 1), 200)
    offset = max(request.args.get("offset", default=0, type=int) or 0, 0)
    matches, total = deps.service.get_matches(case_id, limit=limit, offset=offset)
    return jsonify(
        {
            "ok": True,
            "case": _public_case(case),
            "matches": matches,
            "pagination": {
                "limit": limit,
                "offset": offset,
                "total": total,
                "has_more": offset + len(matches) < total,
            },
        }
    )


def get_product_matcher_product(deps: ProductMatcherRouteDeps, product_id: int):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    product = deps.get_product(deps.service.product_db_path, product_id)
    if product is None or not product.get("is_active", 1):
        return _json_error("产品不存在。", 404)
    assets = deps.list_assets(deps.service.product_db_path, product_id=product_id)
    public_product = {
        key: product.get(key)
        for key in (
            "id",
            "keycode",
            "barcode",
            "name_zh",
            "name_en",
            "material",
            "price",
            "lifecycle_status",
            "category_id",
            "category_name",
            "public_token",
            "created_at",
            "updated_at",
        )
    }
    public_assets = [
        {
            "id": asset.get("id"),
            "asset_type": asset.get("asset_type"),
            "original_name": asset.get("original_name"),
            "mimetype": asset.get("mimetype"),
            "size_bytes": asset.get("size_bytes"),
            "sort_order": asset.get("sort_order"),
            "thumbnail_url": (
                f"/api/product-matcher/assets/{int(asset['id'])}/thumbnail"
                if asset.get("asset_type") == "image"
                else ""
            ),
        }
        for asset in assets
    ]
    return jsonify({"ok": True, "product": public_product, "assets": public_assets})


def get_product_matcher_thumbnail(deps: ProductMatcherRouteDeps, asset_id: int):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    asset = deps.get_asset(deps.service.product_db_path, asset_id)
    if asset is None or asset.get("asset_type") != "image":
        return _json_error("图片不存在。", 404)
    product = deps.get_product(
        deps.service.product_db_path,
        int(asset.get("product_id") or 0),
    )
    if product is None or not product.get("is_active", 1):
        return _json_error("图片不存在。", 404)
    path = deps.asset_path(asset)
    if path is None or not path.is_file():
        return _json_error("图片文件不存在。", 404)
    return _thumbnail_response(path)


def _thumbnail_response(path: Path):
    try:
        with Image.open(path) as image:
            image = image.convert("RGB")
            image.thumbnail((1000, 1000))
            payload = io.BytesIO()
            image.save(payload, format="JPEG", quality=84, optimize=True)
            payload.seek(0)
    except (UnidentifiedImageError, OSError):
        return _json_error("图片文件无法读取。", 422)
    response = send_file(payload, mimetype="image/jpeg", max_age=0)
    return _secure_machine_response(response)


def _candidate_asset(candidate: Mapping[str, object], asset_id: int) -> dict[str, object] | None:
    for asset in candidate.get("assets") or []:
        if not isinstance(asset, Mapping):
            continue
        try:
            matches = int(asset.get("id") or 0) == int(asset_id)
        except (TypeError, ValueError):
            matches = False
        if matches:
            return dict(asset)
    return None


def get_product_matcher_candidate(deps: ProductMatcherRouteDeps, candidate_id: str):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    try:
        candidate = get_candidate_item(deps.service.product_db_path, candidate_id)
    except ValueError:
        candidate = None
    if candidate is None or str(candidate.get("status") or "") not in {"active", "promoted"}:
        return _json_error("候选素材不存在。", 404)
    assets = [
        {
            "id": int(asset["id"]),
            "asset_role": str(asset.get("asset_role") or "image"),
            "sort_order": int(asset.get("sort_order") or 0),
            "mimetype": str(asset.get("mimetype") or ""),
            "size_bytes": int(asset.get("size_bytes") or 0),
            "width": int(asset.get("width") or 0),
            "height": int(asset.get("height") or 0),
            "thumbnail_url": (
                f"/api/product-matcher/candidates/{candidate_id}/assets/"
                f"{int(asset['id'])}/thumbnail"
            ),
        }
        for asset in candidate.get("assets") or []
        if isinstance(asset, Mapping) and asset.get("id") is not None
    ]
    tags = [
        {
            "tag_type": str(tag.get("tag_type") or ""),
            "tag_value": str(tag.get("tag_value") or ""),
            "source": str(tag.get("source") or ""),
            "confidence": tag.get("confidence"),
            "evidence": list(tag.get("evidence") or []),
        }
        for tag in candidate.get("tags") or []
        if isinstance(tag, Mapping)
    ]
    sources = [
        {
            "source_type": str(source.get("source_type") or ""),
            "source_ref": str(source.get("source_ref") or ""),
            "original_name": str(source.get("original_name") or ""),
            "metadata": (
                dict(source.get("metadata"))
                if isinstance(source.get("metadata"), Mapping)
                else {}
            ),
        }
        for source in candidate.get("sources") or []
        if isinstance(source, Mapping)
    ]
    profile = candidate.get("search_profile")
    public_profile = {
        "index_status": str(profile.get("index_status") or ""),
        "model_version": str(profile.get("model_version") or ""),
        "prompt_version": str(profile.get("prompt_version") or ""),
        "indexed_image_count": int(profile.get("indexed_image_count") or 0),
    } if isinstance(profile, Mapping) else {}
    public_candidate = {
        "id": str(candidate["id"]),
        "grouping_kind": str(candidate.get("grouping_kind") or "single"),
        "category_id": candidate.get("category_id"),
        "category_name": candidate.get("category_name") or "待分类",
        "category_aliases": list(candidate.get("category_aliases") or []),
        "category_source": str(candidate.get("category_source") or ""),
        "category_confidence": candidate.get("category_confidence"),
        "category_evidence": list(candidate.get("category_evidence") or []),
        "tags": tags,
        "sources": sources,
        "assets": assets,
        "search_profile": public_profile,
    }
    return jsonify({"ok": True, "candidate_item": public_candidate})


def get_product_matcher_candidate_thumbnail(
    deps: ProductMatcherRouteDeps,
    candidate_id: str,
    asset_id: int,
):
    denied = _authorize(deps)
    if denied is not None:
        return denied
    try:
        candidate = get_candidate_item(deps.service.product_db_path, candidate_id)
    except ValueError:
        candidate = None
    if candidate is None or str(candidate.get("status") or "") not in {"active", "promoted"}:
        return _json_error("候选素材不存在。", 404)
    asset = _candidate_asset(candidate, asset_id)
    if asset is None or not str(asset.get("mimetype") or "").lower().startswith("image/"):
        return _json_error("图片不存在。", 404)
    path = candidate_asset_path(deps.service.product_asset_dir, asset)
    if path is None:
        return _json_error("图片文件不存在。", 404)
    return _thumbnail_response(path)
