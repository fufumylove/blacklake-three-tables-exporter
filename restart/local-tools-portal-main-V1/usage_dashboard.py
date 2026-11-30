from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from analytics_store import (
    count_ai_events,
    count_generated_file_events,
    count_upload_events,
    list_tool_run_events,
    user_usage_summary,
)


def _timestamp(value: object) -> float:
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def _local_day_start(now: float) -> float:
    local = time.localtime(now)
    return time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, local.tm_wday, local.tm_yday, local.tm_isdst))


def _time_label(value: object, *, fmt: str = "%m-%d %H:%M") -> str:
    timestamp = _timestamp(value)
    if timestamp <= 0:
        return "-"
    return time.strftime(fmt, time.localtime(timestamp))


def _success_rate(success_runs: int, total_runs: int) -> float:
    if total_runs <= 0:
        return 0.0
    return round((success_runs / total_runs) * 100, 1)


def _department_name(departments: list[dict[str, Any]], department_id: object) -> str:
    key = str(department_id or "").strip().lower()
    if not key:
        return "未分类"
    for department in departments:
        if str(department.get("id") or "").strip().lower() == key:
            return str(department.get("name") or key)
    return key


def _safe_error_summary(value: object, *, limit: int = 110) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return "失败原因未记录"
    text = re.sub(r"(?i)(api[_-]?key|token|secret|password|passwd)\s*[:=]\s*[^,;\s]+", r"\1=[敏感信息]", text)
    text = re.sub(r"/(?:Users|var|opt|tmp|etc|private|Volumes)/[^\s,;]+", "[路径]", text)
    text = re.sub(r"[A-Za-z]:\\[^\s,;]+", "[路径]", text)
    if len(text) > limit:
        return f"{text[:limit].rstrip()}..."
    return text


def _catalog_lookup(catalog_tools: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    lookup: dict[str, dict[str, Any]] = {}
    for tool in catalog_tools:
        keys = [
            str(tool.get("catalog_key") or "").strip(),
            str(tool.get("tool_key") or "").strip(),
            str(tool.get("id") or "").strip(),
        ]
        for key in keys:
            if key:
                lookup.setdefault(key, tool)
    return lookup


def _event_view(
    event: dict[str, Any],
    *,
    tool_lookup: dict[str, dict[str, Any]],
    departments: list[dict[str, Any]],
) -> dict[str, Any]:
    catalog_key = str(event.get("tool_key") or "").strip()
    tool = tool_lookup.get(catalog_key) or {}
    department_id = str(tool.get("department_id") or event.get("department_id") or "").strip().lower()
    status = str(event.get("status") or "")
    is_success = status == "success"
    created_at = _timestamp(event.get("created_at"))
    return {
        "catalog_key": catalog_key,
        "tool_name": str(tool.get("name") or event.get("tool_name") or catalog_key or "未知工具"),
        "department_id": department_id,
        "department_name": str(tool.get("department_name") or _department_name(departments, department_id)),
        "status": status,
        "status_label": "成功" if is_success else "失败",
        "status_tone": "success" if is_success else "danger",
        "created_at": created_at,
        "created_label": _time_label(created_at),
        "actor_label": str(event.get("display_name") or event.get("username") or "匿名"),
        "duration_ms": int(event.get("duration_ms") or 0),
        "upload_count": int(event.get("upload_count") or 0),
        "output_count": int(event.get("output_count") or 0),
        "error_summary": _safe_error_summary(event.get("error_message")),
    }


def _actor_key(event: dict[str, Any]) -> str:
    user_id = event.get("user_id")
    if user_id not in {None, ""}:
        return f"id:{user_id}"
    username = str(event.get("username") or "").strip().lower()
    if username:
        return f"username:{username}"
    display_name = str(event.get("display_name") or "").strip().lower()
    return f"name:{display_name}" if display_name else ""


def build_usage_dashboard(
    db_path: Path,
    *,
    catalog_tools: list[dict[str, Any]],
    departments: list[dict[str, Any]],
    event_limit: int = 10000,
    now: float | None = None,
) -> dict[str, Any]:
    checked_at = float(now if now is not None else time.time())
    today_start = _local_day_start(checked_at)
    seven_days_ago = checked_at - 7 * 24 * 60 * 60
    events = list_tool_run_events(db_path, limit=event_limit)
    tool_lookup = _catalog_lookup(catalog_tools)
    event_views = [_event_view(event, tool_lookup=tool_lookup, departments=departments) for event in events]

    total_runs = len(event_views)
    success_runs = sum(1 for event in event_views if event["status"] == "success")
    failed_runs = total_runs - success_runs
    today_runs = sum(1 for event in event_views if float(event["created_at"]) >= today_start)
    last_7d_events = [event for event in event_views if float(event["created_at"]) >= seven_days_ago]
    last_7d_runs = len(last_7d_events)
    last_7d_success = sum(1 for event in last_7d_events if event["status"] == "success")
    recent_failed_at = max((float(event["created_at"]) for event in event_views if event["status"] != "success"), default=0.0)

    tool_stats: dict[str, dict[str, Any]] = {}
    department_stats: dict[str, dict[str, Any]] = {}
    active_user_keys: set[str] = set()
    for event in event_views:
        catalog_key = str(event["catalog_key"] or event["tool_name"])
        tool_item = tool_stats.setdefault(
            catalog_key,
            {
                "catalog_key": catalog_key,
                "tool_name": event["tool_name"],
                "department_id": event["department_id"],
                "department_name": event["department_name"],
                "total_runs": 0,
                "success_runs": 0,
                "failed_runs": 0,
                "last_7d_runs": 0,
                "today_runs": 0,
                "last_used_at": 0.0,
                "last_used_label": "-",
                "last_user": "",
            },
        )
        tool_item["total_runs"] = int(tool_item["total_runs"]) + 1
        if event["status"] == "success":
            tool_item["success_runs"] = int(tool_item["success_runs"]) + 1
        else:
            tool_item["failed_runs"] = int(tool_item["failed_runs"]) + 1
        if event["created_at"] >= seven_days_ago:
            tool_item["last_7d_runs"] = int(tool_item["last_7d_runs"]) + 1
        if event["created_at"] >= today_start:
            tool_item["today_runs"] = int(tool_item["today_runs"]) + 1
        if float(event["created_at"]) > float(tool_item["last_used_at"]):
            tool_item["last_used_at"] = event["created_at"]
            tool_item["last_used_label"] = event["created_label"]
            tool_item["last_user"] = event["actor_label"]

        department_id = str(event["department_id"] or "uncategorized")
        department_item = department_stats.setdefault(
            department_id,
            {
                "department_id": department_id,
                "department_name": event["department_name"],
                "total_runs": 0,
                "last_7d_runs": 0,
                "failed_runs": 0,
            },
        )
        department_item["total_runs"] = int(department_item["total_runs"]) + 1
        if event["created_at"] >= seven_days_ago:
            department_item["last_7d_runs"] = int(department_item["last_7d_runs"]) + 1
        if event["status"] != "success":
            department_item["failed_runs"] = int(department_item["failed_runs"]) + 1

    for event in events:
        if _timestamp(event.get("created_at")) >= seven_days_ago:
            key = _actor_key(event)
            if key:
                active_user_keys.add(key)

    top_tools = list(tool_stats.values())
    for item in top_tools:
        item["success_rate"] = _success_rate(int(item["success_runs"]), int(item["total_runs"]))
    top_tools.sort(
        key=lambda item: (
            -int(item.get("last_7d_runs") or 0),
            -int(item.get("total_runs") or 0),
            str(item.get("tool_name") or ""),
        )
    )

    department_summary = list(department_stats.values())
    department_summary.sort(key=lambda item: (-int(item.get("last_7d_runs") or 0), str(item.get("department_name") or "")))

    top_users = []
    for user in user_usage_summary(db_path)[:8]:
        department_id = str(user.get("department_id") or "").strip().lower()
        top_users.append(
            {
                "username": str(user.get("username") or ""),
                "display_name": str(user.get("display_name") or user.get("username") or "匿名"),
                "department_id": department_id,
                "department_name": _department_name(departments, department_id),
                "total_runs": int(user.get("total_runs") or 0),
                "last_used_at": _timestamp(user.get("last_used_at")),
                "last_used_label": _time_label(user.get("last_used_at")),
            }
        )

    recent_runs = event_views[:8]
    recent_failures = [event for event in event_views if event["status"] != "success"][:5]

    return {
        "metrics": {
            "total_runs": total_runs,
            "today_runs": today_runs,
            "last_7d_runs": last_7d_runs,
            "success_rate": _success_rate(success_runs, total_runs),
            "last_7d_success_rate": _success_rate(last_7d_success, last_7d_runs),
            "failed_runs": failed_runs,
            "last_7d_failed_runs": last_7d_runs - last_7d_success,
            "active_users_7d": len(active_user_keys),
            "recent_failed_at": recent_failed_at if recent_failed_at else None,
            "recent_failed_label": _time_label(recent_failed_at),
            "upload_total": count_upload_events(db_path),
            "generated_total": count_generated_file_events(db_path),
            "ai_total": count_ai_events(db_path),
            "checked_at": checked_at,
            "checked_at_label": _time_label(checked_at, fmt="%Y-%m-%d %H:%M"),
        },
        "top_tools": top_tools[:8],
        "department_summary": department_summary[:8],
        "top_users": top_users,
        "recent_runs": recent_runs,
        "recent_failures": recent_failures,
    }


def build_dingtalk_usage_markdown(snapshot: dict[str, Any], *, dashboard_url: str) -> str:
    metrics = snapshot.get("metrics") if isinstance(snapshot.get("metrics"), dict) else {}
    top_tools = snapshot.get("top_tools") if isinstance(snapshot.get("top_tools"), list) else []
    recent_failures = snapshot.get("recent_failures") if isinstance(snapshot.get("recent_failures"), list) else []

    lines = [
        "### 工具站使用看板",
        "",
        f"- **今日运行**：{int(metrics.get('today_runs') or 0)} 次",
        f"- **近 7 天运行**：{int(metrics.get('last_7d_runs') or 0)} 次，成功率 {metrics.get('last_7d_success_rate') or 0}%",
        f"- **活跃用户**：{int(metrics.get('active_users_7d') or 0)} 人",
        f"- **失败记录**：近 7 天 {int(metrics.get('last_7d_failed_runs') or 0)} 次，最近 {metrics.get('recent_failed_label') or '-'}",
        f"- **数据归档**：上传 {int(metrics.get('upload_total') or 0)} / 生成文件 {int(metrics.get('generated_total') or 0)} / AI {int(metrics.get('ai_total') or 0)}",
        "",
        "**近 7 天热门工具**",
    ]
    if top_tools:
        for index, item in enumerate(top_tools[:5], start=1):
            lines.append(
                f"{index}. {item.get('tool_name') or '未知工具'}：近 7 天 {int(item.get('last_7d_runs') or 0)} 次，总计 {int(item.get('total_runs') or 0)} 次"
            )
    else:
        lines.append("- 暂无运行记录")

    lines.extend(["", "**最近失败**"])
    if recent_failures:
        for item in recent_failures[:3]:
            lines.append(f"- {item.get('created_label') or '-'} {item.get('tool_name') or '未知工具'}：{item.get('error_summary') or '失败原因未记录'}")
    else:
        lines.append("- 最近没有失败记录")

    if dashboard_url:
        lines.extend(["", f"[打开实时看板]({dashboard_url})"])
    lines.extend(["", f"更新时间：{metrics.get('checked_at_label') or '-'}"])
    return "\n".join(lines)
