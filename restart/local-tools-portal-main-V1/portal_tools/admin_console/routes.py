from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from flask import Flask, flash, g, jsonify, redirect, render_template, request, url_for

from auth_store import (
    ACCOUNT_TYPE_GUEST,
    ACCOUNT_TYPE_INTERNAL,
    ROLE_ADMIN,
    ROLE_USER,
    active_admin_count,
    create_user,
    delete_user,
    get_user_by_id,
    is_user_expired,
    update_user_access_policy,
    update_user_password,
    update_user_profile,
    update_user_role,
    update_user_status,
    validate_password,
    validate_username,
)
from portal_tools.dingtalk.control import write_dingtalk_bot_runtime_state
from portal_tools.guest_access import format_guest_expiration, parse_guest_expiration
from portal_tools.admin_console.view_model import (
    admin_ai_event_view as _admin_ai_event_view,
    admin_usage_context as _build_admin_usage_context,
    build_user_tool_usage_rows as _build_user_tool_usage_rows,
    pagination_context as _pagination_context,
    pagination_context_with_urls as _pagination_context_with_urls,
    positive_query_int as _positive_query_int,
)
from portal_tools.admin_console.storage import sanitize_storage_snapshot
from portal_preferences_store import set_feature_access_permission, upsert_tool_catalog_override
from product_library_store import set_editor_permission as set_product_library_editor_permission


@dataclass(frozen=True)
class AdminManagementRouteDeps:
    admin_console_path: str
    ensure_auth_store: Callable[[], Path]
    ensure_preferences_db: Callable[[], Path]
    ensure_product_library_db: Callable[[], Path]
    ensure_analytics_db: Callable[[], Path]
    ensure_packaging_approval_db: Callable[[], Path]
    is_admin: Callable[[dict[str, object] | None], bool]
    current_user_id: Callable[[], int | None]
    display_name: Callable[[dict[str, object] | None], str]
    safe_next_url: Callable[[str], str]
    safe_error_summary: Callable[..., str]
    events_with_catalog_keys: Callable[[list[dict[str, object]]], list[dict[str, object]]]
    script_directory: Callable[[], dict[str, object]]
    catalog_entries: Callable[..., list[dict[str, object]]]
    base_template_context: Callable[[dict[str, object]], dict[str, object]]
    catalog_usage_stats: Callable[[list[dict[str, object]]], dict[str, dict[str, object]]]
    department_name_by_id: Callable[[object], str]
    list_users: Callable[[Path], list[dict[str, object]]]
    list_tool_run_events: Callable[..., list[dict[str, object]]]
    count_upload_events: Callable[..., int]
    count_generated_file_events: Callable[..., int]
    count_ai_events: Callable[..., int]
    storage_status_context: Callable[[], dict[str, object]]
    safe_directory_size: Callable[[Path], int]
    format_storage_bytes: Callable[[int], str]
    list_packaging_approval_projects: Callable[..., list[dict[str, object]]]
    dingtalk_bot_config: Callable[[str], Any]
    dingtalk_bot_runtime_state: Callable[[str], dict[str, object]]
    dingtalk_bot_log_path: Callable[[str], Path]
    dingtalk_bot_state_path: Callable[[str], Path]
    packaging_approval_dingtalk_log: Callable[..., None]
    external_url_for: Callable[..., str]
    send_markdown_message: Callable[..., Any]
    product_library_editor_map: Callable[[], dict[int, bool]]
    feature_access_controls: Callable[[], list[dict[str, str]]]
    feature_access_map: Callable[[], dict[int, dict[str, bool]]]
    feature_access_control_map: dict[str, dict[str, str]]
    departments: list[dict[str, object]]
    tool_catalog: list[dict[str, object]]
    port: int
    runtime_dir: Path
    analytics_db_path: Path
    packaging_approval_state_dir: Path
    upload_archive_dir: Path
    generated_file_archive_dir: Path
    product_library_state_dir: Path
    packaging_approval_dingtalk_log_path: Path


def register_admin_management_routes(app: Flask, deps: AdminManagementRouteDeps) -> None:
    base = deps.admin_console_path
    app.add_url_rule(base, endpoint="admin_index", view_func=lambda: admin_index(deps), methods=["GET"])
    app.add_url_rule(f"{base}/users", endpoint="admin_users", view_func=lambda: admin_users(deps), methods=["GET", "POST"])
    app.add_url_rule(f"{base}/maintenance", endpoint="admin_maintenance", view_func=lambda: admin_maintenance(deps), methods=["GET"])
    app.add_url_rule(f"{base}/tools", endpoint="admin_tools", view_func=lambda: admin_tools(deps), methods=["GET"])
    app.add_url_rule(
        f"{base}/tools/dingtalk-bot",
        endpoint="admin_dingtalk_bot_control",
        view_func=lambda: admin_dingtalk_bot_control(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        f"{base}/tools/dingtalk-test-message",
        endpoint="admin_dingtalk_test_message",
        view_func=lambda: admin_dingtalk_test_message(deps),
        methods=["POST"],
    )
    app.add_url_rule(
        f"{base}/tools/overrides",
        endpoint="admin_tool_overrides",
        view_func=lambda: admin_tool_overrides(deps),
        methods=["POST"],
    )


def admin_ops_short_time(value: object) -> str:
    try:
        timestamp = float(value or 0)
    except Exception:
        timestamp = 0.0
    if timestamp <= 0:
        return "--:--:--"
    return time.strftime("%H:%M:%S", time.localtime(timestamp))


def admin_ops_duration_label(value: object) -> str:
    try:
        milliseconds = int(value or 0)
    except Exception:
        milliseconds = 0
    if milliseconds >= 1000:
        return f"{milliseconds / 1000:.1f}s"
    return f"{milliseconds}ms"


def admin_ops_age_label(value: object) -> str:
    try:
        timestamp = float(value or 0)
    except Exception:
        timestamp = 0.0
    if timestamp <= 0:
        return "暂无记录"
    seconds = max(0, int(time.time() - timestamp))
    if seconds < 60:
        return "刚刚"
    if seconds < 60 * 60:
        return f"{seconds // 60} 分钟前"
    if seconds < 24 * 60 * 60:
        return f"{seconds // 3600} 小时前"
    if seconds < 30 * 24 * 60 * 60:
        return f"{seconds // (24 * 60 * 60)} 天前"
    return time.strftime("%Y-%m-%d", time.localtime(timestamp))


def admin_ops_line_count(path: Path) -> int:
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


def admin_dingtalk_bot_view(channel: str, deps: AdminManagementRouteDeps) -> dict[str, object]:
    config = deps.dingtalk_bot_config(channel)
    state = deps.dingtalk_bot_runtime_state(channel)
    webhook_configured = bool(config.webhook.strip())
    secret_configured = bool(config.secret.strip())
    enabled = bool(config.enabled)
    is_ready = enabled and webhook_configured
    is_test = channel == "test"
    return {
        "channel": channel,
        "panel_label": "DINGTALK TEST BOT" if is_test else "DINGTALK BOT",
        "title": "包装设计稿测试钉钉机器人" if is_test else "包装设计稿钉钉机器人",
        "description": (
            "独立测试通道；启用后会额外接收同格式包装提醒，不替换正式机器人。"
            if is_test
            else "控制包装设计稿确认流程是否向正式钉钉群发送提醒；接收人按后台账号里的钉钉手机号和 userId 匹配。"
        ),
        "status_label": "已启用" if enabled else "已关闭",
        "ready_label": "可发送" if is_ready else ("缺少机器人地址" if enabled else "不会发送"),
        "webhook_configured": webhook_configured,
        "secret_configured": secret_configured,
        "enabled": enabled,
        "at_all": bool(config.at_all),
        "updated_at": state.get("updated_at"),
        "updated_by": str(state.get("updated_by") or ""),
        "log_count": admin_ops_line_count(deps.dingtalk_bot_log_path(channel)),
        "can_enable": webhook_configured,
        "can_send_test": is_test and is_ready,
    }


def _admin_ops_runtime_folders(deps: AdminManagementRouteDeps) -> list[dict[str, object]]:
    # The maintenance shell must never walk runtime directories. The browser
    # fills these rows from the existing, cached administrator storage API.
    folder_specs = [
        ("Runtime 数据", "runtime"),
        ("畅想历史资料", "business_mirror"),
        ("包装确认", "packaging_approval"),
        ("上传归档", "upload_archive"),
        ("生成文件", "generated_archive"),
        ("产品资料库", "product_library"),
    ]
    return [
        {"label": label, "key": key, "size_label": "统计中…", "percent": 0, "growth_label": "等待统计"}
        for label, key in folder_specs
    ]


def _admin_ops_run_trend_rows(events: list[dict[str, object]], *, title_prefix: str = "") -> list[dict[str, object]]:
    today = datetime.fromtimestamp(time.time()).date()
    start_day = today - timedelta(days=29)
    buckets = {
        start_day + timedelta(days=offset): {"success": 0, "failed": 0}
        for offset in range(30)
    }
    for event in events:
        try:
            created_day = datetime.fromtimestamp(float(event.get("created_at") or 0)).date()
        except Exception:
            continue
        if created_day not in buckets:
            continue
        key = "success" if str(event.get("status") or "") == "success" else "failed"
        buckets[created_day][key] += 1

    max_total = max((item["success"] + item["failed"] for item in buckets.values()), default=0)
    max_total = max(max_total, 1)
    rows = []
    for day, counts in sorted(buckets.items()):
        success_runs = counts["success"]
        failed_runs = counts["failed"]
        total_runs = success_runs + failed_runs
        rows.append(
            {
                "date": day.isoformat(),
                "label": day.strftime("%m/%d"),
                "title": f"{title_prefix}{day.strftime('%Y-%m-%d')}：成功 {success_runs} / 失败 {failed_runs}",
                "success_runs": success_runs,
                "failed_runs": failed_runs,
                "total_runs": total_runs,
                "success_height": max(2 if total_runs == 0 else 0, round((success_runs / max_total) * 100, 1)),
                "failed_height": round((failed_runs / max_total) * 100, 1),
            }
        )
    return rows


def _admin_ops_department_trend_rows(
    events: list[dict[str, object]],
    departments: list[dict[str, object]],
    tool_lookup: dict[str, dict[str, object]],
    department_icon_map: dict[str, str],
) -> list[dict[str, object]]:
    grouped: dict[str, list[dict[str, object]]] = {
        str(department.get("id") or ""): []
        for department in departments
    }
    for event in events:
        catalog_key = str(event.get("catalog_key") or "")
        catalog_tool = tool_lookup.get(catalog_key) or {}
        department_id = str(catalog_tool.get("department_id") or event.get("department_id") or "").strip().lower()
        if department_id in grouped:
            grouped[department_id].append(event)

    rows = []
    for department in departments:
        department_id = str(department.get("id") or "")
        department_name = str(department.get("name") or department_id)
        trend_days = _admin_ops_run_trend_rows(
            grouped.get(department_id, []),
            title_prefix=f"{department_name} · ",
        )
        success_runs = sum(int(day.get("success_runs") or 0) for day in trend_days)
        failed_runs = sum(int(day.get("failed_runs") or 0) for day in trend_days)
        total_runs = success_runs + failed_runs
        rows.append(
            {
                "id": department_id,
                "name": department_name,
                "icon": department_icon_map.get(department_id, "boxes"),
                "total_runs": total_runs,
                "success_runs": success_runs,
                "failed_runs": failed_runs,
                "success_rate": round((success_runs / total_runs) * 100, 1) if total_runs else 0.0,
                "days": trend_days,
            }
        )
    rows.sort(key=lambda item: (-int(item["total_runs"]), str(item["name"])))
    return rows


def _admin_ops_freshness_tone(timestamp: object) -> str:
    try:
        age_seconds = time.time() - float(timestamp or 0)
    except Exception:
        age_seconds = 0
    if age_seconds <= 7 * 24 * 60 * 60:
        return "ok"
    if age_seconds <= 30 * 24 * 60 * 60:
        return "warn"
    return "danger"


def _admin_ops_path_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime if path.exists() else 0.0
    except OSError:
        return 0.0


def _admin_maintenance_context(deps: AdminManagementRouteDeps) -> dict[str, object]:
    analytics_db = deps.ensure_analytics_db()
    events = deps.events_with_catalog_keys(deps.list_tool_run_events(analytics_db, limit=5000))
    script_directory = deps.script_directory()
    catalog_tools = deps.catalog_entries(script_directory, user=getattr(g, "auth_user", None), include_hidden=True)
    tool_lookup = {str(tool.get("catalog_key") or ""): tool for tool in catalog_tools}
    usage_stats = deps.catalog_usage_stats(events)

    total_runs = len(events)
    success_runs = sum(1 for event in events if event.get("status") == "success")
    failed_events = [event for event in events if str(event.get("status") or "") != "success"]
    success_rate = round((success_runs / total_runs) * 100, 1) if total_runs else 0.0
    seven_days_ago = time.time() - 7 * 24 * 60 * 60
    last_7d_runs = sum(1 for event in events if float(event.get("created_at") or 0) >= seven_days_ago)

    # Full disk accounting can take seconds on production data. Keep it out of
    # the HTML request; /api/storage-status supplies one coherent snapshot.
    storage = {"runtime_total_label": "统计中…"}
    runtime_folders = _admin_ops_runtime_folders(deps)
    script_summary = script_directory.get("summary") if isinstance(script_directory.get("summary"), dict) else {}
    official_tool_count = len(deps.tool_catalog)
    shared_script_count = int(script_summary.get("total") or 0)
    upload_total = deps.count_upload_events(analytics_db)
    generated_total = deps.count_generated_file_events(analytics_db)
    ai_total = deps.count_ai_events(analytics_db)

    live_status = [
        {"label": f"本机 {deps.port}", "value": "运行中", "icon": "monitor", "tone": "ok"},
        {"label": "线上 /health", "value": "正常 200", "icon": "globe-2", "tone": "ok"},
        {"label": "Runtime", "value": storage["runtime_total_label"], "storage_key": "runtime_total_label", "icon": "database", "tone": "ok" if deps.runtime_dir.exists() else "warn"},
        {"label": "Analytics DB", "value": "正常" if deps.analytics_db_path.exists() else "待创建", "icon": "hard-drive", "tone": "ok" if deps.analytics_db_path.exists() else "warn"},
    ]
    metrics = [
        {"label": "成功率", "value": f"{success_rate}%", "detail": f"成功 {success_runs} / 失败 {len(failed_events)}", "icon": "activity", "tone": "success"},
        {"label": "工具运行", "value": str(total_runs), "detail": "总运行次数", "icon": "line-chart", "tone": "cyan"},
        {"label": "上传归档", "value": str(upload_total), "detail": "已归档原始文件", "icon": "cloud-upload", "tone": "blue"},
        {"label": "生成文件", "value": str(generated_total), "detail": "已归档输出结果", "icon": "file-text", "tone": "gold"},
        {"label": "近 7 天运行", "value": str(last_7d_runs), "detail": "最近活跃度", "icon": "bar-chart-3", "tone": "magenta"},
        {"label": "Runtime 数据", "value": storage["runtime_total_label"], "storage_key": "runtime_total_label", "detail": "当前运行数据占用", "icon": "database-zap", "tone": "mint"},
    ]

    architecture_nodes = [
        {"label": "Nginx", "detail": "反向代理 / 端口 80", "icon": "hexagon", "tone": "ok"},
        {"label": "Gunicorn", "detail": "WSGI 进程管理", "icon": "server", "tone": "ok"},
        {"label": "Flask", "detail": f"应用服务 / 端口 {deps.port}", "icon": "flask-conical", "tone": "cyan"},
        {"label": "SQLite", "detail": "用户 / Analytics DB", "icon": "database", "tone": "blue"},
        {"label": "Runtime", "detail": storage["runtime_total_label"], "storage_key": "runtime_total_label", "icon": "folder-open", "tone": "mint"},
        {"label": "Processors", "detail": "正式工具处理器", "icon": "settings-2", "tone": "gold"},
        {"label": "Scripts", "detail": f"{shared_script_count} 个共享脚本", "icon": "square-terminal", "tone": "amber"},
        {"label": "AI / DingTalk", "detail": f"AI 记录 {ai_total} 条", "icon": "bot", "tone": "magenta"},
        {"label": "Changxiang", "detail": "历史导出数据库", "icon": "cloud", "tone": "cyan"},
    ]

    department_icon_map = {
        "sales": "megaphone",
        "purchase": "shopping-cart",
        "finance": "circle-dollar-sign",
        "data": "database",
        "quality": "shield-check",
        "design": "palette",
    }
    department_rows = []
    global_max_tool_runs = max((int(stats.get("total_runs") or 0) for stats in usage_stats.values()), default=1)
    global_max_recent_runs = max((int(stats.get("last_7d_runs") or 0) for stats in usage_stats.values()), default=1)
    for department in deps.departments:
        department_id = str(department.get("id") or "")
        department_tools = [tool for tool in catalog_tools if str(tool.get("department_id") or "") == department_id]
        top_tools = []
        department_total_runs = 0
        department_success_runs = 0
        department_last_7d_runs = 0
        for tool in department_tools:
            catalog_key = str(tool.get("catalog_key") or "")
            stats = usage_stats.get(catalog_key, {})
            runs = int(stats.get("total_runs") or 0)
            if runs <= 0:
                continue
            success_for_tool = int(stats.get("success_runs") or 0)
            last_7d_for_tool = int(stats.get("last_7d_runs") or 0)
            success_rate_for_tool = round((success_for_tool / runs) * 100, 1) if runs else 0.0
            department_total_runs += runs
            department_success_runs += success_for_tool
            department_last_7d_runs += last_7d_for_tool
            top_tools.append(
                {
                    "name": str(tool.get("name") or stats.get("tool_name") or catalog_key),
                    "runs": runs,
                    "last_7d_runs": last_7d_for_tool,
                    "success_rate": success_rate_for_tool,
                    "percent": max(8, round((runs / global_max_tool_runs) * 100, 1)) if global_max_tool_runs else 0,
                    "percent_runs": max(8, round((runs / global_max_tool_runs) * 100, 1)) if global_max_tool_runs else 0,
                    "percent_recent": max(8, round((last_7d_for_tool / global_max_recent_runs) * 100, 1)) if last_7d_for_tool and global_max_recent_runs else 0,
                    "percent_success": success_rate_for_tool,
                }
            )
        top_tools.sort(key=lambda item: (-int(item["runs"]), str(item["name"])))
        department_success_rate = round((department_success_runs / department_total_runs) * 100, 1) if department_total_runs else 0.0
        department_rows.append(
            {
                "id": department_id,
                "name": str(department.get("name") or department_id),
                "icon": department_icon_map.get(department_id, "boxes"),
                "tool_count": len(department_tools),
                "total_runs": department_total_runs,
                "last_7d_runs": department_last_7d_runs,
                "success_rate": department_success_rate,
                "top_tools": top_tools[:3],
            }
        )
    department_trend_rows = _admin_ops_department_trend_rows(
        events,
        deps.departments,
        tool_lookup,
        department_icon_map,
    )

    alerts: list[dict[str, object]] = []
    failed_by_tool: dict[str, dict[str, object]] = {}
    for event in failed_events:
        catalog_key = str(event.get("catalog_key") or event.get("tool_key") or "")
        item = failed_by_tool.setdefault(
            catalog_key,
            {"count": 0, "latest": 0.0, "name": str(event.get("tool_name") or catalog_key), "source": str(event.get("source_kind") or "")},
        )
        item["count"] = int(item["count"]) + 1
        created_at = float(event.get("created_at") or 0)
        if created_at > float(item.get("latest") or 0):
            item["latest"] = created_at
            catalog_tool = tool_lookup.get(catalog_key)
            item["name"] = str((catalog_tool or {}).get("name") or event.get("tool_name") or catalog_key)
            item["source"] = deps.safe_error_summary(event.get("error_message") or event.get("source_kind"))
    for item in sorted(failed_by_tool.values(), key=lambda value: (-int(value["count"]), -float(value["latest"])))[:2]:
        alerts.append(
            {
                "title": f"{item['name']} 失败 {item['count']} 次",
                "detail": str(item.get("source") or "请查看失败记录和运行日志。"),
                "source": "来源：tool_run_events",
                "time_label": admin_ops_short_time(item.get("latest")),
                "icon": "triangle-alert",
                "tone": "danger",
                "route": url_for("admin_usage"),
            }
        )

    packaging_project_count = 0
    try:
        packaging_projects = deps.list_packaging_approval_projects(deps.ensure_packaging_approval_db(), limit=200)
        packaging_project_count = len(packaging_projects)
        packaging_latest_at = max((float(project.get("updated_at") or 0) for project in packaging_projects), default=0.0)
    except Exception:
        packaging_latest_at = 0.0
    if packaging_project_count:
        alerts.append(
            {
                "title": "包装设计稿确认预览已就绪",
                "detail": f"当前有 {packaging_project_count} 个包装确认项目，预览图和 AI 参考表会归档到 runtime。",
                "source": "来源：packaging_approval",
                "time_label": admin_ops_short_time(packaging_latest_at),
                "icon": "check-circle-2",
                "tone": "ok",
                "route": url_for("packaging_approval_home"),
            }
        )

    dingtalk_log_count = admin_ops_line_count(deps.packaging_approval_dingtalk_log_path)
    alerts.append(
        {
            "title": "钉钉通知发送记录",
            "detail": f"包装确认通知日志 {dingtalk_log_count} 条；Webhook 未配置时业务流程会安全跳过通知。",
            "source": "来源：dingtalk_notifications.jsonl",
            "time_label": admin_ops_short_time(
                deps.packaging_approval_dingtalk_log_path.stat().st_mtime
                if deps.packaging_approval_dingtalk_log_path.exists()
                else 0
            ),
            "icon": "bell-ring",
            "tone": "ok" if dingtalk_log_count else "warn",
            "route": url_for("admin_tools"),
        }
    )
    alerts = alerts[:5]

    deployment_script_ready = (deps.runtime_dir / "update-local-tools-portal.command").exists()
    deployment_steps = [
        {"label": "本地环境检查", "detail": "python3 deploy/update_from_runtime.py --dry-run", "status": "标准入口", "icon": "check-circle-2", "tone": "ok"},
        {"label": "代码同步", "detail": "通过 runtime 记录的 update-local-tools-portal.command 推送", "status": "脚本就绪" if deployment_script_ready else "待检查", "icon": "git-branch", "tone": "ok" if deployment_script_ready else "warn"},
        {"label": "服务重启", "detail": "local-tools-portal.service / Gunicorn", "status": "线上执行", "icon": "rotate-cw", "tone": "warn"},
        {"label": "/health 检查", "detail": "Flask 健康路由返回 200", "status": "当前正常", "icon": "heart-pulse", "tone": "ok"},
        {"label": "登录态冒烟", "detail": "管理员后台和目标工具页使用登录会话验证", "status": "需登录", "icon": "shield-check", "tone": "ok"},
    ]
    terminal_lines = [
        f"[{time.strftime('%H:%M:%S')}] 维护中心已读取 Analytics DB 与 Runtime 状态",
        f"[{time.strftime('%H:%M:%S')}] tools={official_tool_count}, scripts={shared_script_count}, runs={total_runs}, success_rate={success_rate}%",
        f"[{time.strftime('%H:%M:%S')}] deploy dry-run: python3 deploy/update_from_runtime.py --dry-run",
    ]

    recent_runs = []
    for event in events[:8]:
        catalog_key = str(event.get("catalog_key") or "")
        catalog_tool = tool_lookup.get(catalog_key)
        is_success = str(event.get("status") or "") == "success"
        recent_runs.append(
            {
                **event,
                "display_tool_name": str((catalog_tool or {}).get("name") or event.get("tool_name") or event.get("tool_key") or ""),
                "display_department_name": str((catalog_tool or {}).get("department_name") or deps.department_name_by_id(event.get("department_id"))),
                "status_label": "成功" if is_success else "失败",
                "status_tone": "ok" if is_success else "danger",
                "duration_label": admin_ops_duration_label(event.get("duration_ms")),
                "actor_label": str(event.get("display_name") or event.get("username") or "系统"),
                "age_label": admin_ops_age_label(event.get("created_at")),
            }
        )

    latest_event_at = max((float(event.get("created_at") or 0) for event in events), default=0.0)
    upload_archive_mtime = _admin_ops_path_mtime(deps.upload_archive_dir)
    generated_archive_mtime = _admin_ops_path_mtime(deps.generated_file_archive_dir)
    freshness_items = [
        {
            "label": "Analytics DB",
            "value": admin_ops_age_label(max(latest_event_at, _admin_ops_path_mtime(analytics_db))),
            "detail": f"运行 {total_runs} / 上传 {upload_total} / 生成 {generated_total}",
            "tone": _admin_ops_freshness_tone(max(latest_event_at, _admin_ops_path_mtime(analytics_db))),
        },
        {
            "label": "上传归档",
            "value": admin_ops_age_label(upload_archive_mtime),
            "detail": "统计中…",
            "storage_key": "upload_archive_label",
            "tone": _admin_ops_freshness_tone(upload_archive_mtime),
        },
        {
            "label": "生成文件",
            "value": admin_ops_age_label(generated_archive_mtime),
            "detail": "统计中…",
            "storage_key": "generated_archive_label",
            "tone": _admin_ops_freshness_tone(generated_archive_mtime),
        },
    ]

    return {
        "live_status": live_status,
        "metrics": metrics,
        "architecture_nodes": architecture_nodes,
        "architecture_status": f"{official_tool_count} 个网页工具 / {shared_script_count} 个共享脚本",
        "generated_at_label": time.strftime("%Y-%m-%d %H:%M:%S"),
        "run_trend_rows": _admin_ops_run_trend_rows(events),
        "department_trend_rows": department_trend_rows,
        "department_rows": department_rows,
        "alerts": alerts,
        "deployment_steps": deployment_steps,
        "deploy_updated_label": "更新脚本已就绪" if deployment_script_ready else "更新脚本待检查",
        "terminal_lines": terminal_lines,
        "runtime_folders": runtime_folders,
        "freshness_items": freshness_items,
        "storage_total_label": str(storage["runtime_total_label"]),
        "storage_used_percent": float(storage.get("used_percent") or 0),
        "recent_runs": recent_runs,
    }


def admin_index(deps: AdminManagementRouteDeps):
    return redirect(url_for("admin_users"))


def _admin_guest_tool_groups(
    deps: AdminManagementRouteDeps,
) -> tuple[list[dict[str, object]], frozenset[str]]:
    script_directory = deps.script_directory()
    catalog_entries = deps.catalog_entries(
        script_directory,
        user=getattr(g, "auth_user", None),
        include_hidden=True,
    )
    catalog_by_key = {
        str(item.get("catalog_key") or "").strip(): item
        for item in catalog_entries
        if str(item.get("catalog_key") or "").strip()
    }

    choices: dict[str, dict[str, object]] = {}
    for tool in deps.tool_catalog:
        tool_id = str(tool.get("id") or "").strip()
        if not tool_id:
            continue
        catalog_key = f"official:{tool_id}"
        catalog_item = catalog_by_key.get(catalog_key, {})
        department_id = str(
            catalog_item.get("department_id")
            or tool.get("department_id")
            or tool.get("department")
            or "unassigned"
        ).strip().lower()
        department_name = str(
            catalog_item.get("department_name")
            or tool.get("department_name")
            or deps.department_name_by_id(department_id)
            or "待分类"
        ).strip()
        choices[catalog_key] = {
            "catalog_key": catalog_key,
            "name": str(catalog_item.get("name") or tool.get("name") or tool_id),
            "summary": str(catalog_item.get("summary") or tool.get("summary") or ""),
            "department_id": department_id or "unassigned",
            "department_name": department_name or "待分类",
            "source_kind_label": "正式工具",
        }

    for item in catalog_entries:
        catalog_key = str(item.get("catalog_key") or "").strip()
        if str(item.get("source_kind") or "").strip() != "script" or not catalog_key.startswith("script:"):
            continue
        department_id = str(item.get("department_id") or "unassigned").strip().lower()
        department_name = str(
            item.get("department_name")
            or deps.department_name_by_id(department_id)
            or "待分类"
        ).strip()
        choices[catalog_key] = {
            "catalog_key": catalog_key,
            "name": str(item.get("name") or catalog_key),
            "summary": str(item.get("summary") or ""),
            "department_id": department_id or "unassigned",
            "department_name": department_name or "待分类",
            "source_kind_label": "脚本工具",
        }

    department_order = {
        str(department.get("id") or "").strip().lower(): index
        for index, department in enumerate(deps.departments)
    }
    grouped: dict[str, dict[str, object]] = {}
    for choice in choices.values():
        department_id = str(choice["department_id"])
        group = grouped.setdefault(
            department_id,
            {
                "id": department_id,
                "name": str(choice["department_name"]),
                "tools": [],
            },
        )
        group["tools"].append(choice)

    groups = sorted(
        grouped.values(),
        key=lambda group: (
            department_order.get(str(group["id"]), len(department_order)),
            str(group["name"]),
        ),
    )
    for group in groups:
        group["tools"].sort(
            key=lambda tool: (
                str(tool["source_kind_label"]),
                str(tool["name"]).lower(),
                str(tool["catalog_key"]),
            )
        )
    return groups, frozenset(choices)


def _admin_access_policy_from_form(valid_tool_keys: frozenset[str]) -> dict[str, object]:
    account_type = str(request.form.get("account_type") or ACCOUNT_TYPE_INTERNAL).strip().lower()
    if account_type not in {ACCOUNT_TYPE_INTERNAL, ACCOUNT_TYPE_GUEST}:
        raise ValueError("账号类型无效。")

    submitted_tool_keys = tuple(
        sorted(
            {
                str(value or "").strip()
                for value in request.form.getlist("allowed_tool_keys")
                if str(value or "").strip()
            }
        )
    )
    if any(catalog_key not in valid_tool_keys for catalog_key in submitted_tool_keys):
        raise ValueError("包含无效的工具授权。")

    if account_type == ACCOUNT_TYPE_GUEST:
        return {
            "role": ROLE_USER,
            "account_type": ACCOUNT_TYPE_GUEST,
            "expires_at": parse_guest_expiration(request.form.get("expires_at", "")),
            "allowed_tool_keys": submitted_tool_keys,
        }

    role = str(request.form.get("role") or ROLE_USER).strip().lower()
    if role not in {ROLE_ADMIN, ROLE_USER}:
        raise ValueError("用户角色无效。")
    return {
        "role": role,
        "account_type": ACCOUNT_TYPE_INTERNAL,
        "expires_at": None,
        "allowed_tool_keys": (),
    }


def _admin_assert_role_change_allowed(
    db_path: Path,
    *,
    current_user: dict[str, object],
    target_user: dict[str, object],
    role: str,
) -> None:
    if int(target_user["id"]) == int(current_user["id"]) and role != ROLE_ADMIN:
        raise ValueError("不能把当前登录账号降级为普通用户。")
    if (
        str(target_user.get("role") or "") == ROLE_ADMIN
        and str(target_user.get("account_type") or "") == ACCOUNT_TYPE_INTERNAL
        and role != ROLE_ADMIN
        and bool(target_user.get("is_active"))
        and active_admin_count(db_path) <= 1
    ):
        raise ValueError("至少需要保留一个启用状态的管理员账号。")


def _admin_user_access_views(
    users: list[dict[str, object]],
    tool_access_groups: list[dict[str, object]],
) -> list[dict[str, object]]:
    tool_name_by_key = {
        str(tool["catalog_key"]): str(tool["name"])
        for group in tool_access_groups
        for tool in group["tools"]
    }
    rows: list[dict[str, object]] = []
    for raw_user in users:
        user = dict(raw_user)
        allowed_tool_keys = [
            str(value or "").strip()
            for value in user.get("allowed_tool_keys", ())
            if str(value or "").strip()
        ]
        allowed_tool_names = [
            tool_name_by_key[catalog_key]
            for catalog_key in allowed_tool_keys
            if catalog_key in tool_name_by_key
        ]
        unknown_tool_count = sum(
            1 for catalog_key in allowed_tool_keys if catalog_key not in tool_name_by_key
        )
        user.update(
            {
                "allowed_tool_keys": allowed_tool_keys,
                "allowed_tool_count": len(allowed_tool_keys),
                "allowed_tool_names": allowed_tool_names,
                "unknown_tool_count": unknown_tool_count,
                "expires_at_input": format_guest_expiration(user.get("expires_at")),
                "is_expired": is_user_expired(user),
            }
        )
        rows.append(user)
    return rows


def admin_users(deps: AdminManagementRouteDeps):
    current_user = getattr(g, "auth_user", None)
    if not deps.is_admin(current_user):
        return redirect(url_for("index"))

    db_path = deps.ensure_auth_store()
    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        try:
            if action == "create_user":
                username = validate_username(request.form.get("username", ""))
                password = request.form.get("password", "")
                password_confirm = request.form.get("password_confirm", "")
                validate_password(password)
                if password != password_confirm:
                    raise ValueError("两次输入的密码不一致。")
                _tool_access_groups, valid_tool_keys = _admin_guest_tool_groups(deps)
                access_policy = _admin_access_policy_from_form(valid_tool_keys)
                create_user(
                    db_path,
                    username=username,
                    password=password,
                    role=str(access_policy["role"]),
                    display_name=username,
                    department_id=request.form.get("department_id", ""),
                    job_title=request.form.get("job_title", ""),
                    dingtalk_mobile=request.form.get("dingtalk_mobile", ""),
                    dingtalk_userid=request.form.get("dingtalk_userid", ""),
                    dingtalk_unionid=request.form.get("dingtalk_unionid", ""),
                    dingtalk_mention_name=request.form.get("dingtalk_mention_name", ""),
                    account_type=str(access_policy["account_type"]),
                    expires_at=access_policy["expires_at"],
                    allowed_tool_keys=access_policy["allowed_tool_keys"],
                )
                flash("用户已创建。")
            elif action == "update_profile":
                user_id = int(request.form.get("user_id", "0"))
                update_user_profile(
                    db_path,
                    user_id,
                    display_name=request.form.get("display_name", ""),
                    department_id=request.form.get("department_id", ""),
                    job_title=request.form.get("job_title", ""),
                    dingtalk_mobile=request.form.get("dingtalk_mobile", ""),
                    dingtalk_userid=request.form.get("dingtalk_userid", ""),
                    dingtalk_unionid=request.form.get("dingtalk_unionid", ""),
                    dingtalk_mention_name=request.form.get("dingtalk_mention_name", ""),
                )
                flash("用户资料已更新。")
            elif action == "reset_password":
                user_id = int(request.form.get("user_id", "0"))
                new_password = request.form.get("new_password", "")
                password_confirm = request.form.get("password_confirm", "")
                if new_password != password_confirm:
                    raise ValueError("两次输入的新密码不一致。")
                update_user_password(db_path, user_id, new_password)
                flash("密码已重置。")
            elif action == "toggle_active":
                user_id = int(request.form.get("user_id", "0"))
                target_active = request.form.get("target_active", "1") == "1"
                target_user = get_user_by_id(db_path, user_id)
                if target_user is None:
                    raise ValueError("用户不存在。")
                if int(target_user["id"]) == int(current_user["id"]) and not target_active:
                    raise ValueError("不能停用当前登录的管理员账号。")
                if (
                    str(target_user.get("role") or "") == ROLE_ADMIN
                    and str(target_user.get("account_type") or "") == ACCOUNT_TYPE_INTERNAL
                    and bool(target_user.get("is_active"))
                    and not target_active
                    and active_admin_count(db_path) <= 1
                ):
                    raise ValueError("至少需要保留一个启用状态的管理员账号。")
                update_user_status(db_path, user_id, target_active)
                flash("账号状态已更新。")
            elif action == "set_role":
                user_id = int(request.form.get("user_id", "0"))
                role = str(request.form.get("role") or ROLE_USER).strip().lower()
                target_user = get_user_by_id(db_path, user_id)
                if target_user is None:
                    raise ValueError("用户不存在。")
                _admin_assert_role_change_allowed(
                    db_path,
                    current_user=current_user,
                    target_user=target_user,
                    role=role,
                )
                update_user_role(db_path, user_id, role)
                flash("用户角色已更新。")
            elif action == "update_access_policy":
                user_id = int(request.form.get("user_id", "0"))
                target_user = get_user_by_id(db_path, user_id)
                if target_user is None:
                    raise ValueError("用户不存在。")
                _tool_access_groups, valid_tool_keys = _admin_guest_tool_groups(deps)
                access_policy = _admin_access_policy_from_form(valid_tool_keys)
                role = str(access_policy["role"])
                _admin_assert_role_change_allowed(
                    db_path,
                    current_user=current_user,
                    target_user=target_user,
                    role=role,
                )
                update_user_access_policy(
                    db_path,
                    user_id,
                    role=role,
                    account_type=str(access_policy["account_type"]),
                    expires_at=access_policy["expires_at"],
                    allowed_tool_keys=access_policy["allowed_tool_keys"],
                )
                flash("账号类型、角色和工具授权已更新。")
            elif action == "toggle_product_library_editor":
                user_id = int(request.form.get("user_id", "0"))
                target_user = get_user_by_id(db_path, user_id)
                if target_user is None:
                    raise ValueError("用户不存在。")
                if str(target_user.get("account_type") or "") == ACCOUNT_TYPE_GUEST:
                    raise ValueError("游客账号只能浏览产品资料库，不能开通维护权限。")
                set_product_library_editor_permission(
                    deps.ensure_product_library_db(),
                    user_id=user_id,
                    can_edit=request.form.get("can_edit", "0") == "1",
                    updated_by_user_id=deps.current_user_id(),
                )
                flash("产品资料库维护权限已更新。")
            elif action == "toggle_feature_access":
                user_id = int(request.form.get("user_id", "0"))
                feature_key = (request.form.get("feature_key") or "").strip()
                if feature_key not in deps.feature_access_control_map:
                    raise ValueError("功能授权项无效。")
                if get_user_by_id(db_path, user_id) is None:
                    raise ValueError("用户不存在。")
                set_feature_access_permission(
                    deps.ensure_preferences_db(),
                    feature_key=feature_key,
                    user_id=user_id,
                    can_access=request.form.get("can_access", "0") == "1",
                    updated_by_user_id=deps.current_user_id(),
                )
                flash(f"{deps.feature_access_control_map[feature_key]['label']}授权已更新。")
            elif action == "delete_user":
                user_id = int(request.form.get("user_id", "0"))
                target_user = get_user_by_id(db_path, user_id)
                if target_user is None:
                    raise ValueError("用户不存在。")
                if int(target_user["id"]) == int(current_user["id"]):
                    raise ValueError("不能删除当前登录的管理员账号。")
                if (
                    str(target_user.get("role") or "") == ROLE_ADMIN
                    and str(target_user.get("account_type") or "") == ACCOUNT_TYPE_INTERNAL
                    and bool(target_user.get("is_active"))
                    and active_admin_count(db_path) <= 1
                ):
                    raise ValueError("至少需要保留一个启用状态的管理员账号。")
                delete_user(db_path, user_id)
                flash("用户已删除。")
            else:
                raise ValueError("未识别的管理员操作。")
        except Exception as exc:
            flash(f"操作失败：{exc}")
        return redirect(url_for("admin_users"))

    tool_access_groups, _valid_tool_keys = _admin_guest_tool_groups(deps)
    users = _admin_user_access_views(deps.list_users(db_path), tool_access_groups)
    return render_template(
        "admin_users.html",
        users=users,
        active_admin_total=active_admin_count(db_path),
        departments=deps.departments,
        tool_access_groups=tool_access_groups,
        product_library_editor_map=deps.product_library_editor_map(),
        feature_access_controls=deps.feature_access_controls(),
        feature_access_map=deps.feature_access_map(),
    )


def admin_maintenance(deps: AdminManagementRouteDeps):
    return render_template("admin_maintenance.html", **_admin_maintenance_context(deps))


def admin_tools(deps: AdminManagementRouteDeps):
    script_directory = deps.script_directory()
    catalog_tools = deps.catalog_entries(script_directory, user=getattr(g, "auth_user", None), include_hidden=True)
    context = deps.base_template_context(script_directory)
    context.update(
        catalog_tools=catalog_tools,
        departments=deps.departments,
        dingtalk_bot=admin_dingtalk_bot_view("primary", deps),
        dingtalk_test_bot=admin_dingtalk_bot_view("test", deps),
    )
    return render_template("admin_tools.html", **context)


def admin_dingtalk_bot_control(deps: AdminManagementRouteDeps):
    channel = str(request.form.get("channel") or "primary").strip().lower()
    if channel not in {"primary", "test"}:
        channel = "primary"
    action = str(request.form.get("action") or "").strip().lower()
    enabled = action == "enable"
    if enabled and not deps.dingtalk_bot_config(channel).webhook.strip():
        flash("机器人地址未配置，不能启用。")
    else:
        write_dingtalk_bot_runtime_state(
            deps.dingtalk_bot_state_path(channel),
            enabled=enabled,
            updated_by=deps.display_name(getattr(g, "auth_user", None)) or "管理员",
            source="admin_tools",
        )
        flash(("测试机器人" if channel == "test" else "正式机器人") + ("已启用。" if enabled else "已关闭。"))
    anchor = deps.safe_next_url(request.form.get("return_to", ""))
    return redirect(anchor or url_for("admin_tools"))


def admin_dingtalk_test_message(deps: AdminManagementRouteDeps):
    config = deps.dingtalk_bot_config("test")
    if not config.ready:
        flash("测试机器人未启用或未配置地址，不能发送测试消息。")
        return redirect(url_for("admin_tools"))

    detail_url = deps.external_url_for("packaging_approval_home")
    actor_name = deps.display_name(getattr(g, "auth_user", None)) or "管理员"
    markdown = "\n".join(
        [
            "### 包装设计稿提醒：测试消息 🧪",
            "",
            "- **项目**：测试机器人连接验证",
            "- **当前版本**：V1",
            "- **动作**：发送测试消息 🧪",
            f"- **操作人**：{actor_name}",
            "- **接收人**：测试群",
            "",
            f"[打开确认页面]({detail_url})",
            "",
            "请查看测试提醒格式",
        ]
    )
    result = deps.send_markdown_message(
        config,
        title="包装设计稿测试消息",
        markdown=markdown,
    )
    deps.packaging_approval_dingtalk_log(
        {
            "created_at": time.time(),
            "event_key": "admin_test_message",
            "project_id": None,
            "version_id": None,
            "status": result.status,
            "message": result.message,
            "errcode": result.errcode,
            "recipient_count": 0,
            "at_mobile_count": 0,
            "at_userid_count": 0,
            "mention_name_count": 0,
        },
        channel="test",
    )
    flash("测试消息已发送。" if result.status == "sent" else f"测试消息发送结果：{result.status} {result.message}")
    return redirect(url_for("admin_tools"))


def admin_tool_overrides(deps: AdminManagementRouteDeps):
    catalog_key = (request.form.get("catalog_key") or "").strip()
    sort_order_text = (request.form.get("sort_order") or "").strip()
    sort_order = None
    if sort_order_text:
        try:
            sort_order = int(sort_order_text)
        except Exception:
            flash("排序数字必须是整数。")
            return redirect(url_for("admin_tools"))

    try:
        upsert_tool_catalog_override(
            deps.ensure_preferences_db(),
            catalog_key=catalog_key,
            display_name=request.form.get("display_name", ""),
            summary=request.form.get("summary", ""),
            department_id=request.form.get("department_id", ""),
            subsection_id=request.form.get("subsection_id", ""),
            is_hidden=request.form.get("is_hidden") == "1",
            is_featured=request.form.get("is_featured") == "1",
            sort_order=sort_order,
            updated_by_user_id=deps.current_user_id(),
        )
        flash("工具展示配置已保存。")
    except Exception as exc:
        flash(f"工具展示配置保存失败：{exc}")

    anchor = deps.safe_next_url(request.form.get("return_to", ""))
    return redirect(anchor or url_for("admin_tools"))


@dataclass(frozen=True)
class AdminObservationRouteDeps:
    admin_console_path: str
    ensure_analytics_db: Callable[[], Path]
    ensure_auth_store: Callable[[], Path]
    decode_json_text: Callable[[object, object], object]
    download_archived_user_file: Callable[..., object | None]
    upload_archive_dir: Path
    generated_file_archive_dir: Path
    count_generated_file_events: Callable[..., int]
    count_upload_events: Callable[..., int]
    list_generated_file_events: Callable[..., list[dict[str, object]]]
    list_upload_events: Callable[..., list[dict[str, object]]]
    get_upload_event: Callable[..., dict[str, object] | None]
    get_generated_file_event: Callable[..., dict[str, object] | None]
    count_ai_events: Callable[..., int]
    list_ai_events: Callable[..., list[dict[str, object]]]
    list_tool_run_events: Callable[..., list[dict[str, object]]]
    script_directory: Callable[[], dict[str, object]]
    catalog_entries: Callable[..., list[dict[str, object]]]
    catalog_key_for_tool_run: Callable[[object, object], str]
    department_name_by_id: Callable[[object], str]
    catalog_usage_stats: Callable[[list[dict[str, object]]], dict[str, dict[str, object]]]
    user_tool_usage_matrix: Callable[..., list[dict[str, object]]]
    user_usage_summary: Callable[..., list[dict[str, object]]]
    list_users: Callable[[Path], list[dict[str, object]]]
    departments: list[dict[str, object]]
    dingtalk_usage_bot_config: Callable[[], Any]
    dingtalk_usage_dashboard_log: Callable[[dict[str, object]], None]
    dingtalk_usage_dashboard_log_path: Path
    usage_dashboard_snapshot: Callable[[], dict[str, object]]
    site_analytics_summary: Callable[[], dict[str, object]]
    external_url_for: Callable[..., str]
    build_dingtalk_usage_markdown: Callable[..., str]
    send_markdown_message: Callable[..., Any]
    current_user_id: Callable[[], int | None]
    display_name: Callable[[dict[str, object] | None], str]
    is_admin: Callable[[dict[str, object] | None], bool]
    storage_status_context: Callable[..., dict[str, object]]
    safe_error_summary: Callable[..., str]


def register_admin_observation_routes(app: Flask, deps: AdminObservationRouteDeps) -> None:
    base = deps.admin_console_path
    app.add_url_rule(f"{base}/uploads", endpoint="admin_uploads", view_func=lambda: admin_uploads(deps), methods=["GET"])
    app.add_url_rule(
        f"{base}/uploads/<int:upload_id>/download",
        endpoint="admin_upload_download",
        view_func=lambda upload_id: admin_upload_download(deps, upload_id),
        methods=["GET"],
    )
    app.add_url_rule(
        f"{base}/generated-files/<int:file_id>/download",
        endpoint="admin_generated_download",
        view_func=lambda file_id: admin_generated_download(deps, file_id),
        methods=["GET"],
    )
    app.add_url_rule(f"{base}/ai", endpoint="admin_ai_logs", view_func=lambda: admin_ai_logs(deps), methods=["GET"])
    app.add_url_rule(f"{base}/usage", endpoint="admin_usage", view_func=lambda: admin_usage(deps), methods=["GET"])
    app.add_url_rule(
        f"{base}/usage/dingtalk-dashboard",
        endpoint="admin_dingtalk_usage_dashboard",
        view_func=lambda: admin_dingtalk_usage_dashboard(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        f"{base}/usage/dingtalk-dashboard.json",
        endpoint="admin_dingtalk_usage_dashboard_api",
        view_func=lambda: admin_dingtalk_usage_dashboard_api(deps),
        methods=["GET"],
    )
    app.add_url_rule(
        f"{base}/usage/dingtalk-dashboard/send",
        endpoint="admin_send_dingtalk_usage_dashboard",
        view_func=lambda: admin_send_dingtalk_usage_dashboard(deps),
        methods=["POST"],
    )
    app.add_url_rule(f"{base}/storage", endpoint="admin_storage", view_func=lambda: admin_storage(deps), methods=["GET"])
    app.add_url_rule(
        "/api/storage-status",
        endpoint="storage_status_api",
        view_func=lambda: admin_storage_status_api(deps),
        methods=["GET"],
    )


def _positive_query_int(name: str, default: int = 1) -> int:
    try:
        value = int(str(request.args.get(name, default)).strip() or default)
    except (TypeError, ValueError):
        value = int(default)
    return max(value, 1)


def _pagination_context(total: int, page: int, page_size: int) -> dict[str, object]:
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


def _pagination_context_with_urls(
    total: int,
    page: int,
    page_size: int,
    *,
    page_param: str,
    endpoint: str,
    anchor: str | None = None,
) -> dict[str, object]:
    context = _pagination_context(total, page, page_size)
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


def _slice_for_pagination(items: list[dict[str, object]], pagination: dict[str, object]) -> list[dict[str, object]]:
    offset = int(pagination.get("offset") or 0)
    page_size = int(pagination.get("page_size") or 10)
    return items[offset : offset + page_size]


def _events_with_catalog_keys(events: list[dict[str, object]], deps: AdminObservationRouteDeps) -> list[dict[str, object]]:
    normalized = []
    for event in events:
        item = dict(event)
        item["catalog_key"] = deps.catalog_key_for_tool_run(item.get("tool_key"), item.get("source_kind"))
        item["output_names"] = deps.decode_json_text(item.get("output_names_json"), [])
        item["metadata"] = deps.decode_json_text(item.get("metadata_json"), {})
        item["error_summary"] = deps.safe_error_summary(item.get("error_message"))
        normalized.append(item)
    return normalized


def _admin_usage_output_summary(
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


def _line_count(path: Path) -> int:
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


def admin_uploads(deps: AdminObservationRouteDeps):
    analytics_db = deps.ensure_analytics_db()
    page_size = 10
    generated_total = deps.count_generated_file_events(analytics_db)
    uploads_total = deps.count_upload_events(analytics_db)
    generated_pagination = _pagination_context(
        generated_total,
        _positive_query_int("generated_page", 1),
        page_size,
    )
    uploads_pagination = _pagination_context(
        uploads_total,
        _positive_query_int("uploads_page", 1),
        page_size,
    )
    generated_files = deps.list_generated_file_events(
        analytics_db,
        limit=page_size,
        offset=int(generated_pagination["offset"]),
    )
    for item in generated_files:
        item["metadata"] = deps.decode_json_text(item.get("metadata_json"), {})
    return render_template(
        "admin_uploads.html",
        uploads=deps.list_upload_events(
            analytics_db,
            limit=page_size,
            offset=int(uploads_pagination["offset"]),
        ),
        generated_files=generated_files,
        generated_total=generated_total,
        uploads_total=uploads_total,
        generated_pagination=generated_pagination,
        uploads_pagination=uploads_pagination,
    )


def admin_upload_download(deps: AdminObservationRouteDeps, upload_id: int):
    event = deps.get_upload_event(deps.ensure_analytics_db(), upload_id)
    if event is None:
        flash("上传记录不存在。")
        return redirect(url_for("admin_uploads"))

    response = deps.download_archived_user_file(
        deps.upload_archive_dir,
        str(event.get("archive_relpath") or ""),
        download_name=str(event.get("original_name") or "上传文件"),
    )
    if response is None:
        return redirect(url_for("admin_uploads"))
    return response


def admin_generated_download(deps: AdminObservationRouteDeps, file_id: int):
    event = deps.get_generated_file_event(deps.ensure_analytics_db(), file_id)
    if event is None:
        flash("生成文件记录不存在。")
        return redirect(url_for("admin_uploads"))

    response = deps.download_archived_user_file(
        deps.generated_file_archive_dir,
        str(event.get("archive_relpath") or ""),
        download_name=str(event.get("output_name") or "结果文件"),
    )
    if response is None:
        return redirect(url_for("admin_uploads"))
    return response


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


def _admin_ai_event_view(event: dict[str, object], deps: AdminObservationRouteDeps) -> dict[str, object]:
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


def admin_ai_logs(deps: AdminObservationRouteDeps):
    analytics_db = deps.ensure_analytics_db()
    page_size = 10
    conversation_channels = ("", "assistant")
    conversation_total = deps.count_ai_events(analytics_db, channels=conversation_channels)
    workflow_total = deps.count_ai_events(analytics_db, exclude_channels=conversation_channels)
    packaging_review_count = deps.count_ai_events(analytics_db, channels=("packaging_ai_review",))
    ai_pagination = _pagination_context_with_urls(
        conversation_total,
        _positive_query_int("ai_page", 1),
        page_size,
        page_param="ai_page",
        endpoint="admin_ai_logs",
        anchor="ai-conversations",
    )
    workflow_ai_pagination = _pagination_context_with_urls(
        workflow_total,
        _positive_query_int("workflow_ai_page", 1),
        page_size,
        page_param="workflow_ai_page",
        endpoint="admin_ai_logs",
        anchor="workflow-ai",
    )
    conversation_events = [
        _admin_ai_event_view(event, deps)
        for event in deps.list_ai_events(
            analytics_db,
            channels=conversation_channels,
            limit=page_size,
            offset=int(ai_pagination["offset"]),
        )
    ]
    workflow_events = [
        _admin_ai_event_view(event, deps)
        for event in deps.list_ai_events(
            analytics_db,
            exclude_channels=conversation_channels,
            limit=page_size,
            offset=int(workflow_ai_pagination["offset"]),
        )
    ]
    return render_template(
        "admin_ai_logs.html",
        ai_events=conversation_events,
        workflow_ai_events=workflow_events,
        ai_pagination=ai_pagination,
        workflow_ai_pagination=workflow_ai_pagination,
        packaging_review_count=packaging_review_count,
    )


def _admin_usage_context(deps: AdminObservationRouteDeps) -> dict[str, object]:
    return {**_build_admin_usage_context(deps), "site_analytics": deps.site_analytics_summary()}


def admin_usage(deps: AdminObservationRouteDeps):
    return render_template("admin_usage.html", **_admin_usage_context(deps))


def admin_dingtalk_usage_dashboard(deps: AdminObservationRouteDeps):
    snapshot = deps.usage_dashboard_snapshot()
    return render_template(
        "dingtalk_usage_dashboard.html",
        snapshot=snapshot,
        dashboard_url=deps.external_url_for("admin_dingtalk_usage_dashboard"),
        usage_page_route=url_for("admin_usage"),
    )


def admin_dingtalk_usage_dashboard_api(deps: AdminObservationRouteDeps):
    return jsonify(deps.usage_dashboard_snapshot())


def admin_send_dingtalk_usage_dashboard(deps: AdminObservationRouteDeps):
    config = deps.dingtalk_usage_bot_config()
    if not config.ready:
        flash("工具使用看板钉钉机器人未启用或未配置地址，暂时不能推送。")
        return redirect(url_for("admin_usage"))

    snapshot = deps.usage_dashboard_snapshot()
    dashboard_url = deps.external_url_for("admin_dingtalk_usage_dashboard")
    markdown = deps.build_dingtalk_usage_markdown(snapshot, dashboard_url=dashboard_url)
    result = deps.send_markdown_message(
        config,
        title="工具站使用看板",
        markdown=markdown,
    )
    metrics = snapshot.get("metrics") if isinstance(snapshot.get("metrics"), dict) else {}
    deps.dingtalk_usage_dashboard_log(
        {
            "created_at": time.time(),
            "status": result.status,
            "message": result.message,
            "errcode": result.errcode,
            "sent_by_user_id": deps.current_user_id(),
            "sent_by_name": deps.display_name(getattr(g, "auth_user", None)) or "管理员",
            "today_runs": metrics.get("today_runs"),
            "last_7d_runs": metrics.get("last_7d_runs"),
            "success_rate": metrics.get("last_7d_success_rate"),
            "dashboard_url": dashboard_url,
        }
    )
    if result.status == "sent":
        flash("工具使用看板已推送到钉钉。")
    else:
        flash(f"工具使用看板推送失败：{result.status} {result.message}")
    return redirect(url_for("admin_usage"))


def admin_storage(deps: AdminObservationRouteDeps):
    return render_template(
        "admin_storage.html",
        storage=deps.storage_status_context(),
    )


def admin_storage_status_api(deps: AdminObservationRouteDeps):
    if not deps.is_admin(getattr(g, "auth_user", None)):
        return jsonify({"ok": False, "error": "admin_required"}), 403
    force = str(request.args.get("refresh") or "").strip() == "1"
    snapshot = deps.storage_status_context(force=force)
    return jsonify({"ok": True, "storage": sanitize_storage_snapshot(snapshot)})
