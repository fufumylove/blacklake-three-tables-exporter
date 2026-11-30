"""Flask routes for the evidence-bounded AI sales-development workbench."""

from __future__ import annotations

import hmac
import inspect
import json
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, flash, make_response, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException

from .ai import (
    AiSalesOutputError,
    approved_products,
    build_ai_messages,
    build_local_safe_sequence,
    evidence_items,
    validate_ai_result,
)
from .store import RecordNotFoundError


TOOL_KEY = "ai_sales_development"
TOOL_NAME = "AI 外贸开发"
CSRF_SESSION_KEY = "_ai_sales_development_csrf"
CSRF_MAX_AGE_SECONDS = 4 * 60 * 60
MAX_FORM_TEXT = 20_000
PORTAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
VIEWS = {
    "overview",
    "campaigns",
    "companies",
    "company_detail",
    "products",
    "email_drafts",
    "queue",
    "crm",
    "suppressions",
    "audit",
}


@dataclass(frozen=True)
class AiSalesDevelopmentDeps:
    db_path: Path
    base_template_context: Callable[[dict[str, object] | None], dict[str, object]]
    script_directory: Callable[[], dict[str, object]]
    tool_map: dict[str, dict[str, object]]
    catalog_entry_by_key: Callable[[dict[str, object], str], dict[str, object] | None]
    official_catalog_key: Callable[[object], str]
    tool_route: Callable[[dict[str, object]], str]
    tool_usage_guide: Callable[[dict[str, object]], dict[str, object]]
    current_user: Callable[[], dict[str, object] | None]
    current_actor: Callable[[], dict[str, object] | None]
    current_user_id: Callable[[], int | None]
    is_admin: Callable[[dict[str, object] | None], bool]
    list_users: Callable[[], list[dict[str, object]]]
    set_audit_context: Callable[..., None]
    record_tool_run_event: Callable[..., None]
    assistant_ready_status: Callable[[], tuple[bool, str]]
    assistant_api_key: Callable[[], str]
    assistant_base_url: Callable[[], str]
    assistant_model: Callable[[], str]
    assistant_provider_name: Callable[[], str]
    assistant_extract_chat_text: Callable[[object], str]
    ensure_analytics_db: Callable[[], Path]
    log_ai_event: Callable[..., None]


def _bounded_form_text(name: str, *, required: bool = False, limit: int = MAX_FORM_TEXT) -> str:
    value = str(request.form.get(name) or "").strip()
    if required and not value:
        raise ValueError(f"请填写{name}。")
    if len(value) > limit:
        raise ValueError(f"{name}超过长度限制。")
    return value


def _first_form_text(
    *names: str,
    required: bool = False,
    limit: int = MAX_FORM_TEXT,
) -> str:
    for name in names:
        if name in request.form:
            value = str(request.form.get(name) or "").strip()
            if len(value) > limit:
                raise ValueError(f"{name}超过长度限制。")
            if value or not required:
                return value
    if required:
        raise ValueError(f"请填写{names[0]}。")
    return ""


def _form_int(
    name: str,
    *,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    raw = str(request.form.get(name) or "").strip()
    if not raw:
        if required:
            raise ValueError(f"请填写{name}。")
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name}必须是整数。") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name}不能小于{minimum}。")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name}不能大于{maximum}。")
    return value


def _first_form_int(
    *names: str,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    for name in names:
        if name in request.form and str(request.form.get(name) or "").strip():
            return _form_int(name, required=required, minimum=minimum, maximum=maximum)
    if required:
        raise ValueError(f"请填写{names[0]}。")
    return None


def _form_float(
    name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float | None:
    raw = str(request.form.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name}必须是数字。") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name}不能小于{minimum}。")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name}不能大于{maximum}。")
    return value


def _form_bool(name: str) -> bool:
    return any(
        str(value or "").strip().lower() in {"1", "true", "yes", "on"}
        for value in request.form.getlist(name)
    )


def _form_csv(name: str, *, limit: int = 50) -> tuple[str, ...]:
    values = [item.strip() for item in str(request.form.get(name) or "").split(",")]
    result = tuple(dict.fromkeys(item for item in values if item))
    if len(result) > limit:
        raise ValueError(f"{name}条目过多。")
    return result


def _form_ids(name: str, *, limit: int = 100) -> tuple[int, ...]:
    raw_items = [item.strip() for item in str(request.form.get(name) or "").split(",") if item.strip()]
    if len(raw_items) > limit:
        raise ValueError(f"{name}条目过多。")
    result: list[int] = []
    for raw in raw_items:
        try:
            identifier = int(raw)
        except ValueError as exc:
            raise ValueError(f"{name}必须是逗号分隔的整数 ID。") from exc
        if identifier <= 0:
            raise ValueError(f"{name}包含无效 ID。")
        if identifier not in result:
            result.append(identifier)
    return tuple(result)


def _form_timestamp(name: str) -> str | None:
    """Interpret ``datetime-local`` input in the portal's Asia/Shanghai zone."""

    raw = str(request.form.get(name) or "").strip()
    if not raw:
        return None
    if len(raw) > 80:
        raise ValueError(f"{name}超过长度限制。")
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name}必须是有效日期时间。") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=PORTAL_TIMEZONE)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _invoke_supported(target: object, method_name: str, /, *args: object, **kwargs: object):
    """Call evolving service APIs while passing only declared optional filters."""

    method = getattr(target, method_name)
    signature = inspect.signature(method)
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values()):
        return method(*args, **kwargs)
    supported = {key: value for key, value in kwargs.items() if key in signature.parameters}
    return method(*args, **supported)


def _service_for(db_path: Path):
    # Lazy imports keep the Blueprint API importable while application bootstrap
    # remains the sole owner of schema initialization.
    from .service import AISalesDevelopmentService
    from .store import AISalesDevelopmentStore

    return AISalesDevelopmentService(AISalesDevelopmentStore(db_path))


def _draft_messages_for_store(
    messages: object,
    *,
    generation_source: str,
) -> tuple[dict[str, object], ...]:
    """Strip model-only product references before calling the draft store API."""

    if not isinstance(messages, (list, tuple)):
        raise ValueError("邮件序列必须是数组。")
    if generation_source not in {"ai", "local_safe_fallback"}:
        raise ValueError("邮件草稿生成来源无效。")
    result: list[dict[str, object]] = []
    for item in messages:
        if not isinstance(item, Mapping):
            raise ValueError("邮件序列条目必须是对象。")
        result.append(
            {
                "sequence_day": item.get("sequence_day"),
                "subject": item.get("subject"),
                "body": item.get("body"),
                "evidence_ids": list(item.get("evidence_ids") or []),
                "locked_sections": list(item.get("locked_sections") or []),
                "generation_source": generation_source,
                "status": "draft",
                "language": str(item.get("language") or "en"),
            }
        )
    return tuple(result)


def _campaign_view(item: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(item)
    result.setdefault("country", result.get("country_name") or result.get("country_code") or "")
    result.setdefault("target_country", result.get("country"))
    result.setdefault("customer_type", result.get("target_customer_type") or "")
    result.setdefault("min_score", result.get("score_threshold"))
    return result


def _company_view(item: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(item)
    result.setdefault("domain", result.get("normalized_domain") or "")
    result.setdefault("website_url", result.get("website") or "")
    result.setdefault("country", result.get("country_code") or "")
    result.setdefault("owner_user_id", result.get("assigned_user_id"))
    # Keep the durable CRM value canonical.  The short key is presentation-only
    # and must never leak back into hidden form fields or service validation.
    result["crm_stage_key"] = {
        "qualified_inquiry": "qualified",
        "sample_negotiation": "negotiating",
        "invalid_rejected": "invalid",
    }.get(str(result.get("crm_stage") or ""), result.get("crm_stage") or "new")
    dimension_labels = {
        "icp_fit": "ICP 客户类型匹配",
        "product_fit": "产品与应用匹配",
        "procurement_likelihood": "采购/进口可能性",
        "business_strength": "企业实力",
        "contact_reliability": "联系人可靠性",
        "evidence_sufficiency": "证据充分度",
        "compliance_suitability": "合规与触达适宜性",
    }
    score_reasons: list[dict[str, object]] = []
    raw_rationale = result.get("score_rationale")
    parsed_rationale: object = raw_rationale
    if isinstance(raw_rationale, str) and raw_rationale.strip().startswith("{"):
        try:
            parsed_rationale = json.loads(raw_rationale)
        except (TypeError, ValueError):
            parsed_rationale = raw_rationale
    if isinstance(parsed_rationale, Mapping):
        for dimension, label in dimension_labels.items():
            detail = parsed_rationale.get(dimension)
            if not isinstance(detail, Mapping):
                continue
            evidence_ids = detail.get("evidence_ids")
            references = (
                [int(value) for value in evidence_ids if str(value).isdigit()]
                if isinstance(evidence_ids, list)
                else []
            )
            score_reasons.append(
                {
                    "dimension": label,
                    "score": detail.get("score", result.get(f"score_{dimension}", 0)),
                    "reason": detail.get("rationale") or "未记录评分理由",
                    "evidence_id": references[0] if references else None,
                    "evidence_ids": references,
                    "inferred": bool(detail.get("inferred")),
                }
            )
    elif isinstance(raw_rationale, str) and raw_rationale.strip():
        score_reasons.append(
            {
                "dimension": "综合评分说明",
                "score": result.get("score"),
                "reason": raw_rationale.strip(),
                "evidence_id": (result.get("score_evidence_ids") or [None])[0],
            }
        )
    result["score_reasons"] = score_reasons
    return result


def _product_view(item: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(item)
    use_cases = result.get("use_cases")
    if isinstance(use_cases, list):
        result.setdefault("application_scenarios", "、".join(str(value) for value in use_cases))
    return result


def _draft_view(item: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(item)
    result.setdefault("day_offset", result.get("sequence_day", 0))
    result.setdefault("body_text", result.get("body") or "")
    result.setdefault("human_locked", bool(result.get("locked_sections")))
    return result


def _global_pause_view(item: Mapping[str, Any] | None) -> dict[str, Any]:
    result = dict(item or {})
    paused = bool(result.get("global_paused", result.get("paused", True)))
    reason = str(result.get("pause_reason") or result.get("reason") or "")
    result.update({"global_paused": paused, "paused": paused, "is_paused": paused, "reason": reason})
    return result


def _suppression_view(item: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(item)
    result.setdefault("scope_value", result.get("value") or "")
    return result


def _company_by_website(service: object, website: str) -> Mapping[str, Any] | None:
    from .service import normalize_domain

    domain = normalize_domain(website)
    getter = getattr(service, "get_company_by_domain", None)
    if callable(getter):
        return getter(domain)
    store = getattr(service, "store", None)
    if store is None:
        raise RuntimeError("企业去重检查不可用。")
    return store.get_company_by_domain(domain)


def _product_by_code(service: object, product_code: str) -> Mapping[str, Any] | None:
    getter = getattr(service, "get_product_profile_by_code", None)
    if callable(getter):
        return getter(product_code)
    store = getattr(service, "store", None)
    if store is None:
        raise RuntimeError("产品去重检查不可用。")
    with store.read_transaction() as connection:
        row = connection.execute(
            "SELECT * FROM asd_product_profiles WHERE product_code = ? COLLATE NOCASE",
            (str(product_code or "").strip(),),
        ).fetchone()
    if row is None:
        return None
    from .store import row_to_dict

    return row_to_dict(row)


def _contact_by_email(service: object, email: str) -> Mapping[str, Any] | None:
    from .service import normalize_email

    normalized = normalize_email(email)
    store = getattr(service, "store", None)
    if store is None:
        raise RuntimeError("联系人去重检查不可用。")
    return store.get_contact_by_email(normalized)


def create_ai_sales_development_blueprint(deps: AiSalesDevelopmentDeps) -> Blueprint:
    blueprint = Blueprint("ai_sales_development", __name__, url_prefix="/ai-sales-development")
    analysis_lock = threading.Lock()
    analysis_inflight: set[tuple[int, int]] = set()

    def _service():
        return _service_for(deps.db_path)

    def _actor() -> dict[str, object]:
        user = deps.current_user()
        if not user or deps.current_user_id() is None:
            abort(401)
        return user

    def _actor_id() -> int:
        _actor()
        user_id = deps.current_user_id()
        if user_id is None or int(user_id) <= 0:
            abort(401)
        return int(user_id)

    def _is_admin() -> bool:
        return bool(deps.is_admin(_actor()))

    def _is_sales() -> bool:
        return str(_actor().get("department_id") or "").strip().lower() == "sales"

    def _require_writer() -> None:
        if not (_is_admin() or _is_sales()):
            abort(403, description="当前账号只有只读权限。")

    def _require_admin() -> None:
        if not _is_admin():
            abort(403, description="该操作仅限管理员。")

    def _object_user_ids(record: Mapping[str, Any]) -> set[int]:
        result: set[int] = set()
        # Current owner/assignee takes precedence.  The creator is only a scope
        # fallback for legacy/unassigned rows, otherwise reassignment would not
        # actually revoke the previous owner's write access.
        for key in ("owner_user_id", "assigned_user_id", "assignee_user_id", "responsible_user_id"):
            try:
                value = int(record.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if value > 0:
                result.add(value)
        if result:
            return result
        try:
            creator = int(record.get("created_by_user_id") or 0)
        except (TypeError, ValueError):
            creator = 0
        if creator > 0:
            result.add(creator)
        return result

    def _require_object_writer(record: Mapping[str, Any] | None) -> None:
        _require_writer()
        if record is None:
            abort(404)
        if _is_admin():
            return
        scoped_user_ids = _object_user_ids(record)
        if scoped_user_ids and _actor_id() not in scoped_user_ids:
            abort(403, description="你不能修改分配给其他业务员的记录。")

    def _csrf_token() -> str:
        actor_id = _actor_id()
        now = int(time.time())
        payload = session.get(CSRF_SESSION_KEY)
        if isinstance(payload, dict):
            try:
                token = str(payload.get("token") or "")
                issued_at = int(payload.get("issued_at") or 0)
                token_user_id = int(payload.get("user_id") or 0)
            except (TypeError, ValueError):
                token = ""
                issued_at = 0
                token_user_id = 0
            if token and token_user_id == actor_id and 0 <= now - issued_at <= CSRF_MAX_AGE_SECONDS:
                return token
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = {"token": token, "issued_at": now, "user_id": actor_id}
        return token

    def _require_csrf() -> None:
        supplied = str(request.form.get("csrf_token") or "")
        payload = session.get(CSRF_SESSION_KEY)
        if not isinstance(payload, dict):
            abort(400, description="页面校验已失效，请刷新后重试。")
        try:
            expected = str(payload.get("token") or "")
            issued_at = int(payload.get("issued_at") or 0)
            token_user_id = int(payload.get("user_id") or 0)
        except (TypeError, ValueError):
            abort(400, description="页面校验已失效，请刷新后重试。")
        age = int(time.time()) - issued_at
        if (
            not supplied
            or not expected
            or token_user_id != _actor_id()
            or age < 0
            or age > CSRF_MAX_AGE_SECONDS
            or not hmac.compare_digest(supplied, expected)
        ):
            abort(400, description="页面校验已失效，请刷新后重试。")

    def _safe_users() -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for user in deps.list_users() or []:
            if not isinstance(user, Mapping):
                continue
            try:
                user_id = int(user.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if user_id <= 0:
                continue
            result.append(
                {
                    "id": user_id,
                    "username": str(user.get("username") or ""),
                    "display_name": str(user.get("display_name") or user.get("name") or user.get("username") or ""),
                    "department_id": str(user.get("department_id") or ""),
                    "is_admin": bool(user.get("is_admin"))
                    or str(user.get("role") or "").strip().lower() == "admin",
                    "is_active": bool(user.get("is_active", True)),
                }
            )
        return result

    def _tool_context() -> dict[str, object]:
        script_directory = deps.script_directory()
        context = deps.base_template_context(script_directory)
        tool = deps.tool_map.get(TOOL_KEY) or {}
        catalog_tool = deps.catalog_entry_by_key(script_directory, deps.official_catalog_key(TOOL_KEY)) or {}
        context["tool"] = {
            **tool,
            **catalog_tool,
            "route": deps.tool_route(tool) if tool else url_for("ai_sales_development.home"),
            "run_route": url_for("ai_sales_development.create_campaign"),
            "source_kind": "official",
        }
        context["tool_usage"] = deps.tool_usage_guide(tool) if tool else {}
        return context

    def _route_map() -> dict[str, str]:
        return {
            "overview": url_for("ai_sales_development.home"),
            "campaigns": url_for("ai_sales_development.campaigns"),
            "companies": url_for("ai_sales_development.companies"),
            "products": url_for("ai_sales_development.products"),
            "email_drafts": url_for("ai_sales_development.email_drafts"),
            "queue": url_for("ai_sales_development.queue"),
            "crm": url_for("ai_sales_development.crm"),
            "suppressions": url_for("ai_sales_development.suppressions"),
            "audit": url_for("ai_sales_development.audit"),
        }

    def _render(view: str, ai_sales: dict[str, object]):
        if view not in VIEWS:
            abort(404)
        ai_sales.setdefault(
            "feature_flags",
            {
                "real_search_enabled": False,
                "auto_send_enabled": False,
                "mail_receive_enabled": False,
                "tracking_enabled": False,
                "scheduler_enabled": False,
            },
        )
        ai_ready, ai_reason = deps.assistant_ready_status()
        context = _tool_context()
        context.update(
            {
                "view": view,
                "ai_sales": ai_sales,
                "csrf_token": _csrf_token(),
                "permissions": {
                    "can_write": _is_admin() or _is_sales(),
                    "is_admin": _is_admin(),
                    "department_id": str(_actor().get("department_id") or ""),
                    "user_id": _actor_id(),
                },
                "users": _safe_users(),
                "ai_sales_routes": _route_map(),
                "ai_capabilities": {
                    "ready": bool(ai_ready),
                    "reason": str(ai_reason or ""),
                    "provider": deps.assistant_provider_name(),
                    "model": deps.assistant_model(),
                    "real_search_enabled": False,
                    "mail_sending_enabled": False,
                    "scheduler_enabled": False,
                    "local_fallback_is_draft_only": True,
                },
            }
        )
        response = make_response(render_template("ai_sales_development.html", **context))
        return response

    def _record_event(
        *,
        status: str,
        started_at: float,
        action: str,
        metadata: Mapping[str, object] | None = None,
        error: BaseException | None = None,
    ) -> None:
        try:
            deps.record_tool_run_event(
                tool_key=TOOL_KEY,
                tool_name=TOOL_NAME,
                source_kind="official_tool",
                status=status,
                duration_ms=int((time.time() - started_at) * 1000),
                upload_count=0,
                output_names=[],
                metadata={"action": action, **dict(metadata or {})},
                **({"error_message": type(error).__name__} if error is not None else {}),
            )
        except Exception:
            pass

    def _mutation(
        action: str,
        callback: Callable[[], object],
        *,
        success_message: str,
        redirect_endpoint: str,
        redirect_values: Mapping[str, object] | None = None,
    ):
        started_at = time.time()
        try:
            deps.set_audit_context(tool_key=TOOL_KEY, tool_name=TOOL_NAME, source_kind="official_tool")
        except Exception:
            pass
        try:
            result = callback()
            metadata = {"result_id": result.get("id")} if isinstance(result, Mapping) else {}
            _record_event(status="success", started_at=started_at, action=action, metadata=metadata)
            flash(success_message)
        except HTTPException:
            raise
        except (ValueError, AiSalesOutputError) as exc:
            _record_event(status="failed", started_at=started_at, action=action, error=exc)
            flash(str(exc))
        except Exception as exc:
            _record_event(status="failed", started_at=started_at, action=action, error=exc)
            flash("操作失败，数据未被标记为成功，请稍后重试。")
        return redirect(url_for(redirect_endpoint, **dict(redirect_values or {})))

    def _campaign(service: object, campaign_id: int) -> dict[str, Any]:
        try:
            campaign = service.get_campaign(int(campaign_id))
        except RecordNotFoundError:
            abort(404)
        if not isinstance(campaign, Mapping):
            abort(404)
        return dict(campaign)

    def _company(service: object, company_id: int) -> dict[str, Any]:
        try:
            company = service.get_company(int(company_id))
        except RecordNotFoundError:
            abort(404)
        if not isinstance(company, Mapping):
            abort(404)
        return dict(company)

    def _company_summary(service: object, company_id: int) -> dict[str, Any]:
        getter = getattr(service, "get_company_summary", None)
        try:
            company = getter(int(company_id)) if callable(getter) else _company(service, company_id)
        except RecordNotFoundError:
            abort(404)
        if not isinstance(company, Mapping):
            abort(404)
        return dict(company)

    def _company_summaries(service: object) -> list[dict[str, Any]]:
        lister = getattr(service, "list_company_summaries", None)
        items = lister() if callable(lister) else service.list_companies()
        return [dict(item) for item in items if isinstance(item, Mapping)]

    def _validated_company_evidence_ids(service: object, company_id: int) -> tuple[int, ...]:
        requested = _form_ids("evidence_ids")
        if not requested:
            return ()
        items = _invoke_supported(service, "list_evidence", company_id=company_id, limit=500)
        allowed = {int(item.get("id") or 0) for item in items if isinstance(item, Mapping)}
        if set(requested) - allowed:
            raise ValueError("evidence_ids 包含不属于该客户的证据。")
        return requested

    @blueprint.before_request
    def _protect_posts():
        _actor()
        # Customer contacts, drafts, CRM notes and suppressions belong to the
        # sales workgroup.  Portal authentication alone must not expose them to
        # unrelated departments; admins retain oversight access.
        if not (_is_admin() or _is_sales()):
            abort(403)
        if request.method == "POST":
            request.max_content_length = 128 * 1024
            if request.content_length is not None and request.content_length > request.max_content_length:
                abort(413, description="AI 外贸开发表单内容过大。")
            _require_csrf()

    @blueprint.after_request
    def _private_response(response):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        return response

    @blueprint.get("")
    def home():
        service = _service()
        global_pause = _global_pause_view(service.get_global_pause())
        return _render(
            "overview",
            {
                "stats": service.overview_stats(),
                "global_pause": global_pause,
                "recent_campaigns": [_campaign_view(item) for item in service.list_campaigns()[:8]],
                "recent_audit": (
                    list(_invoke_supported(service, "list_audit_events", limit=12))[:12]
                    if _is_admin()
                    else []
                ),
            },
        )

    @blueprint.get("/campaigns")
    def campaigns():
        return _render(
            "campaigns",
            {"campaigns": [_campaign_view(item) for item in _service().list_campaigns()]},
        )

    @blueprint.get("/companies")
    def companies():
        service = _service()
        return _render(
            "companies",
            {
                "companies": [_company_view(item) for item in _company_summaries(service)],
                "campaigns": [_campaign_view(item) for item in service.list_campaigns()],
            },
        )

    @blueprint.get("/companies/<int:company_id>")
    def company_detail(company_id: int):
        service = _service()
        company = _company_summary(service, company_id)
        return _render(
            "company_detail",
            {
                "company": _company_view(company),
                "campaigns": [_campaign_view(item) for item in service.list_campaigns()],
                "evidence": list(_invoke_supported(service, "list_evidence", company_id=company_id, limit=500)),
                "contacts": list(_invoke_supported(service, "list_contacts", company_id=company_id, limit=200)),
                "recommendations": list(
                    _invoke_supported(service, "list_recommendations", company_id=company_id, limit=200)
                ),
                "drafts": [
                    _draft_view(item)
                    for item in _invoke_supported(service, "list_email_drafts", company_id=company_id)
                ],
                "crm_activities": list(_invoke_supported(service, "list_crm_activities", company_id=company_id)),
            },
        )

    @blueprint.get("/products")
    def products():
        return _render(
            "products",
            {"products": [_product_view(item) for item in _service().list_product_profiles()]},
        )

    @blueprint.get("/emails")
    def email_drafts():
        service = _service()
        return _render(
            "email_drafts",
            {
                "drafts": [_draft_view(item) for item in service.list_email_drafts()],
                "campaigns": [_campaign_view(item) for item in service.list_campaigns()],
                "companies": [_company_view(item) for item in _company_summaries(service)],
            },
        )

    @blueprint.get("/queue")
    def queue():
        service = _service()
        return _render(
            "queue",
            {
                "messages": list(_invoke_supported(service, "list_outbound_messages")),
                "global_pause": _global_pause_view(service.get_global_pause()),
                "sending_enabled": False,
                "scheduler_enabled": False,
            },
        )

    @blueprint.get("/crm")
    def crm():
        service = _service()
        return _render(
            "crm",
            {
                "companies": [_company_view(item) for item in _company_summaries(service)],
                "activities": list(_invoke_supported(service, "list_crm_activities")),
            },
        )

    @blueprint.get("/suppressions")
    def suppressions():
        return _render(
            "suppressions",
            {"suppressions": [_suppression_view(item) for item in _service().list_suppressions()]},
        )

    @blueprint.get("/audit")
    def audit():
        _require_admin()
        return _render("audit", {"events": list(_invoke_supported(_service(), "list_audit_events", limit=500))})

    @blueprint.post("/campaigns")
    def create_campaign():
        _require_writer()

        def action():
            owner_user_id = _form_int("owner_user_id", minimum=1)
            if not _is_admin():
                owner_user_id = _actor_id()
            country_code = _first_form_text("country_code", "country", required=True, limit=8).upper()
            country_name = _first_form_text("country_name", limit=120)
            if "country" in request.form and "country_code" not in request.form:
                country_name = country_name or str(request.form.get("country") or "").strip()
            return _service().create_campaign(
                name=_bounded_form_text("name", required=True, limit=240),
                country_code=country_code,
                country_name=country_name,
                target_customer_type=_first_form_text(
                    "target_customer_type", "customer_type", required=True, limit=240
                ),
                target_industry=_bounded_form_text("target_industry", limit=240),
                product_direction=_bounded_form_text("product_direction", required=True, limit=1000),
                language=_bounded_form_text("language", limit=20) or "en",
                search_depth=_bounded_form_text("search_depth", limit=20) or "deep",
                score_threshold=_first_form_int(
                    "score_threshold", "min_score", minimum=70, maximum=100
                )
                or 70,
                daily_limit=_form_int("daily_limit", minimum=1, maximum=500) or 10,
                compliance_status=_bounded_form_text("compliance_status", limit=40) or "unconfirmed",
                sender_identity_ready=_form_bool("sender_identity_ready"),
                budget_available=_form_bool("budget_available"),
                owner_user_id=owner_user_id or _actor_id(),
                created_by_user_id=_actor_id(),
                idempotency_key=_bounded_form_text("idempotency_key", limit=128) or None,
            )

        return _mutation(
            "create_campaign",
            action,
            success_message="活动草稿已创建；自动搜索、发送和定时任务仍保持禁用。",
            redirect_endpoint="ai_sales_development.campaigns",
        )

    @blueprint.post("/campaigns/<int:campaign_id>")
    def update_campaign(campaign_id: int):
        service = _service()
        campaign = _campaign(service, campaign_id)
        _require_object_writer(campaign)

        def action():
            fields: dict[str, object] = {"automation_enabled": False}
            text_fields: tuple[tuple[str, tuple[str, ...], int], ...] = (
                ("name", ("name",), 240),
                ("country_code", ("country_code",), 8),
                ("country_name", ("country_name",), 120),
                ("target_customer_type", ("target_customer_type", "customer_type"), 240),
                ("target_industry", ("target_industry",), 240),
                ("product_direction", ("product_direction",), 1000),
                ("language", ("language",), 20),
                ("search_depth", ("search_depth",), 20),
                ("compliance_status", ("compliance_status",), 30),
            )
            for target, aliases, limit in text_fields:
                if any(alias in request.form for alias in aliases):
                    value = _first_form_text(*aliases, required=target in {"name", "country_code"}, limit=limit)
                    fields[target] = value.upper() if target == "country_code" else value
            if "score_threshold" in request.form or "min_score" in request.form:
                fields["score_threshold"] = _first_form_int(
                    "score_threshold", "min_score", required=True, minimum=70, maximum=100
                )
            if "daily_limit" in request.form:
                fields["daily_limit"] = _form_int("daily_limit", required=True, minimum=1, maximum=500)
            for field_name in ("sender_identity_ready", "budget_available"):
                if field_name in request.form:
                    fields[field_name] = _form_bool(field_name)
            if "owner_user_id" in request.form:
                owner_user_id = _form_int("owner_user_id", minimum=1)
                fields["owner_user_id"] = owner_user_id if _is_admin() else _actor_id()
            return service.update_campaign(
                campaign_id,
                expected_revision=_form_int("revision", minimum=1),
                actor_user_id=_actor_id(),
                **fields,
            )

        return _mutation(
            "update_campaign",
            action,
            success_message="活动已更新。",
            redirect_endpoint="ai_sales_development.campaigns",
        )

    @blueprint.post("/campaigns/<int:campaign_id>/submit")
    def submit_campaign(campaign_id: int):
        service = _service()
        _require_object_writer(_campaign(service, campaign_id))
        return _mutation(
            "submit_campaign",
            lambda: service.submit_campaign(
                campaign_id,
                expected_revision=_form_int("revision", minimum=1),
                actor_user_id=_actor_id(),
            ),
            success_message="活动已提交管理员审批。",
            redirect_endpoint="ai_sales_development.campaigns",
        )

    @blueprint.post("/campaigns/<int:campaign_id>/approve")
    def approve_campaign(campaign_id: int):
        _require_admin()
        service = _service()
        _campaign(service, campaign_id)
        return _mutation(
            "approve_campaign",
            lambda: service.approve_campaign(
                campaign_id,
                expected_revision=_form_int("revision", minimum=1),
                actor_user_id=_actor_id(),
            ),
            success_message="活动已批准；本版本仍不会执行真实搜索、邮件发送或定时任务。",
            redirect_endpoint="ai_sales_development.campaigns",
        )

    @blueprint.post("/campaigns/<int:campaign_id>/pause")
    def pause_campaign(campaign_id: int):
        service = _service()
        _require_object_writer(_campaign(service, campaign_id))
        return _mutation(
            "pause_campaign",
            lambda: service.pause_campaign(
                campaign_id,
                reason=_bounded_form_text("reason", required=True, limit=1000),
                expected_revision=_form_int("revision", minimum=1),
                actor_user_id=_actor_id(),
            ),
            success_message="活动已暂停。",
            redirect_endpoint="ai_sales_development.campaigns",
        )

    @blueprint.post("/campaigns/<int:campaign_id>/resume")
    def resume_campaign(campaign_id: int):
        service = _service()
        _require_object_writer(_campaign(service, campaign_id))
        return _mutation(
            "resume_campaign",
            lambda: service.resume_campaign(
                campaign_id,
                expected_revision=_form_int("revision", minimum=1),
                actor_user_id=_actor_id(),
            ),
            success_message="活动已恢复业务状态；自动执行能力仍保持禁用。",
            redirect_endpoint="ai_sales_development.campaigns",
        )

    @blueprint.post("/global-pause")
    def set_global_pause():
        _require_admin()
        paused = _form_bool("paused")
        if not paused and not _form_bool("confirm_resume"):
            abort(400, description="解除全局暂停需要显式确认。")
        return _mutation(
            "set_global_pause",
            lambda: _service().set_global_pause(
                paused=paused,
                reason=_bounded_form_text("reason", required=True, limit=1000),
                actor_user_id=_actor_id(),
            ),
            success_message="全局暂停状态已更新；真实发送能力仍未启用。",
            redirect_endpoint="ai_sales_development.home",
        )

    @blueprint.post("/companies")
    def create_company():
        _require_writer()

        def action():
            assigned_user_id = _first_form_int("assigned_user_id", "owner_user_id", minimum=1)
            if not _is_admin():
                assigned_user_id = _actor_id()
            service = _service()
            domain = _first_form_text("domain", limit=253)
            website = _first_form_text("website", "website_url", limit=1000)
            if not website and domain:
                website = f"https://{domain}"
            if not website:
                raise ValueError("请填写企业官网或规范化域名。")
            existing = _company_by_website(service, website)
            if existing is not None:
                _require_object_writer(existing)
            country_code = _first_form_text("country_code", limit=8).upper()
            country_alias = _first_form_text("country", limit=120)
            if not country_code and country_alias.isascii() and len(country_alias) in {2, 3}:
                country_code = country_alias.upper()
            if existing is not None:
                # This screen is an add/link form, not a revision-aware full
                # editor.  Reusing a domain may link the existing company to a
                # campaign, but must never blank its saved profile fields.
                company = dict(existing)
            else:
                company = service.upsert_company(
                    name=_bounded_form_text("name", required=True, limit=240),
                    website=website,
                    country_code=country_code,
                    city=_bounded_form_text("city", limit=120),
                    industry=_bounded_form_text("industry", limit=240),
                    company_type=_bounded_form_text("company_type", limit=120),
                    employee_range=_bounded_form_text("employee_range", limit=120),
                    revenue_range=_bounded_form_text("revenue_range", limit=120),
                    business_summary=_bounded_form_text("business_summary", limit=4000),
                    assigned_user_id=assigned_user_id,
                    notes=_bounded_form_text("notes", limit=4000),
                    actor_user_id=_actor_id(),
                    idempotency_key=_bounded_form_text("idempotency_key", limit=240) or None,
                )
            campaign_id = _form_int("campaign_id", minimum=1)
            if campaign_id:
                campaign = _campaign(service, campaign_id)
                _require_object_writer(campaign)
                service.link_company_to_campaign(
                    campaign_id=campaign_id,
                    company_id=int(company["id"]),
                    discovery_source="manual",
                    owner_user_id=_actor_id(),
                    actor_user_id=_actor_id(),
                )
            return company

        return _mutation(
            "create_company",
            action,
            success_message="客户已保存；未执行任何真实搜索。",
            redirect_endpoint="ai_sales_development.companies",
        )

    @blueprint.post("/companies/<int:company_id>/evidence")
    def add_evidence(company_id: int):
        service = _service()
        _require_object_writer(_company(service, company_id))
        fact_kind = {
            "source": "source_fact",
            "inference": "ai_inference",
            "human": "human_confirmed",
        }.get(_first_form_text("fact_kind", "kind", limit=40), _first_form_text("fact_kind", "kind", limit=40))
        return _mutation(
            "add_evidence",
            lambda: service.add_evidence(
                company_id=company_id,
                source_url=_bounded_form_text("source_url", required=True, limit=2000),
                title=_bounded_form_text("title", limit=500),
                supported_field=_bounded_form_text("supported_field", limit=240) or "manual_note",
                excerpt=_bounded_form_text("excerpt", required=True, limit=5000),
                fact_kind=fact_kind or "source_fact",
                source_kind=_bounded_form_text("source_kind", limit=40) or "manual",
                credibility=_first_form_text("credibility", "confidence", limit=20) or "medium",
                observed_at=_form_timestamp("observed_at"),
                has_conflict=_form_bool("has_conflict"),
                actor_user_id=_actor_id(),
                idempotency_key=_bounded_form_text("idempotency_key", limit=240) or None,
            ),
            success_message="证据已保存。",
            redirect_endpoint="ai_sales_development.company_detail",
            redirect_values={"company_id": company_id},
        )

    @blueprint.post("/companies/<int:company_id>/contacts")
    def upsert_contact(company_id: int):
        service = _service()
        _require_object_writer(_company(service, company_id))

        def action():
            email = _bounded_form_text("email", required=True, limit=320)
            existing = _contact_by_email(service, email)
            if existing is not None:
                if int(existing.get("company_id") or 0) != company_id:
                    raise ValueError("该邮箱已归属于另一家企业，请先处理企业去重。")
                raise ValueError("该联系人已存在；为避免部分表单覆盖原资料，本次未修改。")
            return service.upsert_contact(
                company_id=company_id,
                email=email,
                name=_bounded_form_text("name", limit=240),
                title=_first_form_text("title", "job_title", limit=240),
                department=_bounded_form_text("department", limit=240),
                contact_type=_bounded_form_text("contact_type", limit=40) or "named",
                verification_status=_bounded_form_text("verification_status", limit=40) or "unverified",
                source_url=_bounded_form_text("source_url", limit=2000),
                phone=_bounded_form_text("phone", limit=80),
                is_primary=_form_bool("is_primary"),
                actor_user_id=_actor_id(),
                idempotency_key=_bounded_form_text("idempotency_key", limit=240) or None,
            )

        return _mutation(
            "upsert_contact",
            action,
            success_message="联系人已保存。",
            redirect_endpoint="ai_sales_development.company_detail",
            redirect_values={"company_id": company_id},
        )

    @blueprint.post("/products")
    def upsert_product():
        _require_writer()
        service = _service()
        product_code = _bounded_form_text("product_code", required=True, limit=120)
        existing_product = _product_by_code(service, product_code)
        if existing_product is not None:
            abort(409, description="该产品编号已存在；为避免新增表单覆盖已审核资料，本次未修改。")
        requested_status = _bounded_form_text("review_status", limit=40)
        if not requested_status:
            requested_status = (
                str(existing_product.get("review_status") or "draft")
                if existing_product is not None
                else "draft"
            )
        if not _is_admin() and requested_status in {"approved", "disabled"}:
            abort(403, description="只有管理员可以审核或停用产品。")
        return _mutation(
            "upsert_product",
            lambda: service.upsert_product_profile(
                product_code=product_code,
                name_zh=_bounded_form_text("name_zh", limit=240),
                name_en=_bounded_form_text("name_en", limit=240),
                external_product_id=_form_int("external_product_id", minimum=1),
                category=_bounded_form_text("category", limit=240),
                keywords=_form_csv("keywords"),
                exclude_words=_form_csv("exclude_words"),
                target_industries=_form_csv("target_industries"),
                customer_types=_form_csv("customer_types"),
                use_cases=_form_csv("use_cases") or _form_csv("application_scenarios"),
                specs=_bounded_form_text("specs", limit=4000),
                moq=_bounded_form_text("moq", limit=500),
                lead_time=_bounded_form_text("lead_time", limit=500),
                certifications=_bounded_form_text("certifications", limit=1000),
                sales_countries=_form_csv("sales_countries"),
                description=_bounded_form_text("description", limit=6000),
                review_status=requested_status if _is_admin() else "pending_review",
                actor_user_id=_actor_id(),
                idempotency_key=_bounded_form_text("idempotency_key", limit=240) or None,
            ),
            success_message="产品资料已保存；只有管理员审核通过后 AI 才能引用。",
            redirect_endpoint="ai_sales_development.products",
        )

    @blueprint.post("/products/<int:product_id>/review")
    def review_product(product_id: int):
        _require_admin()

        decision = (
            _bounded_form_text("review_status", limit=40)
            or _bounded_form_text("decision", limit=40)
        ).lower()
        if decision not in {"approved", "draft", "rejected"}:
            abort(400, description="产品审核决定无效。")
        return _mutation(
            "review_product",
            lambda: _service().review_product(
                product_id,
                approved=decision == "approved",
                expected_revision=_form_int("revision", minimum=1),
                actor_user_id=_actor_id(),
            ),
            success_message="产品审核状态已更新。",
            redirect_endpoint="ai_sales_development.products",
        )

    @blueprint.post("/companies/<int:company_id>/analyze")
    def analyze_company(company_id: int):
        service = _service()
        company = _company(service, company_id)
        _require_object_writer(company)
        campaign_id = _form_int("campaign_id", minimum=1)
        if campaign_id is None:
            campaign_options = list(service.list_campaigns())
            if len(campaign_options) != 1:
                flash("请选择一个已关联活动后再生成结构化画像。")
                return redirect(url_for("ai_sales_development.company_detail", company_id=company_id))
            campaign_id = int(campaign_options[0]["id"])
        contact_id = _form_int("contact_id", minimum=1)
        if contact_id is None:
            contact_options = list(
                _invoke_supported(service, "list_contacts", company_id=company_id, limit=200)
            )
            primary = [item for item in contact_options if bool(item.get("is_primary"))]
            candidates = primary or contact_options
            if len(candidates) != 1:
                flash("请先选择或设置一个主联系人，再生成 0/3/7/14 草稿。")
                return redirect(url_for("ai_sales_development.company_detail", company_id=company_id))
            contact_id = int(candidates[0]["id"])
        campaign = _campaign(service, campaign_id)
        _require_object_writer(campaign)

        def action():
            context = service.build_ai_context(campaign_id=campaign_id, company_id=company_id)
            if not isinstance(context, Mapping):
                raise ValueError("画像上下文不可用。")
            if not evidence_items(context):
                raise ValueError("请先保存至少一条可追溯证据，再生成画像或草稿。")
            if not approved_products(context):
                raise ValueError("没有已审核产品，不能生成产品推荐或邮件草稿。")
            allowed_contact_ids = {
                int(item.get("id") or 0)
                for item in _invoke_supported(service, "list_contacts", company_id=company_id, limit=200)
                if isinstance(item, Mapping)
            }
            if contact_id not in allowed_contact_ids:
                raise ValueError("联系人不属于当前客户。")
            selected_contact = next(
                (
                    dict(item)
                    for item in _invoke_supported(
                        service, "list_contacts", company_id=company_id, limit=200
                    )
                    if isinstance(item, Mapping) and int(item.get("id") or 0) == contact_id
                ),
                None,
            )
            if selected_contact is None:
                raise ValueError("联系人不属于当前客户。")
            context = dict(context)
            context["selected_contact"] = selected_contact

            # An unchecked browser checkbox is omitted from form data.  Missing
            # therefore means "do not send customer data to the external AI",
            # never implicit consent.
            use_ai = _form_bool("use_ai")
            use_local_fallback = _form_bool("use_local_fallback")
            if not use_ai:
                if not use_local_fallback:
                    raise ValueError("请选择 DeepSeek 结构化分析或明确的本地安全草稿 fallback。")
                messages = _draft_messages_for_store(
                    build_local_safe_sequence(context),
                    generation_source="local_safe_fallback",
                )
                return service.replace_email_sequence(
                    campaign_id=campaign_id,
                    company_id=company_id,
                    contact_id=contact_id,
                    messages=messages,
                    language="en",
                    actor_user_id=_actor_id(),
                )

            ai_ready, ai_reason = deps.assistant_ready_status()
            if not ai_ready:
                if use_local_fallback:
                    messages = _draft_messages_for_store(
                        build_local_safe_sequence(context),
                        generation_source="local_safe_fallback",
                    )
                    return service.replace_email_sequence(
                        campaign_id=campaign_id,
                        company_id=company_id,
                        contact_id=contact_id,
                        messages=messages,
                        language="en",
                        actor_user_id=_actor_id(),
                    )
                raise ValueError(str(ai_reason or "DeepSeek 尚未配置，未生成或保存 AI 结果。"))

            if not bool(campaign.get("budget_available")):
                if use_local_fallback:
                    messages = _draft_messages_for_store(
                        build_local_safe_sequence(context),
                        generation_source="local_safe_fallback",
                    )
                    return service.replace_email_sequence(
                        campaign_id=campaign_id,
                        company_id=company_id,
                        contact_id=contact_id,
                        messages=messages,
                        language="en",
                        actor_user_id=_actor_id(),
                    )
                raise ValueError("活动预算开关未确认，拒绝调用外部 AI。")

            from openai import OpenAI

            base_url = str(deps.assistant_base_url() or "").strip()
            if not base_url or urlsplit(base_url).scheme.lower() != "https":
                raise ValueError("外部 AI 地址必须明确配置为 HTTPS，未发送企业数据或 API Key。")
            api_key = str(deps.assistant_api_key() or "").strip()
            model = str(deps.assistant_model() or "").strip()
            if not api_key or not model:
                raise ValueError("外部 AI 的 API Key 或模型未配置完整。")

            analysis_key = (campaign_id, company_id)
            with analysis_lock:
                if analysis_key in analysis_inflight:
                    raise ValueError("该客户正在生成结构化结果，请勿重复提交。")
                analysis_inflight.add(analysis_key)
            lease_token: str | None = None
            try:
                lease_token = service.acquire_ai_analysis_lease(
                    campaign_id=campaign_id,
                    company_id=company_id,
                    actor_user_id=_actor_id(),
                )
                messages_for_model = build_ai_messages(context)
                client = OpenAI(
                    api_key=api_key,
                    base_url=base_url or None,
                    timeout=60.0,
                    max_retries=1,
                )
                response = client.chat.completions.create(
                    model=model,
                    messages=messages_for_model,
                    temperature=0.1,
                    response_format={"type": "json_object"},
                )
                raw_answer = deps.assistant_extract_chat_text(response)
                validated = validate_ai_result(raw_answer, context)
                score_evidence_ids = sorted(
                    {
                        int(evidence_id)
                        for item in validated.score_dimensions.values()
                        for evidence_id in item.get("evidence_ids", [])
                    }
                )
                saved = service.apply_ai_analysis(
                    campaign_id=campaign_id,
                    company_id=company_id,
                    contact_id=contact_id,
                    profile=validated.profile,
                    scores=validated.scores,
                    score_rationale=validated.score_rationale,
                    score_evidence_ids=score_evidence_ids,
                    recommendations=validated.recommendations,
                    messages=validated.messages,
                    confidence=validated.confidence,
                    provider=deps.assistant_provider_name(),
                    model=model,
                    language=str(campaign.get("language") or "en"),
                    actor_user_id=_actor_id(),
                    expected_company_revision=_form_int("company_revision", minimum=1),
                )
            finally:
                if lease_token:
                    try:
                        service.release_ai_analysis_lease(
                            campaign_id=campaign_id,
                            company_id=company_id,
                            lease_token=lease_token,
                            actor_user_id=_actor_id(),
                        )
                    except Exception:
                        # The bounded durable lease expires automatically; a
                        # cleanup failure must not turn a committed analysis
                        # into an apparent model/persistence failure.
                        pass
                with analysis_lock:
                    analysis_inflight.discard(analysis_key)
            try:
                deps.log_ai_event(
                    deps.ensure_analytics_db(),
                    actor=deps.current_actor(),
                    channel="ai_sales_development",
                    model=model,
                    provider_ready=True,
                    prompt_text="",
                    answer_text="",
                    response_id="",
                    metadata={
                        "company_id": company_id,
                        "campaign_id": campaign_id,
                        "total_score": validated.total_score,
                        "evidence_count": len(evidence_items(context)),
                        "approved_product_count": len(approved_products(context)),
                        "output_validated": True,
                        "raw_content_logged": False,
                    },
                )
            except Exception:
                pass
            return saved

        return _mutation(
            "analyze_company",
            action,
            success_message="已保存结构化结果或明确的本地安全草稿；所有邮件仍是人工待审草稿，未发送。",
            redirect_endpoint="ai_sales_development.company_detail",
            redirect_values={"company_id": company_id},
        )

    @blueprint.post("/drafts/<int:draft_id>")
    def save_email_draft(draft_id: int):
        service = _service()
        draft = service.get_email_draft(draft_id)
        company_id = int(draft.get("company_id") or 0)
        campaign_id = int(draft.get("campaign_id") or 0)
        contact_id = int(draft.get("contact_id") or 0)
        sequence_day = int(draft.get("sequence_day") or 0)
        if min(company_id, campaign_id, contact_id) <= 0 or sequence_day not in {0, 3, 7, 14}:
            abort(409, description="邮件草稿关联数据不完整，未保存。")
        _require_object_writer(_company(service, company_id))
        _require_object_writer(_campaign(service, campaign_id))

        def action():
            body = _first_form_text("body", "body_text", required=True, limit=30_000)
            existing_locks = draft.get("locked_sections")
            locked_sections = [
                str(section)
                for section in existing_locks
                if isinstance(existing_locks, list) and isinstance(section, str) and section
            ] if isinstance(existing_locks, list) else []
            if _form_bool("human_locked"):
                # The service verifies every locked literal remains in future
                # revisions.  Chunking keeps each item within its 4,000-char
                # limit while effectively preserving the human-edited body.
                locked_sections.extend(body[index:index + 4_000] for index in range(0, len(body), 4_000))
            locked_sections = list(dict.fromkeys(locked_sections))
            revision = _form_int("revision", minimum=1)
            if revision is None:
                revision = int(draft.get("revision") or 0) or None
            return service.save_email_draft(
                campaign_id=campaign_id,
                company_id=company_id,
                contact_id=contact_id,
                sequence_day=sequence_day,
                subject=_bounded_form_text("subject", required=True, limit=240),
                body=body,
                language=str(draft.get("language") or "en"),
                recommendation_id=(int(draft["recommendation_id"]) if draft.get("recommendation_id") else None),
                evidence_ids=tuple(int(item) for item in (draft.get("evidence_ids") or [])),
                locked_sections=locked_sections,
                generation_source="manual",
                status="draft",
                actor_user_id=_actor_id(),
                expected_revision=revision,
                idempotency_key=_bounded_form_text("idempotency_key", limit=240) or None,
            )

        return _mutation(
            "save_email_draft",
            action,
            success_message="邮件草稿已保存，未发送。",
            redirect_endpoint="ai_sales_development.email_drafts",
        )

    @blueprint.post("/drafts/<int:draft_id>/queue")
    def queue_email_draft(draft_id: int):
        _require_writer()
        # Deliberately no service mutation: SMTP and durable scheduler are not
        # wired in this MVP, so claiming that an item entered a send queue would
        # be misleading and could later trigger an unintended send.
        flash("真实 263 发送和定时任务尚未启用，本次未创建发送队列任务。")
        return redirect(url_for("ai_sales_development.email_drafts"))

    @blueprint.post("/companies/<int:company_id>/crm")
    def add_crm_activity(company_id: int):
        service = _service()
        company = _company(service, company_id)
        _require_object_writer(company)
        campaign_id = _form_int("campaign_id", minimum=1)
        if campaign_id:
            _require_object_writer(_campaign(service, campaign_id))
        assigned_to_user_id = _first_form_int("assigned_to_user_id", "owner_user_id", minimum=1)
        if not _is_admin():
            assigned_to_user_id = _actor_id()
        stage_aliases = {
            "qualified": "qualified_inquiry",
            "negotiating": "sample_negotiation",
            "invalid": "invalid_rejected",
        }
        current_stage = str(company.get("crm_stage") or "new")
        requested_stage = _first_form_text("to_stage", "stage", limit=80)
        target_stage = stage_aliases.get(requested_stage, requested_stage) or None
        requested_activity = _bounded_form_text("activity_type", limit=80).lower()
        activity_type = {
            "call": "follow_up",
            "email": "follow_up",
            "task": "follow_up",
        }.get(requested_activity, requested_activity)
        if not activity_type:
            activity_type = "stage_change" if target_stage and target_stage != current_stage else "note"
        if activity_type == "reply":
            # A reply is a stop condition first; its durable CRM stage cannot be
            # overridden by a stale/default select value from the browser.
            target_stage = "replied"
        elif activity_type != "stage_change" and target_stage == current_stage:
            target_stage = None
        note = _first_form_text("note", "content", limit=8_000)
        return _mutation(
            "add_crm_activity",
            lambda: service.add_crm_activity(
                company_id=company_id,
                activity_type=activity_type,
                campaign_id=campaign_id,
                note=note,
                from_stage=current_stage if target_stage is not None else None,
                to_stage=target_stage,
                next_action_at=_form_timestamp("next_action_at"),
                assigned_to_user_id=assigned_to_user_id,
                actor_user_id=_actor_id(),
                idempotency_key=_bounded_form_text("idempotency_key", limit=240) or None,
            ),
            success_message="CRM 动态已记录。",
            redirect_endpoint="ai_sales_development.company_detail",
            redirect_values={"company_id": company_id},
        )

    @blueprint.post("/suppressions")
    def add_suppression():
        _require_writer()
        scope_type = _bounded_form_text("scope_type", required=True, limit=40).lower()
        if scope_type not in {"email", "domain"}:
            abort(400, description="停止名单当前只支持邮箱或域名。")
        reason = _bounded_form_text("reason", required=True, limit=500)
        note = _bounded_form_text("note", limit=500)
        if note:
            reason = f"{reason}: {note}"
        return _mutation(
            "add_suppression",
            lambda: _service().add_suppression(
                scope_type=scope_type,
                value=_first_form_text("value", "scope_value", required=True, limit=500),
                reason=reason,
                source="manual",
                actor_user_id=_actor_id(),
                idempotency_key=_bounded_form_text("idempotency_key", limit=240) or None,
            ),
            success_message="停止名单已新增。",
            redirect_endpoint="ai_sales_development.suppressions",
        )

    @blueprint.post("/suppressions/<int:suppression_id>/deactivate")
    def deactivate_suppression(suppression_id: int):
        _require_admin()
        return _mutation(
            "deactivate_suppression",
            lambda: _service().deactivate_suppression(
                suppression_id,
                reason=_bounded_form_text("reason", limit=500) or "管理员人工停用停止记录",
                actor_user_id=_actor_id(),
            ),
            success_message="停止名单记录已停用。",
            redirect_endpoint="ai_sales_development.suppressions",
        )

    return blueprint


__all__ = ["AiSalesDevelopmentDeps", "create_ai_sales_development_blueprint"]
