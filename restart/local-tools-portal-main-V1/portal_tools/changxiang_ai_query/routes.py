"""Authenticated page route for Changxiang mirror questions."""

from __future__ import annotations

import hmac
import inspect
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, make_response, redirect, render_template, request

from .context import DeepSeekContextResolver, requires_previous_context, requires_context_without_history

from .service import (
    MAX_FIXED_SUMMARY_SOURCE_ROWS,
    MAX_QUESTION_LENGTH,
    ChangxiangAIQueryError,
    ChangxiangAIQueryService,
    DeepSeekIntentParser,
    QueryAnswer,
    QueryIntent,
)
from .general_agent import (
    DEFAULT_FLASH_MODEL,
    DEFAULT_PRO_MODEL,
    DeepSeekGeneralQueryAgent,
)
from .store import ConversationStore, present_messages
from .access import access_fingerprint, authorized_reader_factory
from .business_policy import PURCHASE_PLAN_POLICY_VERSION
from .freshness import answer_freshness, overview_freshness, present_answer_freshness


MAX_REQUEST_BYTES = 8 * 1024
FLASH_PARSE_REPAIR_CODES = frozenset(
    {"ai_invalid_json", "ai_contract_mismatch"}
)
FLASH_PARSE_PRO_FALLBACK_CODES = FLASH_PARSE_REPAIR_CODES | frozenset(
    {"ai_empty_response"}
)


@dataclass(frozen=True)
class ChangxiangAIQueryRouteDeps:
    state_dir: Path
    require_feature_access: Callable[[str, str], Any]
    request_next_target: Callable[[], str]
    base_template_context: Callable[[dict[str, object] | None], dict[str, object]]
    script_directory: Callable[[], dict[str, object]]
    csrf_token: Callable[[], str]
    assistant_ready_status: Callable[[], tuple[bool, str]]
    assistant_api_key: Callable[[], str]
    assistant_base_url: Callable[[], str]
    assistant_model: Callable[[], str]
    assistant_provider_name: Callable[[], str]
    now_provider: Callable[[], datetime]
    conversation_db_path: Path
    current_user_id: Callable[[], int | None]
    record_tool_run_event: Callable[..., None] | None = None
    intent_parser: Callable[[str], QueryIntent] | None = None
    service_factory: Callable[[Path], ChangxiangAIQueryService] = ChangxiangAIQueryService
    general_agent_factory: Callable[..., DeepSeekGeneralQueryAgent] = DeepSeekGeneralQueryAgent
    conversation_store_factory: Callable[[Path], ConversationStore] = ConversationStore
    context_resolver_factory: Callable[..., DeepSeekContextResolver] = DeepSeekContextResolver
    current_user_is_admin: Callable[[], bool] | None = None


def _administrator(deps: ChangxiangAIQueryRouteDeps) -> bool:
    try:
        return deps.current_user_is_admin is not None and deps.current_user_is_admin() is True
    except Exception:
        return False


def _query_factory(deps: ChangxiangAIQueryRouteDeps, factory, **kwargs):
    """Inject server-owned permissions into production readers and test doubles."""
    parameters = inspect.signature(factory).parameters
    if "reader_factory" in parameters or any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    ):
        kwargs["reader_factory"] = authorized_reader_factory(administrator=_administrator(deps))
    return factory(deps.state_dir, **kwargs)


def _history(deps: ChangxiangAIQueryRouteDeps, messages):
    administrator = _administrator(deps)
    presented = present_messages(
        messages, business_policy_version=PURCHASE_PLAN_POLICY_VERSION,
        access_policy_fingerprint=access_fingerprint(administrator), administrator=administrator,
    )
    # Error views predate result permission annotations. Only current, scoped
    # clarification text may become a model-visible pending question.
    return tuple({**item, "context_excluded": True} if (
        item.get("is_error") and not administrator
        and (item.get("result") or {}).get("access_policy_fingerprint") != access_fingerprint(administrator)
    ) else item for item in presented)


def _mirror_status(deps: ChangxiangAIQueryRouteDeps) -> dict[str, object]:
    try:
        overview = _query_factory(deps, deps.service_factory).overview
        parameters = inspect.signature(overview).parameters
        status = overview(now=deps.now_provider()) if "now" in parameters else overview()
        status = dict(status)
    except Exception:
        status = {"ready": False, "reason": "畅想活动镜像暂时无法读取。", "cutoff_label": "不可用"}
    status.setdefault("source_catalog", [])
    status.setdefault("source_freshness", overview_freshness(status["source_catalog"], now=deps.now_provider()))
    return status


def _guard(deps: ChangxiangAIQueryRouteDeps) -> Any | None:
    return deps.require_feature_access(
        "changxiang_mirror", deps.request_next_target()
    )


def _csrf_valid(deps: ChangxiangAIQueryRouteDeps) -> bool:
    expected = str(deps.csrf_token() or "")
    supplied = str(request.form.get("csrf_token") or "")
    return bool(
        expected
        and supplied
        and hmac.compare_digest(expected, supplied)
    )


def _record(
    deps: ChangxiangAIQueryRouteDeps,
    *,
    success: bool,
    duration_ms: int,
    code: str,
    intent: str = "",
    result: QueryAnswer | None = None,
    context_used: bool = False,
    context_shared: bool = False,
) -> None:
    if deps.record_tool_run_event is None:
        return
    try:
        deps.record_tool_run_event(
            tool_key="changxiang_ai_query",
            tool_name="畅想数据智能问答",
            source_kind="official_tool",
            status="success" if success else "failed",
            duration_ms=duration_ms,
            upload_count=0,
            output_names=[],
            error_message="" if success else code,
            metadata={
                "action": "read_only_ai_query",
                "intent": intent,
                "result": code,
                "verification_status": result.verification_status if result else "insufficient",
                "business_policy_version": result.business_policy_version if result else PURCHASE_PLAN_POLICY_VERSION,
                "mirror_read_only": True,
                "upstream_write": False,
                "raw_question_logged": False,
                "conversation_history_stored_locally": True,
                "conversation_context_used": context_used,
                "context_history_shared_with_ai": context_shared,
                "business_data_shared_with_ai": (
                    intent == "general_database_agent" or context_shared
                ),
                "model_route": result.model_route if result else "",
                "query_filters": list(result.query_filters) if result else [],
                "query_plan": list(result.query_plan) if result else [],
                "escalation_reason": result.escalation_reason if result else "",
                "first_token_ms": result.first_token_ms if result else 0,
                "total_duration_ms": result.total_duration_ms if result else duration_ms,
                "query_failure_count": result.query_failure_count if result else 0,
                "sql_generated": False,
                "query_contract": "structured_read_only_allowlist",
                "database_timeout_seconds": 8,
                "model_timeout_seconds": 45,
                "main_row_limit": 100,
                "detail_document_limit": 20,
                "fixed_summary_source_row_limit": MAX_FIXED_SUMMARY_SOURCE_ROWS,
                "complete_report": bool(result and result.intent in {"plan_sales_detail", "plan_product_ranking", "plan_business_ranking", "plan_sales_comparison", "next_delivery_products", "plan_fulfillment_history", "compound_business_report"}),
                "complete_report_document_limit": 25000,
                "complete_report_result_limit": 1000,
                "complete_report_timeout_seconds": 120,
            },
        )
    except Exception:
        return


def _page_context(
    deps: ChangxiangAIQueryRouteDeps,
    *,
    landing_page: bool = False,
    question: str = "",
    error: str = "",
    conversation_id: str = "",
    conversation_title: str = "",
    conversations: tuple[dict[str, object], ...] = (),
    messages: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    context = deps.base_template_context(deps.script_directory())
    ai_ready, ai_reason = deps.assistant_ready_status()
    mirror = _mirror_status(deps)
    context.update(
        {
            "is_landing_page": landing_page,
            "question": question,
            "query_error": error,
            "active_conversation_id": conversation_id,
            "active_conversation_title": conversation_title,
            "conversation_list": conversations,
            "conversation_messages": present_answer_freshness(
                _history(deps, messages), mirror["source_catalog"], now=deps.now_provider(),
            ),
            "query_max_length": MAX_QUESTION_LENGTH,
            "changxiang_ai_csrf_token": deps.csrf_token(),
            "ai_query_action": request.path,
            "ai_query_status": {
                "ready": ai_ready,
                "reason": ai_reason,
                "provider_name": deps.assistant_provider_name(),
                "model": deps.assistant_model(),
                "flash_model": DEFAULT_FLASH_MODEL,
                "pro_model": DEFAULT_PRO_MODEL,
            },
            "mirror_query_status": mirror,
        }
    )
    return context


def _render(
    deps: ChangxiangAIQueryRouteDeps,
    *,
    landing_page: bool = False,
    question: str = "",
    error: str = "",
    conversation_id: str = "",
    conversation_title: str = "",
    conversations: tuple[dict[str, object], ...] = (),
    messages: tuple[dict[str, object], ...] = (),
    status: int = 200,
):
    response = make_response(
        render_template(
            "changxiang_ai_query.html",
            **_page_context(
                deps,
                landing_page=landing_page,
                question=question,
                error=error,
                conversation_id=conversation_id,
                conversation_title=conversation_title,
                conversations=conversations,
                messages=messages,
            ),
        ),
        status,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _user_id(deps: ChangxiangAIQueryRouteDeps) -> int:
    user_id = deps.current_user_id()
    if user_id is None:
        raise ChangxiangAIQueryError(
            "登录状态已失效，请重新登录后打开对话。",
            code="login_required",
        )
    return int(user_id)


def _delete_error(message: str, status: int):
    response = make_response(message, status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _error_presentation(error: ChangxiangAIQueryError) -> dict[str, str]:
    """Return actionable UI copy without weakening the evidence boundary."""

    code = str(error.code or "query_error")
    if code in {"context_ambiguous", "query_clarification_needed"}:
        title = "需要确认你指的是哪一项"
        hint = "直接补充客户、订单号或产品名即可继续，当前对话记录仍然保留。"
    elif code == "unsupported_intent":
        title = "超出只读镜像范围"
        hint = "可以改问畅想镜像中的订单、产品、客户、采购、库存、交期或出运数据。"
    elif code in {
        "ai_empty_response",
        "ai_invalid_json",
        "ai_contract_mismatch",
        "agent_contract_mismatch",
        "agent_step_limit",
    }:
        title = "问题理解没有完成"
        hint = "系统已尝试自动修正和 Pro 兜底；可补充订单号、客户、产品或时间范围后继续。"
    elif code in {"ai_not_ready", "ai_request_failed", "context_request_failed"}:
        title = "AI 服务暂时没有完成解析"
        hint = "稍后可直接重试；本次没有写入畅想正式版或独立镜像。"
    elif code == "source_access_denied":
        title = "当前账号没有这类资料的权限"
        hint = "问答与畅想镜像使用相同的资料权限，可联系管理员确认授权。"
    elif code.startswith("source_") or code == "query_timeout":
        title = "镜像数据暂时无法完成核验"
        hint = "可以缩小到具体单据、客户、产品或时间范围后重试。"
    else:
        title = "查询没有完成"
        hint = "根据上面的具体原因补充一个条件后即可继续追问。"
    return {
        "error_code": code,
        "error_title": title,
        "error_hint": hint,
    }


def _conversation_page(
    deps: ChangxiangAIQueryRouteDeps,
    *,
    user_id: int,
    conversation_id: str = "",
    new_conversation: bool = False,
    question: str = "",
    error: str = "",
    status: int = 200,
):
    store = deps.conversation_store_factory(deps.conversation_db_path)
    conversations = store.list_conversations(user_id=user_id)
    active_id = ""
    active_title = ""
    if not new_conversation:
        requested = str(conversation_id or "").strip()
        if requested:
            conversation = store.get_conversation(
                user_id=user_id,
                conversation_id=requested,
            )
            if conversation is None:
                return _render(
                    deps,
                    question=question,
                    error="没有找到这条对话，或你没有查看权限。",
                    conversations=conversations,
                    status=404,
                )
            active_id = str(conversation["id"])
            active_title = str(conversation["title"])
    messages = (
        store.list_messages(user_id=user_id, conversation_id=active_id)
        if active_id
        else ()
    )
    return _render(
        deps,
        question=question,
        error=error,
        conversation_id=active_id,
        conversation_title=active_title,
        conversations=conversations,
        messages=messages,
        status=status,
    )


def changxiang_ai_query(deps: ChangxiangAIQueryRouteDeps):
    guard = _guard(deps)
    if guard is not None:
        return guard
    try:
        user_id = _user_id(deps)
    except ChangxiangAIQueryError as exc:
        return _render(deps, error=str(exc), status=401)
    if request.method == "GET":
        requested_conversation_id = str(
            request.args.get("conversation") or ""
        ).strip()
        new_conversation = str(request.args.get("new") or "") == "1"
        if not requested_conversation_id and not new_conversation:
            return _render(deps, landing_page=True)
        return _conversation_page(
            deps,
            user_id=user_id,
            conversation_id=requested_conversation_id,
            new_conversation=new_conversation,
        )

    started = time.monotonic()
    question = str(request.form.get("question") or "").strip()
    conversation_id = str(request.form.get("conversation_id") or "").strip()
    intent_name = ""
    result: QueryAnswer | None = None
    parser_first_token_ms = 0
    parser_total_duration_ms = 0
    parser_repaired = False
    parser_pro_rescued = False
    parser_escalation_reason = ""
    context_used = False
    context_shared = False
    stored_turn = False
    store = deps.conversation_store_factory(deps.conversation_db_path)
    try:
        if request.content_length is not None and request.content_length > MAX_REQUEST_BYTES:
            raise ChangxiangAIQueryError(
                "问题请求内容过大。", code="payload_too_large"
            )
        if set(request.form) != {"csrf_token", "conversation_id", "question"}:
            raise ChangxiangAIQueryError(
                "问题请求字段与安全契约不一致。", code="request_contract"
            )
        if not _csrf_valid(deps):
            raise ChangxiangAIQueryError(
                "页面安全令牌已失效，请刷新后重试。", code="csrf"
            )
        if not question:
            raise ChangxiangAIQueryError(
                "请先输入要查询的问题。", code="question_required"
            )
        if len(question) > MAX_QUESTION_LENGTH or any(
            ord(character) < 32 for character in question
        ):
            raise ChangxiangAIQueryError(
                f"问题不能超过 {MAX_QUESTION_LENGTH} 个字符，且不能包含控制字符。",
                code="question_invalid",
            )
        ready, reason = deps.assistant_ready_status()
        if not ready:
            raise ChangxiangAIQueryError(
                reason or "DeepSeek 尚未配置完成。", code="ai_not_ready"
            )
        previous_messages = _history(deps, store.list_messages(
            user_id=user_id,
            conversation_id=conversation_id,
        ))
        try:
            conversation_id = store.start_turn(
                user_id=user_id,
                conversation_id=conversation_id,
                question=question,
                now=deps.now_provider(),
            )
        except LookupError as exc:
            raise ChangxiangAIQueryError(
                "没有找到这条对话，或你没有继续提问的权限。",
                code="conversation_not_found",
            ) from exc
        stored_turn = True
        query_question = question
        context_rewrite = None
        if not previous_messages and requires_context_without_history(question):
            raise ChangxiangAIQueryError("这句追问缺少上一轮，请补充客户、产品、时间或完整问题。", code="context_ambiguous")
        if previous_messages:
            context_shared = True
            context_resolver = deps.context_resolver_factory(
                api_key=deps.assistant_api_key(),
                base_url=deps.assistant_base_url(),
                model=DEFAULT_FLASH_MODEL,
                pro_model=DEFAULT_PRO_MODEL,
            )
            try:
                resolve_parameters = inspect.signature(context_resolver.resolve).parameters
                now_kwargs = {"now": deps.now_provider()} if ("now" in resolve_parameters or any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in resolve_parameters.values()
                )) else {}
                context_rewrite = context_resolver.resolve(
                    question,
                    messages=previous_messages,
                    **now_kwargs,
                )
            except ChangxiangAIQueryError:
                if requires_previous_context(question, messages=previous_messages):
                    raise
                context_rewrite = None
            if context_rewrite is not None:
                context_used = context_rewrite.used_context
                query_question = (
                    context_rewrite.standalone_question
                    if context_used
                    else question
                )
                if context_resolver.last_first_token_ms:
                    parser_first_token_ms = context_resolver.last_first_token_ms
                parser_total_duration_ms += context_resolver.last_total_duration_ms
        if deps.intent_parser is None:
            parser = DeepSeekIntentParser(
                api_key=deps.assistant_api_key(),
                base_url=deps.assistant_base_url(),
                model=DEFAULT_FLASH_MODEL,
            )
            try:
                intent = parser.parse(query_question)
            except ChangxiangAIQueryError as first_parse_error:
                parser_first_token_ms = (
                    parser_first_token_ms or parser.last_first_token_ms
                )
                parser_total_duration_ms += parser.last_total_duration_ms
                final_parse_error = first_parse_error
                if first_parse_error.code in FLASH_PARSE_REPAIR_CODES:
                    repair_parser = DeepSeekIntentParser(
                        api_key=deps.assistant_api_key(),
                        base_url=deps.assistant_base_url(),
                        model=DEFAULT_FLASH_MODEL,
                        repair_instruction=str(first_parse_error),
                    )
                    try:
                        intent = repair_parser.parse(query_question)
                    except ChangxiangAIQueryError as repair_error:
                        final_parse_error = repair_error
                    else:
                        parser_repaired = True
                    parser_first_token_ms = (
                        parser_first_token_ms
                        or repair_parser.last_first_token_ms
                    )
                    parser_total_duration_ms += repair_parser.last_total_duration_ms
                if (
                    not parser_repaired
                    and final_parse_error.code == "unsupported_intent"
                ):
                    pro_parser = DeepSeekIntentParser(
                        api_key=deps.assistant_api_key(),
                        base_url=deps.assistant_base_url(),
                        model=DEFAULT_PRO_MODEL,
                        repair_instruction=(
                            "Flash 将问题判断为镜像范围外。请由 Pro 重新判断自然语言、"
                            "外贸口语、简称和省略表达；如果能从独立镜像回答，返回固定意图"
                            "或 general_database_agent。只有明确写入Q8、镜像外数据或无关问题"
                            "才能返回 unsupported。"
                        ),
                    )
                    try:
                        intent = pro_parser.parse(query_question)
                    except ChangxiangAIQueryError as pro_parse_error:
                        final_parse_error = pro_parse_error
                    else:
                        parser_pro_rescued = True
                        parser_escalation_reason = (
                            "Flash 将自然语言判断为范围外，Pro 已复核为镜像只读问题"
                        )
                    parser_first_token_ms = (
                        parser_first_token_ms or pro_parser.last_first_token_ms
                    )
                    parser_total_duration_ms += pro_parser.last_total_duration_ms
                if not parser_repaired and not parser_pro_rescued:
                    if final_parse_error.code == "unsupported_intent":
                        # Flash and Pro both classified this as an explicit
                        # write/Q8, mirror-external or unrelated request.
                        raise final_parse_error
                    elif final_parse_error.code in FLASH_PARSE_PRO_FALLBACK_CODES:
                        intent = QueryIntent("general_database_agent")
                        parser_escalation_reason = (
                            "Flash 意图解析未通过安全契约："
                            + final_parse_error.code
                        )
                    else:
                        raise final_parse_error
            else:
                parser_first_token_ms = (
                    parser_first_token_ms or parser.last_first_token_ms
                )
                parser_total_duration_ms += parser.last_total_duration_ms
        else:
            intent = deps.intent_parser(query_question)
        intent_name = intent.intent
        if intent.intent == "general_database_agent":
            result = _query_factory(
                deps, deps.general_agent_factory,
                api_key=deps.assistant_api_key(),
                base_url=deps.assistant_base_url(),
                model=deps.assistant_model(),
                flash_model=DEFAULT_FLASH_MODEL,
                pro_model=DEFAULT_PRO_MODEL,
                initial_escalation_reason=parser_escalation_reason,
            ).answer(query_question, now=deps.now_provider())
        else:
            try:
                result = _query_factory(deps, deps.service_factory).answer(
                    intent,
                    now=deps.now_provider(),
                )
            except ChangxiangAIQueryError as fixed_query_error:
                if fixed_query_error.code not in {"business_route_required", "unsupported_intent"}:
                    raise
                result = _query_factory(
                    deps, deps.general_agent_factory,
                    api_key=deps.assistant_api_key(),
                    base_url=deps.assistant_base_url(),
                    model=deps.assistant_model(),
                    flash_model=DEFAULT_FLASH_MODEL,
                    pro_model=DEFAULT_PRO_MODEL,
                    initial_escalation_reason=(
                        "数据库固定口径首次查询失败：" + fixed_query_error.code
                    ),
                ).answer(query_question, now=deps.now_provider())
                intent_name = "general_database_agent"
                result = replace(
                    result,
                    first_token_ms=parser_first_token_ms or result.first_token_ms,
                )
                intent_filters = ()
            else:
                intent_filters = tuple(
                    f"{name}={value}"
                    for name, value in {
                        "keycode": intent.keycode,
                        "order_no": intent.order_no,
                        "customer": intent.customer,
                        "supplier": intent.supplier,
                        "days": intent.days,
                        "lookback_days": intent.lookback_days,
                        "lookahead_days": intent.lookahead_days,
                    }.items()
                    if value not in ("", 0)
                )
                result = replace(
                    result,
                    model_route=(
                        f"Flash → Pro理解（{DEFAULT_PRO_MODEL}）→ 数据库固定口径"
                        if parser_pro_rescued
                        else (
                            f"Flash 自纠（{DEFAULT_FLASH_MODEL}，非思考）→ 数据库固定口径"
                            if parser_repaired
                            else f"Flash（{DEFAULT_FLASH_MODEL}，非思考）→ 数据库固定口径"
                        )
                    ),
                    query_filters=intent_filters or ("按问题对应的固定业务口径筛选",),
                    query_plan=(
                        *(
                            ("Flash 首轮意图字段未通过契约，已自动修正",)
                            if parser_repaired
                            else ()
                        ),
                        *(
                            ("Flash 范围判断由 Pro 重新理解并确认可读镜像",)
                            if parser_pro_rescued
                            else ()
                        ),
                        (
                            f"Pro 复核为 {intent.intent}"
                            if parser_pro_rescued
                            else f"Flash 识别为 {intent.intent}"
                        ),
                        "独立镜像数据库固定口径计算",
                    ),
                    escalation_reason=(
                        parser_escalation_reason
                        or (
                            "Flash 首轮意图字段未通过契约，第二轮已修正"
                            if parser_repaired
                            else ""
                        )
                    ),
                    first_token_ms=parser_first_token_ms,
                    total_duration_ms=parser_total_duration_ms,
                    query_failure_count=(
                        1 if parser_repaired or parser_pro_rescued else 0
                    ),
                )
        result = replace(
            result,
            business_policy_version=PURCHASE_PLAN_POLICY_VERSION,
            first_token_ms=parser_first_token_ms or result.first_token_ms,
            total_duration_ms=int((time.monotonic() - started) * 1_000),
        )
        if context_rewrite is not None and context_rewrite.used_context:
            context_model_route = (
                context_rewrite.model_route
                or f"Flash（{DEFAULT_FLASH_MODEL}，非思考）"
            )
            result = replace(
                result,
                model_route=f"{context_model_route} 上下文承接 → {result.model_route}",
                query_plan=(
                    "读取本次对话最近记录并消解业务对象、时间范围、指标和分组维度",
                    *(
                        "语义来源：" + item
                        for item in context_rewrite.semantic_provenance
                    ),
                    *result.query_plan,
                ),
            )
        elapsed = int((time.monotonic() - started) * 1000)
        result_view = result.as_view()
        result_view["resolved_question"] = query_question
        source_catalog = _mirror_status(deps)["source_catalog"]
        result_view["source_freshness"] = answer_freshness(
            result_view, source_catalog, now=deps.now_provider(),
        )
        result_view["access_policy_fingerprint"] = access_fingerprint(_administrator(deps))
        for section in result_view.get("report_sections", ()):
            child = section.get("result")
            if isinstance(child, dict):
                child["resolved_question"] = str(section.get("question") or "")
                child.setdefault("access_policy_fingerprint", result_view["access_policy_fingerprint"])
                child["source_freshness"] = answer_freshness(child, source_catalog, now=deps.now_provider())
        store.append_assistant(
            user_id=user_id,
            conversation_id=conversation_id,
            content=result.answer,
            result=result_view,
            now=deps.now_provider(),
        )
        _record(
            deps,
            success=result.verification_status == "verified",
            duration_ms=elapsed,
            code="answered" if result.verification_status == "verified" else result.verification_status,
            intent=intent_name,
            result=result,
            context_used=context_used,
            context_shared=context_shared,
        )
        return redirect(f"{request.path}?conversation={conversation_id}", code=303)
    except ChangxiangAIQueryError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        _record(
            deps,
            success=False,
            duration_ms=elapsed,
            code=exc.code,
            intent=intent_name,
            context_used=context_used,
            context_shared=context_shared,
        )
        status = {
            "csrf": 403,
            "payload_too_large": 413,
            "ai_not_ready": 503,
            "ai_request_failed": 502,
        }.get(exc.code, 400)
        if stored_turn and conversation_id:
            try:
                error_result = _error_presentation(exc)
                error_result.update(business_policy_version=PURCHASE_PLAN_POLICY_VERSION,
                                    access_policy_fingerprint=access_fingerprint(_administrator(deps)))
                if exc.code in {"query_clarification_needed", "context_ambiguous"}:
                    error_result["clarification_question"] = query_question
                store.append_assistant(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    content=str(exc),
                    result=error_result,
                    is_error=True,
                    now=deps.now_provider(),
                )
            except Exception:
                pass
        return _conversation_page(
            deps,
            user_id=user_id,
            conversation_id=conversation_id,
            question="" if stored_turn else question,
            error="" if stored_turn else str(exc),
            status=status,
        )
    except Exception:
        elapsed = int((time.monotonic() - started) * 1000)
        _record(
            deps,
            success=False,
            duration_ms=elapsed,
            code="unexpected_error",
            intent=intent_name,
            context_used=context_used,
            context_shared=context_shared,
        )
        safe_error = "畅想智能问答暂时不可用，本次没有返回业务统计。"
        if stored_turn and conversation_id:
            try:
                store.append_assistant(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    content=safe_error,
                    is_error=True,
                    now=deps.now_provider(),
                )
            except Exception:
                pass
        return _conversation_page(
            deps,
            user_id=user_id,
            conversation_id=conversation_id,
            question="" if stored_turn else question,
            error="" if stored_turn else safe_error,
            status=500,
        )


def delete_changxiang_ai_conversation(
    deps: ChangxiangAIQueryRouteDeps,
    conversation_id: str,
    *,
    query_path: str,
):
    """Permanently delete one local conversation after explicit confirmation."""

    guard = _guard(deps)
    if guard is not None:
        return guard
    try:
        user_id = _user_id(deps)
    except ChangxiangAIQueryError as exc:
        return _delete_error(str(exc), 401)
    if request.content_length is not None and request.content_length > MAX_REQUEST_BYTES:
        return _delete_error("删除请求内容过大。", 413)
    if set(request.form) != {"csrf_token", "confirm_delete", "next_conversation_id"}:
        return _delete_error("删除请求字段与安全契约不一致。", 400)
    if not _csrf_valid(deps):
        return _delete_error("页面安全令牌已失效，请刷新后重试。", 403)
    if str(request.form.get("confirm_delete") or "") != "1":
        return _delete_error("请先在页面中确认永久删除这条对话。", 400)

    store = deps.conversation_store_factory(deps.conversation_db_path)
    if not store.delete_conversation(
        user_id=user_id,
        conversation_id=conversation_id,
    ):
        return _delete_error("没有找到这条对话，或你没有删除权限。", 404)

    next_conversation_id = str(
        request.form.get("next_conversation_id") or ""
    ).strip()
    if next_conversation_id:
        next_conversation = store.get_conversation(
            user_id=user_id,
            conversation_id=next_conversation_id,
        )
        if next_conversation is not None:
            return redirect(
                f"{query_path}?conversation={next_conversation['id']}",
                code=303,
            )
    return redirect(query_path, code=303)


def register_changxiang_ai_query_routes(
    app: Flask,
    deps: ChangxiangAIQueryRouteDeps,
) -> None:
    app.add_url_rule(
        "/changxiang/ai-query",
        endpoint="changxiang_ai_query",
        view_func=lambda: changxiang_ai_query(deps),
        methods=["GET", "POST"],
    )
    app.add_url_rule(
        "/ai-query",
        endpoint="changxiang_ai_query_standalone",
        view_func=lambda: changxiang_ai_query(deps),
        methods=["GET", "POST"],
    )
    app.add_url_rule(
        "/changxiang/ai-query/conversations/<conversation_id>/delete",
        endpoint="changxiang_ai_query_delete",
        view_func=lambda conversation_id: delete_changxiang_ai_conversation(
            deps,
            conversation_id,
            query_path="/changxiang/ai-query",
        ),
        methods=["POST"],
    )
    app.add_url_rule(
        "/ai-query/conversations/<conversation_id>/delete",
        endpoint="changxiang_ai_query_standalone_delete",
        view_func=lambda conversation_id: delete_changxiang_ai_conversation(
            deps,
            conversation_id,
            query_path="/ai-query",
        ),
        methods=["POST"],
    )
