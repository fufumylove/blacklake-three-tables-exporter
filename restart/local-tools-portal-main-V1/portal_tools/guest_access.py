"""Fail-closed access policy helpers for expiring guest accounts."""

from __future__ import annotations

from datetime import datetime
import math
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from auth_store import ACCOUNT_TYPE_GUEST, is_guest_account


GUEST_PORTAL_ENDPOINTS = frozenset(
    {
        "index",
        "department_page",
        "logout",
    }
)

def allowed_catalog_keys(user: Mapping[str, object] | None) -> frozenset[str]:
    if not is_guest_account(dict(user) if user is not None else None):
        return frozenset()
    raw_values = user.get("allowed_tool_keys", ()) if user is not None else ()
    if isinstance(raw_values, str) or not isinstance(raw_values, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        str(value or "").strip()
        for value in raw_values
        if str(value or "").strip()
    )


def can_access_catalog_key(user: Mapping[str, object] | None, catalog_key: object) -> bool:
    if str(catalog_key or "").strip() == "official:shared_files":
        return bool(user and user.get("account_type") == "internal")
    if user is None:
        return True
    account_type = str((user or {}).get("account_type") or "").strip().lower()
    if account_type == "internal":
        return True
    if account_type != ACCOUNT_TYPE_GUEST:
        return False
    key = str(catalog_key or "").strip()
    return bool(key) and key in allowed_catalog_keys(user)


def filter_catalog_entries(
    entries: Iterable[dict[str, object]],
    user: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    entries = [item for item in entries if str(item.get("catalog_key") or "") != "official:shared_files"
               or bool(user and user.get("account_type") == "internal")]
    if user is None:
        return list(entries)
    account_type = str((user or {}).get("account_type") or "").strip().lower()
    if account_type == "internal":
        return list(entries)
    if account_type != ACCOUNT_TYPE_GUEST:
        return []
    allowed = allowed_catalog_keys(user)
    return [
        item
        for item in entries
        if str(item.get("catalog_key") or "").strip() in allowed
    ]


def parse_guest_expiration(
    value: object,
    *,
    timezone_name: str = "Asia/Shanghai",
    now: float | None = None,
) -> float:
    text = str(value or "").strip()
    if not text:
        raise ValueError("游客账号必须设置到期时间。")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("游客账号到期时间格式无效。") from exc
    timezone = ZoneInfo(timezone_name)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    else:
        parsed = parsed.astimezone(timezone)
    timestamp = parsed.timestamp()
    current = datetime.now(timezone).timestamp() if now is None else float(now)
    if not math.isfinite(timestamp) or not math.isfinite(current) or timestamp <= current:
        raise ValueError("游客账号到期时间必须晚于当前时间。")
    return timestamp


def format_guest_expiration(
    value: object,
    *,
    timezone_name: str = "Asia/Shanghai",
) -> str:
    try:
        timestamp = float(value or 0)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(timestamp) or timestamp <= 0:
        return ""
    return datetime.fromtimestamp(timestamp, tz=ZoneInfo(timezone_name)).strftime("%Y-%m-%dT%H:%M")


def request_catalog_key(
    *,
    endpoint: object,
    view_args: Mapping[str, object] | None,
    endpoint_catalog_keys: Mapping[str, str],
) -> str:
    endpoint_name = str(endpoint or "").strip()
    arguments = view_args or {}
    if endpoint_name == "tool_page":
        tool_id = str(arguments.get("tool_id") or "").strip()
        return f"official:{tool_id}" if tool_id else ""

    if endpoint_name in {
        "script_tool_page",
        "run_script_tool",
        "start_salary_reconcile_job",
        "apply_salary_reconcile_job",
        "download_salary_reconcile_cutting_detail",
        "download_salary_reconcile_job",
        "salary_reconcile_employee_editor",
        "save_salary_reconcile_employee_editor_draft",
        "save_salary_reconcile_employee_editor",
        "run_salary_reconcile_employee_salary",
        "download_salary_reconcile_employee_salary",
        "run_salary_reconcile_sheet_merge",
    }:
        script_id = str(arguments.get("script_id") or "").strip()
        return f"script:{script_id}" if script_id else ""

    direct = str(endpoint_catalog_keys.get(endpoint_name) or "").strip()
    if direct:
        return direct

    return ""


def account_type_label(user: Mapping[str, object] | None) -> str:
    account_type = str((user or {}).get("account_type") or "").strip().lower()
    if account_type == ACCOUNT_TYPE_GUEST:
        return "游客账号"
    if account_type == "internal":
        return "内部账号"
    return "无效账号"
