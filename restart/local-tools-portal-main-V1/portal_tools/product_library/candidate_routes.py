from __future__ import annotations

"""Browser routes for the separate image-first candidate material pool."""

import mimetypes
import os
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from flask import Flask, abort, flash, make_response, redirect, render_template, request, send_file, url_for

from portal_tools.product_library.candidate_upload import (
    MAX_CANDIDATE_UPLOAD_REQUEST_BYTES,
    CandidateUploadError,
)
from portal_tools.product_library import candidate_store
from portal_tools.product_library.candidate_view_model import (
    CANDIDATE_TAG_TYPE_LABELS,
    CandidatePoolViewModelDeps,
    build_candidate_pool_view_model,
    candidate_asset_path,
)
from portal_tools.product_library.thumbnails import (
    PRODUCT_LIBRARY_THUMBNAIL_SIZES,
    product_library_thumbnail_path,
)


_SAFE_IMAGE_MIMETYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/bmp",
    "image/tiff",
}
_SAFE_FILTER_KEYS = (
    "q",
    "status",
    "category_id",
    "tag_type",
    "tag_value",
    "tag_source",
    "source",
    "index_status",
    "page",
    "page_size",
)
@dataclass(frozen=True)
class CandidatePoolRouteDeps:
    ensure_db: Callable[[], Path]
    asset_root: Callable[[], Path]
    page_context: Callable[[], dict[str, object]]
    can_edit: Callable[[], bool]
    require_editor: Callable[[], object | None]
    current_user_id: Callable[[], int | None]
    list_categories: Callable[..., list[dict[str, object]]]
    csrf_token: Callable[[], str]
    csrf_validator: Callable[[str], bool]
    candidate_intake_root: Callable[[], Path]
    save_candidate_intake_uploads: Callable[..., Mapping[str, object]]
    list_candidate_intake_batches: Callable[..., list[dict[str, object]]]
    get_candidate_intake_item: Callable[[Path, object], dict[str, object] | None]
    candidate_intake_stats: Callable[[Path], Mapping[str, object]]
    safe_candidate_intake_source_path: Callable[
        [Path, Mapping[str, object]], Path | None
    ]
    create_product_from_candidate: Callable[..., Mapping[str, object] | object] | None = None
    list_candidates: Callable[..., list[dict[str, object]]] = candidate_store.list_candidate_items
    get_candidate: Callable[[Path, object], dict[str, object] | None] = candidate_store.get_candidate_item
    candidate_stats: Callable[[Path], dict[str, int]] = candidate_store.candidate_stats
    set_category: Callable[..., dict[str, object]] = candidate_store.set_candidate_category
    add_tag: Callable[..., dict[str, object]] = candidate_store.add_candidate_tag
    revise_tag: Callable[..., dict[str, object]] = candidate_store.revise_manual_candidate_tag
    set_status: Callable[..., dict[str, object]] = candidate_store.set_candidate_status
    log_saved_upload: Callable[..., None] | None = None


def register_candidate_pool_routes(app: Flask, deps: CandidatePoolRouteDeps) -> None:
    app.add_url_rule(
        "/product-library/candidates",
        endpoint="candidate_pool_home",
        view_func=lambda: candidate_pool_home(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>",
        endpoint="candidate_pool_detail",
        view_func=lambda candidate_id: candidate_pool_detail(deps, candidate_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/candidates/upload",
        endpoint="candidate_pool_upload",
        view_func=lambda: candidate_pool_upload(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        "/product-library/candidates/uploads",
        endpoint="candidate_intake_home",
        view_func=lambda: candidate_intake_home(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/candidates/uploads/<uuid:item_id>/preview",
        endpoint="candidate_intake_asset_preview",
        view_func=lambda item_id: candidate_intake_asset_preview(deps, item_id),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/candidates/uploads/<uuid:item_id>/thumbnail/<variant>",
        endpoint="candidate_intake_asset_thumbnail",
        view_func=lambda item_id, variant: candidate_intake_asset_thumbnail(
            deps, item_id, variant
        ),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>/assets/<int:asset_id>/preview",
        endpoint="candidate_pool_asset_preview",
        view_func=lambda candidate_id, asset_id: candidate_pool_asset_preview(
            deps, candidate_id, asset_id
        ),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>/assets/<int:asset_id>/thumbnail/<variant>",
        endpoint="candidate_pool_asset_thumbnail",
        view_func=lambda candidate_id, asset_id, variant: candidate_pool_asset_thumbnail(
            deps, candidate_id, asset_id, variant
        ),
        methods=["GET"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>/category",
        endpoint="candidate_pool_set_category",
        view_func=lambda candidate_id: candidate_pool_set_category(deps, candidate_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>/tags/decision",
        endpoint="candidate_pool_tag_decision",
        view_func=lambda candidate_id: candidate_pool_tag_decision(deps, candidate_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>/tags/<int:tag_id>/revise",
        endpoint="candidate_pool_revise_tag",
        view_func=lambda candidate_id, tag_id: candidate_pool_revise_tag(
            deps, candidate_id, tag_id
        ),
        methods=["POST"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>/archive",
        endpoint="candidate_pool_archive",
        view_func=lambda candidate_id: candidate_pool_archive(deps, candidate_id),
        methods=["POST"],
    )
    app.add_url_rule(
        "/product-library/candidates/<uuid:candidate_id>/create-product",
        endpoint="candidate_pool_create_product",
        view_func=lambda candidate_id: candidate_pool_create_product(deps, candidate_id),
        methods=["POST"],
    )


def _view_model_deps(deps: CandidatePoolRouteDeps) -> CandidatePoolViewModelDeps:
    return CandidatePoolViewModelDeps(
        ensure_db=deps.ensure_db,
        list_candidates=deps.list_candidates,
        get_candidate=deps.get_candidate,
        candidate_stats=deps.candidate_stats,
        list_categories=deps.list_categories,
        can_edit=deps.can_edit,
        csrf_token=deps.csrf_token,
    )


def _page_response(
    deps: CandidatePoolRouteDeps,
    *,
    detail_candidate_id: object | None = None,
    show_candidate_intake: bool = False,
):
    context = dict(deps.page_context() or {})
    context["candidate_pool"] = build_candidate_pool_view_model(
        _view_model_deps(deps), detail_candidate_id=detail_candidate_id
    )
    context["candidate_intake"] = (
        _candidate_intake_view(deps) if show_candidate_intake else None
    )
    context["candidate_upload_operation_token"] = str(uuid.uuid4())
    response = make_response(
        render_template("product_library_candidates.html", **context)
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def candidate_pool_home(deps: CandidatePoolRouteDeps):
    return _page_response(deps)


def candidate_pool_detail(deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID):
    if deps.get_candidate(deps.ensure_db(), str(candidate_id)) is None:
        abort(404)
    return _page_response(deps, detail_candidate_id=str(candidate_id))


def _int_value(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _created_at_label(value: object) -> str:
    try:
        timestamp = float(value or 0)
    except (TypeError, ValueError):
        timestamp = 0
    if timestamp <= 0:
        return "时间未记录"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))


def _candidate_intake_view(deps: CandidatePoolRouteDeps) -> dict[str, object]:
    db_path = deps.ensure_db()
    raw_batches = deps.list_candidate_intake_batches(
        db_path, status="pending", limit=100, offset=0
    )
    batches: list[dict[str, object]] = []
    for raw_batch in raw_batches:
        batch = dict(raw_batch or {})
        items: list[dict[str, object]] = []
        for raw_item in batch.get("items") or []:
            if not isinstance(raw_item, Mapping):
                continue
            item = dict(raw_item)
            raw_item_id = item.get("item_id", item.get("id"))
            try:
                item_id = str(uuid.UUID(str(raw_item_id)))
            except (TypeError, ValueError, AttributeError):
                continue
            original_name = str(
                item.get("original_filename", item.get("original_name", "")) or ""
            ).strip()
            items.append(
                {
                    **item,
                    "item_id": item_id,
                    "original_filename": original_name or "待整理图片",
                    "preview_route": url_for(
                        "candidate_intake_asset_preview", item_id=item_id
                    ),
                    "thumbnail_route": url_for(
                        "candidate_intake_asset_thumbnail",
                        item_id=item_id,
                        variant="gallery",
                    ),
                }
            )
        status = str(batch.get("status") or "pending").strip().lower()
        batches.append(
            {
                **batch,
                "note": str(batch.get("note") or "未填写备注").strip(),
                "created_at_label": _created_at_label(batch.get("created_at")),
                "status": status,
                "status_label": {
                    "pending": "待整体分类",
                    "classified": "已分类",
                    "failed": "整理失败",
                }.get(status, status or "待整体分类"),
                "item_count": _int_value(batch.get("item_count")) or len(items),
                "items": items,
            }
        )

    raw_stats = dict(deps.candidate_intake_stats(db_path) or {})
    pending_item_total = _int_value(raw_stats.get("pending_item_total"))
    if not pending_item_total:
        pending_item_total = _int_value(raw_stats.get("pending_asset_total"))
    return {
        "batches": batches,
        "stats": {
            "pending_batch_total": _int_value(
                raw_stats.get("pending_batch_total", raw_stats.get("pending_total"))
            ),
            "pending_item_total": pending_item_total,
            "completed_batch_total": _int_value(
                raw_stats.get(
                    "completed_batch_total",
                    raw_stats.get("classified_batch_total"),
                )
            ),
        },
    }


def candidate_intake_home(deps: CandidatePoolRouteDeps):
    return _page_response(deps, show_candidate_intake=True)


def candidate_pool_upload(deps: CandidatePoolRouteDeps):
    # Flask parses multipart bodies lazily.  Apply this route-specific ceiling
    # before reading either request.form or request.files so this endpoint does
    # not inherit the portal's much larger general upload allowance.
    request.max_content_length = MAX_CANDIDATE_UPLOAD_REQUEST_BYTES
    if (
        request.content_length is not None
        and int(request.content_length) > MAX_CANDIDATE_UPLOAD_REQUEST_BYTES
    ):
        abort(413, description="候选素材上传请求超过大小限制。")

    user_id = deps.current_user_id()
    if user_id is None:
        abort(403)
    _csrf_gate(deps)
    uploads = [
        upload
        for upload in request.files.getlist("candidate_images")
        if str(getattr(upload, "filename", "") or "").strip()
    ]
    note = str(request.form.get("candidate_note") or "").strip()
    operation_token = str(request.form.get("operation_token") or "").strip()
    if not uploads:
        flash("待整理图片上传失败：请先上传至少一张图片。")
        return redirect(url_for("candidate_intake_home"))
    if len(note) > 2000:
        flash("待整理图片上传失败：本批备注不能超过 2000 个字符。")
        return redirect(url_for("candidate_intake_home"))
    try:
        operation_token = str(uuid.UUID(operation_token))
    except (TypeError, ValueError, AttributeError):
        flash("待整理图片上传失败：操作编号无效，请刷新页面后重试。")
        return redirect(url_for("candidate_intake_home"))

    try:
        result = deps.save_candidate_intake_uploads(
            uploads=uploads,
            note=note,
            operation_token=operation_token,
            db_path=deps.ensure_db(),
            intake_root=deps.candidate_intake_root(),
            user_id=user_id,
            log_saved_upload=deps.log_saved_upload,
        )
        try:
            asset_count = int(result.get("asset_count") or 0)
        except (TypeError, ValueError) as exc:
            raise CandidateUploadError("上传服务返回的图片数量无效。") from exc
        if asset_count < 1:
            raise CandidateUploadError("上传服务没有暂存任何图片。")
        flash(
            f"已暂存 {asset_count} 张图片，当前为“待整体分类”；"
            "尚未进入已分类候选库，也不会自动触发趋势匹配。"
        )
        return redirect(url_for("candidate_intake_home"))
    except CandidateUploadError as exc:
        flash(f"待整理图片上传失败：{exc}")
    except Exception as exc:
        flash(f"待整理图片上传失败：{exc}")
    return redirect(url_for("candidate_intake_home"))


def _candidate_asset(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID, asset_id: int
) -> tuple[dict[str, object], Path]:
    candidate = deps.get_candidate(deps.ensure_db(), str(candidate_id))
    if candidate is None:
        abort(404)
    asset = next(
        (
            item
            for item in candidate.get("assets") or []
            if isinstance(item, Mapping) and int(item.get("id") or 0) == int(asset_id)
        ),
        None,
    )
    if asset is None:
        abort(404)
    mimetype = str(asset.get("mimetype") or "").strip().lower()
    if mimetype not in _SAFE_IMAGE_MIMETYPES:
        abort(404)
    path = candidate_asset_path(deps.asset_root(), asset)
    if path is None:
        abort(404)
    return dict(asset), path


def _safe_inline_image(path: Path, *, mimetype: str, max_age: int):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        current = path.stat()
        if not stat.S_ISREG(opened.st_mode) or int(opened.st_nlink) != 1:
            raise OSError("candidate asset is not a private regular file")
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise OSError("candidate asset changed while opening")
        handle = os.fdopen(descriptor, "rb")
    except OSError:
        try:
            os.close(descriptor)
        except (OSError, UnboundLocalError):
            pass
        abort(404)
    try:
        response = send_file(
            handle,
            as_attachment=False,
            mimetype=mimetype,
            conditional=False,
            max_age=max_age,
        )
    except Exception:
        handle.close()
        raise
    response.call_on_close(handle.close)
    response.headers["Cache-Control"] = f"private, max-age={int(max_age)}"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return response


def _candidate_intake_asset(
    deps: CandidatePoolRouteDeps, item_id: uuid.UUID
) -> tuple[dict[str, object], Path]:
    item = deps.get_candidate_intake_item(deps.ensure_db(), str(item_id))
    if item is None:
        abort(404)
    asset = dict(item)
    mimetype = str(asset.get("mimetype") or "").strip().lower()
    if mimetype not in _SAFE_IMAGE_MIMETYPES:
        abort(404)
    try:
        path = deps.safe_candidate_intake_source_path(
            deps.candidate_intake_root(), asset
        )
    except Exception:
        abort(404)
    if path is None:
        abort(404)
    return asset, path


def candidate_intake_asset_preview(
    deps: CandidatePoolRouteDeps, item_id: uuid.UUID
):
    item, path = _candidate_intake_asset(deps, item_id)
    mimetype = str(
        item.get("mimetype")
        or mimetypes.guess_type(str(path))[0]
        or "application/octet-stream"
    ).lower()
    return _safe_inline_image(path, mimetype=mimetype, max_age=300)


def candidate_intake_asset_thumbnail(
    deps: CandidatePoolRouteDeps, item_id: uuid.UUID, variant: str
):
    normalized_variant = str(variant or "").strip().lower()
    if normalized_variant not in PRODUCT_LIBRARY_THUMBNAIL_SIZES:
        abort(404)
    _item, path = _candidate_intake_asset(deps, item_id)
    try:
        intake_root = deps.candidate_intake_root().resolve(strict=True)
    except (FileNotFoundError, OSError, RuntimeError):
        abort(404)
    cache_dir = intake_root / "thumbnails"
    if cache_dir.exists() and (cache_dir.is_symlink() or not cache_dir.is_dir()):
        abort(404)
    try:
        thumbnail = product_library_thumbnail_path(
            path,
            item_id.int,
            normalized_variant,
            cache_dir=cache_dir,
        )
        cache_root = cache_dir.resolve(strict=True)
        cache_root.relative_to(intake_root)
        thumbnail.resolve(strict=True).relative_to(cache_root)
    except (OSError, RuntimeError, ValueError):
        abort(404)
    return _safe_inline_image(thumbnail, mimetype="image/webp", max_age=604800)


def candidate_pool_asset_preview(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID, asset_id: int
):
    asset, path = _candidate_asset(deps, candidate_id, asset_id)
    mimetype = str(
        asset.get("mimetype")
        or mimetypes.guess_type(str(path))[0]
        or "application/octet-stream"
    ).lower()
    return _safe_inline_image(path, mimetype=mimetype, max_age=300)


def candidate_pool_asset_thumbnail(
    deps: CandidatePoolRouteDeps,
    candidate_id: uuid.UUID,
    asset_id: int,
    variant: str,
):
    normalized_variant = str(variant or "").strip().lower()
    if normalized_variant not in PRODUCT_LIBRARY_THUMBNAIL_SIZES:
        abort(404)
    _asset, path = _candidate_asset(deps, candidate_id, asset_id)
    try:
        database_parent = deps.ensure_db().parent.resolve(strict=True)
    except (FileNotFoundError, OSError, RuntimeError):
        abort(404)
    cache_dir = database_parent / "candidate_thumbnails"
    if cache_dir.exists() and (cache_dir.is_symlink() or not cache_dir.is_dir()):
        abort(404)
    try:
        thumbnail = product_library_thumbnail_path(
            path,
            int(asset_id),
            normalized_variant,
            cache_dir=cache_dir,
        )
        cache_root = cache_dir.resolve(strict=True)
        cache_root.relative_to(database_parent)
        thumbnail.resolve(strict=True).relative_to(cache_root)
    except (OSError, RuntimeError, ValueError):
        abort(404)
    return _safe_inline_image(thumbnail, mimetype="image/webp", max_age=604800)


def _editor_gate(deps: CandidatePoolRouteDeps):
    return deps.require_editor()


def _csrf_gate(deps: CandidatePoolRouteDeps) -> None:
    token = str(request.form.get("csrf_token") or "")
    if not token or len(token) > 512:
        abort(403)
    try:
        valid = bool(deps.csrf_validator(token))
    except Exception:
        valid = False
    if not valid:
        abort(403)


def _redirect_to_candidate(candidate_id: object):
    values = {
        key: request.args.get(key)
        for key in _SAFE_FILTER_KEYS
        if request.args.get(key) not in (None, "")
    }
    return redirect(
        url_for("candidate_pool_detail", candidate_id=str(candidate_id), **values)
    )


def _candidate_or_404(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID
) -> dict[str, object]:
    candidate = deps.get_candidate(deps.ensure_db(), str(candidate_id))
    if candidate is None:
        abort(404)
    return candidate


def candidate_pool_set_category(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID
):
    denied = _editor_gate(deps)
    if denied is not None:
        return denied
    _csrf_gate(deps)
    _candidate_or_404(deps, candidate_id)
    raw_category = str(request.form.get("category_id") or "").strip()
    try:
        category_id = int(raw_category) if raw_category else None
        deps.set_category(
            deps.ensure_db(),
            str(candidate_id),
            category_id=category_id,
            source="manual",
            confidence=1.0 if category_id is not None else None,
            evidence=["candidate_pool_ui:manual_category"] if category_id is not None else [],
            user_id=deps.current_user_id(),
        )
        flash("候选素材品类已更新。")
    except Exception as exc:
        flash(f"候选素材品类更新失败：{exc}")
    return _redirect_to_candidate(candidate_id)


def _manual_tag(candidate: Mapping[str, object], tag_type: str, tag_value: str):
    marker = " ".join(tag_value.casefold().split())
    return next(
        (
            tag
            for tag in candidate.get("all_tags") or []
            if isinstance(tag, Mapping)
            and str(tag.get("source") or "") == "manual"
            and str(tag.get("tag_type") or "") == tag_type
            and str(tag.get("normalized_value") or "") == marker
        ),
        None,
    )


def candidate_pool_tag_decision(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID
):
    denied = _editor_gate(deps)
    if denied is not None:
        return denied
    _csrf_gate(deps)
    candidate = _candidate_or_404(deps, candidate_id)
    tag_type = str(request.form.get("tag_type") or "").strip().lower()
    tag_value = " ".join(str(request.form.get("tag_value") or "").strip().split())
    decision = str(request.form.get("decision") or "").strip().lower()
    try:
        if tag_type not in CANDIDATE_TAG_TYPE_LABELS:
            raise ValueError("标签类型无效。")
        if not tag_value or len(tag_value) > 240:
            raise ValueError("标签值不能为空且不能超过 240 个字符。")
        if decision not in {"accepted", "rejected"}:
            raise ValueError("标签决定无效。")
        existing = _manual_tag(candidate, tag_type, tag_value)
        if existing is None:
            deps.add_tag(
                deps.ensure_db(),
                candidate_id=str(candidate_id),
                tag_type=tag_type,
                tag_value=tag_value,
                source="manual",
                confidence=1.0,
                evidence=["candidate_pool_ui:manual_review"],
                decision=decision,
                created_by_user_id=deps.current_user_id(),
            )
        elif str(existing.get("decision") or "") != decision:
            deps.revise_tag(
                deps.ensure_db(),
                candidate_id=str(candidate_id),
                tag_type=tag_type,
                tag_value=tag_value,
                decision=decision,
                reason=str(request.form.get("reason") or "人工复核标签决定"),
                user_id=deps.current_user_id(),
            )
        flash("人工标签决定已保存。")
    except Exception as exc:
        flash(f"人工标签决定保存失败：{exc}")
    return _redirect_to_candidate(candidate_id)


def candidate_pool_revise_tag(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID, tag_id: int
):
    denied = _editor_gate(deps)
    if denied is not None:
        return denied
    _csrf_gate(deps)
    candidate = _candidate_or_404(deps, candidate_id)
    tag = next(
        (
            item
            for item in candidate.get("all_tags") or []
            if isinstance(item, Mapping)
            and int(item.get("id") or 0) == int(tag_id)
            and str(item.get("source") or "") == "manual"
        ),
        None,
    )
    if tag is None:
        abort(404)
    decision = str(request.form.get("decision") or "").strip().lower()
    reason = " ".join(str(request.form.get("reason") or "").strip().split())
    raw_confidence = str(request.form.get("confidence") or "").strip()
    try:
        if decision not in {"accepted", "rejected"}:
            raise ValueError("标签决定无效。")
        if not reason:
            raise ValueError("修订人工标签时必须填写原因。")
        confidence = float(raw_confidence) if raw_confidence else None
        deps.revise_tag(
            deps.ensure_db(),
            candidate_id=str(candidate_id),
            tag_type=tag.get("tag_type"),
            tag_value=tag.get("tag_value"),
            decision=decision,
            confidence=confidence,
            reason=reason,
            user_id=deps.current_user_id(),
        )
        flash("人工标签已修订并保留历史记录。")
    except Exception as exc:
        flash(f"人工标签修订失败：{exc}")
    return _redirect_to_candidate(candidate_id)


def candidate_pool_archive(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID
):
    denied = _editor_gate(deps)
    if denied is not None:
        return denied
    _csrf_gate(deps)
    candidate = _candidate_or_404(deps, candidate_id)
    if str(candidate.get("status") or "") == "promoted":
        abort(409, description="已转正式产品的候选素材不能归档或恢复。")
    if candidate.get("product_links"):
        abort(409, description="已关联正式产品的候选素材不能归档或恢复。")
    action = str(request.form.get("action") or "archive").strip().lower()
    try:
        if action not in {"archive", "restore"}:
            raise ValueError("候选素材归档操作无效。")
        status = "active" if action == "restore" else "archived"
        deps.set_status(
            deps.ensure_db(),
            str(candidate_id),
            status=status,
            user_id=deps.current_user_id(),
        )
        flash("候选素材已恢复。" if status == "active" else "候选素材已归档。")
    except Exception as exc:
        flash(f"候选素材状态更新失败：{exc}")
    return _redirect_to_candidate(candidate_id)


def candidate_pool_create_product(
    deps: CandidatePoolRouteDeps, candidate_id: uuid.UUID
):
    denied = _editor_gate(deps)
    if denied is not None:
        return denied
    _csrf_gate(deps)
    candidate = _candidate_or_404(deps, candidate_id)
    if str(candidate.get("status") or "") != "active":
        abort(409, description="只有可匹配状态的候选素材可以创建正式产品。")
    if candidate.get("product_links"):
        abort(409, description="已关联正式产品的候选素材不能重复创建产品。")
    if deps.create_product_from_candidate is None:
        flash("“以此素材新建产品”服务尚未接通，候选素材没有发生变化。")
        return _redirect_to_candidate(candidate_id)
    product_fields = {
        "keycode": " ".join(str(request.form.get("keycode") or "").strip().split()),
        "barcode": " ".join(str(request.form.get("barcode") or "").strip().split()),
        "name_zh": " ".join(str(request.form.get("name_zh") or "").strip().split()),
        "name_en": " ".join(str(request.form.get("name_en") or "").strip().split()),
        "material": " ".join(str(request.form.get("material") or "").strip().split()),
        "price": " ".join(str(request.form.get("price") or "").strip().split()),
        "lifecycle_status": str(
            request.form.get("lifecycle_status") or "sampling"
        ).strip().lower(),
        "category_id": request.form.get("category_id", type=int),
    }
    try:
        if not product_fields["keycode"]:
            raise ValueError("创建正式产品前必须填写 keycode。")
        if not product_fields["name_zh"]:
            raise ValueError("创建正式产品前必须填写中文品名。")
        if product_fields["lifecycle_status"] not in {"sampling", "shipped"}:
            raise ValueError("正式产品阶段只能是打样中或已出货。")
        category_id = product_fields["category_id"]
        if category_id is None:
            raise ValueError("创建正式产品前必须选择产品品类。")
        db_path = deps.ensure_db()
        active_category_ids = {
            int(category["id"])
            for category in deps.list_categories(db_path)
            if category.get("id") is not None
            and bool(category.get("is_active", True))
        }
        if int(category_id) not in active_category_ids:
            raise ValueError("请选择有效的产品品类。")
        result = deps.create_product_from_candidate(
            db_path=db_path,
            candidate_id=str(candidate_id),
            candidate=candidate,
            product_fields=product_fields,
            user_id=deps.current_user_id(),
        )
        result_keycode = (
            str(result.get("keycode") or "") if isinstance(result, Mapping) else ""
        )
        flash(
            f"正式产品已创建：{result_keycode}。" if result_keycode else "正式产品已创建。"
        )
    except Exception as exc:
        flash(f"正式产品创建失败：{exc}")
    return _redirect_to_candidate(candidate_id)
