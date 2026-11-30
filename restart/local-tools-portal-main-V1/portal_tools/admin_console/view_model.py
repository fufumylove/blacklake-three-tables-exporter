from __future__ import annotations

import time
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

from flask import g, request, url_for
from portal_tools.run_events import ERROR_CATEGORIES, safe_error_text


def positive_query_int(name: str, default: int = 1) -> int:
    try:
        value = int(str(request.args.get(name, default)).strip() or default)
    except (TypeError, ValueError):
        value = int(default)
    return max(value, 1)


def pagination_context(total: int, page: int, page_size: int) -> dict[str, object]:
    safe_total = max(int(total or 0), 0)
    safe_page_size = max(int(page_size or 1), 1)
    total_pages = max((safe_total + safe_page_size - 1) // safe_page_size, 1)
    current_page = min(max(int(page or 1), 1), total_pages)
    offset = (current_page - 1) * safe_page_size
    start = offset + 1 if safe_total else 0
    end = min(offset + safe_page_size, safe_total)
    window_start = max(1, current_page - 2)
    window_end = min(total_pages, current_page + 2)
    return {
        "page": current_page,
        "page_size": safe_page_size,
        "total": safe_total,
        "total_pages": total_pages,
        "offset": offset,
        "start": start,
        "end": end,
        "pages": list(range(window_start, window_end + 1)),
        "has_prev": current_page > 1,
        "has_next": current_page < total_pages,
        "prev_page": max(1, current_page - 1),
        "next_page": min(total_pages, current_page + 1),
        "show_first_gap": window_start > 2,
        "show_last_gap": window_end < total_pages - 1,
        "show_first": window_start > 1,
        "show_last": window_end < total_pages,
    }


def pagination_context_with_urls(
    total: int,
    page: int,
    page_size: int,
    *,
    page_param: str,
    endpoint: str,
    anchor: str | None = None,
) -> dict[str, object]:
    context = pagination_context(total, page, page_size)
    current_args = request.args.to_dict(flat=True)

    def page_url(page_number: int) -> str:
        params = dict(current_args)
        params[page_param] = str(int(page_number))
        if anchor:
            params["_anchor"] = anchor
        return url_for(endpoint, **params)

    context["first_url"] = page_url(1)
    context["prev_url"] = page_url(int(context["prev_page"]))
    context["next_url"] = page_url(int(context["next_page"]))
    context["last_url"] = page_url(int(context["total_pages"]))
    context["page_items"] = [
        {"number": int(page_number), "url": page_url(int(page_number))}
        for page_number in context["pages"]
    ]
    return context


def slice_for_pagination(items: list[dict[str, object]], pagination: dict[str, object]) -> list[dict[str, object]]:
    offset = int(pagination.get("offset") or 0)
    page_size = int(pagination.get("page_size") or 10)
    return items[offset : offset + page_size]


def events_with_catalog_keys(events: list[dict[str, object]], deps: Any) -> list[dict[str, object]]:
    normalized = []
    for event in events:
        item = dict(event)
        item["catalog_key"] = deps.catalog_key_for_tool_run(item.get("tool_key"), item.get("source_kind"))
        item["output_names"] = deps.decode_json_text(item.get("output_names_json"), [])
        item["metadata"] = deps.decode_json_text(item.get("metadata_json"), {})
        item["error_summary"] = deps.safe_error_summary(safe_error_text(item.get("error_message")))
        item["error_category_label"] = ERROR_CATEGORIES.get(str(item.get("error_category") or "unknown"), "历史或未分类")
        item["release_label"] = item.get("release_id") or "历史版本未记录"
        item["acceptance_label"] = "验收操作" if item.get("is_acceptance") else ("历史未标记" if item.get("is_acceptance") is None else "日常操作")
        normalized.append(item)
    return normalized


def build_user_tool_usage_rows(
    raw_usage: list[dict[str, object]],
    *,
    tool_lookup: dict[str, dict[str, object]],
    users: list[dict[str, object]],
    deps: Any,
    selected_user: str = "",
    selected_tool: str = "",
) -> list[dict[str, object]]:
    current_users: dict[str, dict[str, object]] = {}
    for user in users:
        try:
            user_key = str(int(user.get("id")))
        except (TypeError, ValueError):
            continue
        current_users[user_key] = user

    tool_metadata = {key: dict(value) for key, value in tool_lookup.items() if key}
    rows: list[dict[str, object]] = []
    for raw_item in raw_usage:
        item = dict(raw_item)
        catalog_key = deps.catalog_key_for_tool_run(item.get("tool_key"), item.get("source_kind"))
        if not catalog_key:
            continue
        raw_user_id = item.get("user_id")
        if raw_user_id is not None:
            try:
                user_key = str(int(raw_user_id))
            except (TypeError, ValueError):
                user_key = str(raw_user_id)
        else:
            username = str(item.get("username") or "").strip()
            if not username:
                continue
            user_key = f"legacy:{username}"

        current_user = current_users.get(user_key, {})
        catalog_tool = tool_lookup.get(catalog_key, {})
        tool_name = str(catalog_tool.get("name") or item.get("tool_name") or item.get("tool_key") or catalog_key)
        tool_metadata.setdefault(
            catalog_key,
            {
                "catalog_key": catalog_key,
                "name": tool_name,
                "department_id": catalog_tool.get("department_id") or "",
                "department_name": catalog_tool.get("department_name") or "",
            },
        )
        total_runs = int(item.get("total_runs") or 0)
        success_runs = int(item.get("success_runs") or 0)
        user_department_id = str(current_user.get("department_id") or item.get("department_id") or "")
        rows.append(
            {
                **item,
                "catalog_key": catalog_key,
                "user_filter_key": user_key,
                "user_name": str(
                    current_user.get("display_name")
                    or current_user.get("username")
                    or item.get("display_name")
                    or item.get("username")
                    or "历史用户"
                ),
                "user_department_id": user_department_id,
                "user_department_name": deps.department_name_by_id(user_department_id),
                "tool_name": tool_name,
                "total_runs": total_runs,
                "success_runs": success_runs,
                "failed_runs": int(item.get("failed_runs") or 0),
                "recent_runs": int(item.get("recent_runs") or 0),
                "success_rate": round((success_runs / total_runs) * 100, 1) if total_runs else 0,
            }
        )

    rows_by_pair = {
        (str(item.get("user_filter_key") or ""), str(item.get("catalog_key") or "")): item
        for item in rows
    }

    def zero_row(user_key: str, user: dict[str, object], catalog_key: str) -> dict[str, object]:
        tool = tool_metadata[catalog_key]
        department_id = str(user.get("department_id") or "")
        return {
            "catalog_key": catalog_key,
            "user_filter_key": user_key,
            "user_id": user.get("id"),
            "username": user.get("username") or "",
            "display_name": user.get("display_name") or "",
            "user_name": str(user.get("display_name") or user.get("username") or "历史用户"),
            "user_department_id": department_id,
            "user_department_name": deps.department_name_by_id(department_id),
            "tool_key": tool.get("tool_key") or "",
            "tool_name": str(tool.get("name") or catalog_key),
            "source_kind": tool.get("source_kind") or "",
            "total_runs": 0,
            "success_runs": 0,
            "failed_runs": 0,
            "recent_runs": 0,
            "success_rate": 0,
            "last_used_at": None,
        }

    if selected_user and selected_user in current_users:
        target_tools = [selected_tool] if selected_tool else sorted(
            tool_metadata,
            key=lambda key: str(tool_metadata[key].get("name") or key),
        )
        rows = [
            rows_by_pair.get((selected_user, catalog_key))
            or zero_row(selected_user, current_users[selected_user], catalog_key)
            for catalog_key in target_tools
            if catalog_key in tool_metadata
        ]
    else:
        if selected_user:
            rows = [item for item in rows if str(item.get("user_filter_key") or "") == selected_user]
        if selected_tool:
            rows = [item for item in rows if str(item.get("catalog_key") or "") == selected_tool]
            existing_user_keys = {str(item.get("user_filter_key") or "") for item in rows}
            if not selected_user and selected_tool in tool_metadata:
                rows.extend(
                    zero_row(user_key, user, selected_tool)
                    for user_key, user in current_users.items()
                    if user_key not in existing_user_keys
                )

    rows.sort(
        key=lambda item: (
            str(item.get("user_name") or ""),
            -int(item.get("total_runs") or 0),
            str(item.get("tool_name") or ""),
        )
    )
    return rows


def admin_usage_output_summary(
    output_names: object,
    output_count: object,
    *,
    preview_limit: int = 2,
    inline_limit: int = 3,
) -> dict[str, object]:
    if isinstance(output_names, list):
        names = [str(name).strip() for name in output_names if str(name).strip()]
    elif str(output_names or "").strip():
        names = [str(output_names).strip()]
    else:
        names = []

    try:
        total_count = int(output_count or 0)
    except Exception:
        total_count = 0
    total_count = max(total_count, len(names))

    if total_count <= inline_limit:
        visible_names = names[:inline_limit]
    else:
        visible_names = names[:preview_limit]

    hidden_count = max(total_count - len(visible_names), 0)
    return {
        "visible_names": visible_names,
        "hidden_count": hidden_count,
        "total_count": total_count,
        "title": "，".join(names),
    }


def log_line_count(path: Path) -> int:
    if not path.exists() or not path.is_file():
        return 0
    total = 0
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            for total, _line in enumerate(handle, start=1):
                pass
    except Exception:
        return 0
    return total


ADMIN_AI_CHANNEL_LABELS = {
    "": {
        "group": "AI 问答",
        "label": "AI 问答助手",
        "prompt_title": "提问",
        "answer_title": "回答",
    },
    "assistant": {
        "group": "AI 问答",
        "label": "AI 问答助手",
        "prompt_title": "提问",
        "answer_title": "回答",
    },
    "sales_email_agent": {
        "group": "业务 AI",
        "label": "外贸邮件 Agent",
        "prompt_title": "输入",
        "answer_title": "生成结果",
    },
    "quality_checklist_spec_agent": {
        "group": "业务 AI",
        "label": "Checklist / 规格书 AI",
        "prompt_title": "任务输入",
        "answer_title": "AI 输出",
    },
    "packaging_ai_review": {
        "group": "包装 AI Review",
        "label": "包装设计稿 AI Review",
        "prompt_title": "审核对象",
        "answer_title": "审核结果",
    },
    "test": {
        "group": "测试记录",
        "label": "AI 测试",
        "prompt_title": "测试输入",
        "answer_title": "测试输出",
    },
}


def admin_ai_event_view(event: dict[str, object], deps: Any) -> dict[str, object]:
    channel = str(event.get("channel") or "").strip()
    labels = ADMIN_AI_CHANNEL_LABELS.get(
        channel,
        {
            "group": "业务 AI",
            "label": channel or "未知 AI",
            "prompt_title": "输入",
            "answer_title": "输出",
        },
    )
    metadata = deps.decode_json_text(event.get("metadata_json"), {})
    return {
        **event,
        "metadata": metadata if isinstance(metadata, dict) else {},
        "channel": channel,
        "channel_group": labels["group"],
        "channel_label": labels["label"],
        "prompt_title": labels["prompt_title"],
        "answer_title": labels["answer_title"],
    }


def run_filters(args) -> tuple[dict, dict, str]:
    selected = {key: str(args.get(key) or "").strip() for key in ("run_from", "run_to", "run_release", "run_category", "run_acceptance")}
    query = {}
    try:
        for key, column, offset in (("run_from", "created_since", 0), ("run_to", "created_before", 1)):
            if selected[key]:
                parsed = datetime.strptime(selected[key], "%Y-%m-%d").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
                query[column] = (parsed + timedelta(days=offset)).timestamp()
        if query.get("created_since", 0) >= query.get("created_before", float("inf")):
            raise ValueError("日期范围无效")
        if selected["run_release"] and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", selected["run_release"]):
            raise ValueError("发布编号无效")
        if selected["run_category"] and selected["run_category"] not in ERROR_CATEGORIES:
            raise ValueError("错误类别无效")
        if selected["run_acceptance"] not in {"", "only", "exclude"}:
            raise ValueError("验收筛选无效")
        query.update({key: value for key, value in {"release_id": selected["run_release"], "error_category": selected["run_category"], "acceptance": selected["run_acceptance"]}.items() if value})
    except (ValueError, OverflowError):
        return selected, {}, "筛选条件无效，请检查日期、版本和分类。"
    return selected, query, ""


def admin_usage_context(deps: Any) -> dict[str, object]:
    analytics_db = deps.ensure_analytics_db()
    selected_run_filters, query, run_filter_error = run_filters(request.args)
    events = events_with_catalog_keys(deps.list_tool_run_events(analytics_db, limit=5000, **query), deps) if not run_filter_error else []
    script_directory = deps.script_directory()
    catalog_tools = deps.catalog_entries(script_directory, user=getattr(g, "auth_user", None), include_hidden=True)
    tool_lookup = {str(tool.get("catalog_key") or ""): tool for tool in catalog_tools}

    for event in events:
        catalog_key = str(event.get("catalog_key") or "")
        catalog_tool = tool_lookup.get(catalog_key)
        if catalog_tool:
            event["display_tool_name"] = catalog_tool.get("name")
            event["display_department_id"] = catalog_tool.get("department_id")
            event["display_department_name"] = catalog_tool.get("department_name")
        else:
            event["display_tool_name"] = event.get("tool_name") or event.get("tool_key")
            event["display_department_id"] = event.get("department_id") or ""
            event["display_department_name"] = deps.department_name_by_id(event.get("department_id"))
        event["status_label"] = "成功" if str(event.get("status") or "") == "success" else "失败"
        event["output_summary"] = admin_usage_output_summary(event.get("output_names"), event.get("output_count"))

    usage_stats = deps.catalog_usage_stats(events)
    tool_summary = []
    for catalog_key, stats in usage_stats.items():
        catalog_tool = tool_lookup.get(catalog_key)
        total_runs = int(stats.get("total_runs") or 0)
        success_runs = int(stats.get("success_runs") or 0)
        tool_summary.append(
            {
                **stats,
                "catalog_key": catalog_key,
                "tool_name": (catalog_tool or {}).get("name") or stats.get("tool_name") or catalog_key,
                "department_id": (catalog_tool or {}).get("department_id") or "",
                "department_name": (catalog_tool or {}).get("department_name") or "",
                "success_rate": round((success_runs / total_runs) * 100, 1) if total_runs else 0,
            }
        )
    tool_summary.sort(key=lambda item: (-int(item.get("total_runs") or 0), str(item.get("tool_name") or "")))

    total_runs = len(events)
    success_runs = sum(1 for event in events if event.get("status") == "success")
    failed_events = [event for event in events if event.get("status") != "success"]
    recent_failed_at = max((float(event.get("created_at") or 0) for event in failed_events), default=0)
    user_summary = deps.user_usage_summary(analytics_db)
    users = deps.list_users(deps.ensure_auth_store())
    raw_user_tool_usage = deps.user_tool_usage_matrix(
        analytics_db,
        recent_since=time.time() - 7 * 24 * 60 * 60,
    )

    page_size = 10
    tool_summary_pagination = pagination_context_with_urls(
        len(tool_summary),
        positive_query_int("summary_page", 1),
        page_size,
        page_param="summary_page",
        endpoint="admin_usage",
    )
    failure_pagination = pagination_context_with_urls(
        len(failed_events),
        positive_query_int("failures_page", 1),
        page_size,
        page_param="failures_page",
        endpoint="admin_usage",
    )
    runs_pagination = pagination_context_with_urls(
        len(events),
        positive_query_int("runs_page", 1),
        page_size,
        page_param="runs_page",
        endpoint="admin_usage",
    )
    user_summary_pagination = pagination_context_with_urls(
        len(user_summary),
        positive_query_int("users_page", 1),
        page_size,
        page_param="users_page",
        endpoint="admin_usage",
    )

    tool_filter_options = []
    seen_tools = set()
    for tool in catalog_tools:
        catalog_key = str(tool.get("catalog_key") or "")
        if not catalog_key or catalog_key in seen_tools:
            continue
        tool_filter_options.append({"catalog_key": catalog_key, "name": str(tool.get("name") or catalog_key)})
        seen_tools.add(catalog_key)
    for item in tool_summary:
        catalog_key = str(item.get("catalog_key") or "")
        if catalog_key and catalog_key not in seen_tools:
            tool_filter_options.append({"catalog_key": catalog_key, "name": str(item.get("tool_name") or catalog_key)})
            seen_tools.add(catalog_key)
    for item in raw_user_tool_usage:
        catalog_key = deps.catalog_key_for_tool_run(item.get("tool_key"), item.get("source_kind"))
        if catalog_key and catalog_key not in seen_tools:
            tool_filter_options.append(
                {
                    "catalog_key": catalog_key,
                    "name": str(item.get("tool_name") or item.get("tool_key") or catalog_key),
                }
            )
            seen_tools.add(catalog_key)

    selected_usage_user = str(request.args.get("usage_user") or "").strip()
    selected_usage_tool = str(request.args.get("usage_tool") or "").strip()
    user_tool_usage = build_user_tool_usage_rows(
        raw_user_tool_usage,
        tool_lookup=tool_lookup,
        users=users,
        deps=deps,
        selected_user=selected_usage_user,
        selected_tool=selected_usage_tool,
    )
    user_tool_usage_pagination = pagination_context_with_urls(
        len(user_tool_usage),
        positive_query_int("user_tools_page", 1),
        page_size,
        page_param="user_tools_page",
        endpoint="admin_usage",
    )

    usage_bot_config = deps.dingtalk_usage_bot_config()
    return {
        "run_filters": selected_run_filters,
        "run_filter_error": run_filter_error,
        "run_category_options": ERROR_CATEGORIES,
        "tool_summary": slice_for_pagination(tool_summary, tool_summary_pagination),
        "user_summary": slice_for_pagination(user_summary, user_summary_pagination),
        "run_events": slice_for_pagination(events, runs_pagination),
        "failure_events": slice_for_pagination(failed_events, failure_pagination),
        "user_tool_usage": slice_for_pagination(user_tool_usage, user_tool_usage_pagination),
        "tool_summary_total": len(tool_summary),
        "user_summary_total": len(user_summary),
        "run_events_total": len(events),
        "failure_events_total": len(failed_events),
        "user_tool_usage_total": len(user_tool_usage),
        "tool_summary_pagination": tool_summary_pagination,
        "user_summary_pagination": user_summary_pagination,
        "runs_pagination": runs_pagination,
        "failure_pagination": failure_pagination,
        "user_tool_usage_pagination": user_tool_usage_pagination,
        "selected_usage_user": selected_usage_user,
        "selected_usage_tool": selected_usage_tool,
        "usage_metrics": {
            "total_runs": total_runs,
            "success_rate": round((success_runs / total_runs) * 100, 1) if total_runs else 0,
            "failed_runs": len(failed_events),
            "recent_failed_at": recent_failed_at if recent_failed_at else None,
        },
        "tool_filter_options": tool_filter_options,
        "user_filter_options": users,
        "department_filter_options": deps.departments,
        "dingtalk_usage_dashboard": {
            "route": url_for("admin_dingtalk_usage_dashboard"),
            "external_url": deps.external_url_for("admin_dingtalk_usage_dashboard"),
            "api_route": url_for("admin_dingtalk_usage_dashboard_api"),
            "send_route": url_for("admin_send_dingtalk_usage_dashboard"),
            "bot_ready": usage_bot_config.ready,
            "bot_configured": bool(usage_bot_config.webhook.strip()),
            "bot_enabled": bool(usage_bot_config.enabled),
            "status_label": "可推送" if usage_bot_config.ready else ("未启用" if usage_bot_config.webhook.strip() else "未配置机器人"),
            "log_count": log_line_count(deps.dingtalk_usage_dashboard_log_path),
        },
    }
