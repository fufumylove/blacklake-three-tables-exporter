"""DingTalk notification, todo, and reminder helpers for packaging approval."""
from __future__ import annotations

import ctypes
import fcntl
import json
import math
import os
import re
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from flask import g

from auth_store import get_user_by_id
from packaging_approval_store import (
    get_dingtalk_todo_task as get_packaging_approval_dingtalk_todo,
    get_project as get_packaging_approval_project,
    get_version as get_packaging_approval_version,
    list_dingtalk_todo_tasks as list_packaging_approval_dingtalk_todos,
    list_project_participants as list_packaging_approval_participants,
    list_projects as list_packaging_approval_projects,
    update_dingtalk_todo_task_result as update_packaging_approval_dingtalk_todo_result,
    upsert_dingtalk_todo_task as upsert_packaging_approval_dingtalk_todo,
)
from portal_tools.dingtalk.control import read_dingtalk_bot_runtime_state
from portal_tools.dingtalk.notifier import DingTalkBotConfig, send_markdown_message, send_text_message
from portal_tools.dingtalk.todo import DingTalkTodoConfig, complete_todo_task, create_todo_task
from portal_settings import PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED
from portal_tools.packaging_approval.email_digests import (
    enqueue_packaging_email_digest_notification,
)

PACKAGING_APPROVAL_REMINDER_LOCK = threading.Lock()
PACKAGING_APPROVAL_REMINDER_STATE_MAX_BYTES = 8 * 1024 * 1024
_PACKAGING_APPROVAL_REMINDER_DIRECTORY_FENCE: ContextVar[dict[str, object] | None] = ContextVar(
    "packaging_approval_reminder_directory_fence",
    default=None,
)

PACKAGING_APPROVAL_EMAIL_DIGEST_EVENT_KEYS = frozenset(
    {
        "project_created",
        "version_uploaded",
        "decision_withdrawn",
        "comment_added",
        "completed",
        "archived",
        "deleted",
    }
)


class PackagingReminderStateError(RuntimeError):
    """Raised when reminder coordination state cannot be trusted or persisted."""


def configure_packaging_approval_notification_service(bindings: dict[str, object]) -> None:
    """Bind app-level paths and helper functions used by the legacy notification code."""
    globals().update(bindings)


# 钉钉通知：处理相关业务逻辑，对应 dingtalk_bot_state_path。
def _dingtalk_bot_state_path(channel: str) -> Path:
    return PACKAGING_APPROVAL_DINGTALK_TEST_STATE_PATH if channel == "test" else PACKAGING_APPROVAL_DINGTALK_STATE_PATH


# 钉钉通知：处理相关业务逻辑，对应 dingtalk_bot_log_path。
def _dingtalk_bot_log_path(channel: str) -> Path:
    return PACKAGING_APPROVAL_DINGTALK_TEST_LOG_PATH if channel == "test" else PACKAGING_APPROVAL_DINGTALK_LOG_PATH


# 钉钉通知：处理相关业务逻辑，对应 dingtalk_bot_env_config。
def _dingtalk_bot_env_config(channel: str) -> dict[str, object]:
    if channel == "test":
        return {
            "webhook": DINGTALK_TEST_BOT_WEBHOOK,
            "secret": DINGTALK_TEST_BOT_SECRET,
            "enabled": DINGTALK_TEST_BOT_ENABLED,
            "timeout_seconds": DINGTALK_TEST_BOT_TIMEOUT_SECONDS,
            "at_all": DINGTALK_TEST_BOT_AT_ALL,
        }
    return {
        "webhook": DINGTALK_BOT_WEBHOOK,
        "secret": DINGTALK_BOT_SECRET,
        "enabled": DINGTALK_BOT_ENABLED,
        "timeout_seconds": DINGTALK_BOT_TIMEOUT_SECONDS,
        "at_all": DINGTALK_BOT_AT_ALL,
    }


# 钉钉通知：处理相关业务逻辑，对应 dingtalk_bot_runtime_state。
def _dingtalk_bot_runtime_state(channel: str) -> dict[str, object]:
    env_config = _dingtalk_bot_env_config(channel)
    return read_dingtalk_bot_runtime_state(
        _dingtalk_bot_state_path(channel),
        default_enabled=bool(env_config["enabled"]),
    )


# 钉钉通知：处理相关业务逻辑，对应 dingtalk_bot_config。
def _dingtalk_bot_config(channel: str = "primary") -> DingTalkBotConfig:
    env_config = _dingtalk_bot_env_config(channel)
    runtime_state = _dingtalk_bot_runtime_state(channel)
    return DingTalkBotConfig(
        webhook=str(env_config["webhook"] or ""),
        secret=str(env_config["secret"] or ""),
        enabled=bool(runtime_state.get("enabled")),
        timeout_seconds=int(env_config["timeout_seconds"] or 5),
        at_all=bool(env_config["at_all"]),
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_log。
def _packaging_approval_dingtalk_log(payload: dict[str, object], *, channel: str = "primary") -> None:
    log_path = _dingtalk_bot_log_path(channel)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({**payload, "channel": channel}, ensure_ascii=False, default=str) + "\n")
    except Exception:
        return


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_mobile。
def _packaging_approval_dingtalk_mobile(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    cleaned = re.sub(r"[\s-]+", "", text)
    if cleaned.startswith("+86") and len(cleaned) == 14:
        return cleaned[3:]
    if cleaned.startswith("86") and len(cleaned) == 13:
        return cleaned[2:]
    return cleaned


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_display_name。
def _packaging_approval_dingtalk_display_name(contact: dict[str, object]) -> str:
    name = str(
        contact.get("dingtalk_mention_name")
        or contact.get("display_name")
        or contact.get("role_label")
        or ""
    ).strip()
    return re.sub(r"\s+", "", name).lstrip("@")


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_has_mention_override。
def _packaging_approval_dingtalk_has_mention_override(contact: dict[str, object]) -> bool:
    return bool(str(contact.get("dingtalk_mention_name") or "").strip().lstrip("@"))


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_mention_token。
def _packaging_approval_dingtalk_mention_token(
    contact: dict[str, object],
    *,
    mobile: str,
    user_id: str,
    name: str,
) -> str:
    # Custom DingTalk robots resolve blue @ reliably in text messages when the
    # visible token is the same phone/userId carried by atMobiles/atUserIds.
    if mobile:
        return mobile
    if user_id:
        return user_id
    return mobile or user_id or name


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_prompt。
def _packaging_approval_dingtalk_prompt(event_key: str) -> str:
    prompts = {
        "project_created": "请查看新设计稿",
        "version_uploaded": "请查看新设计稿",
        "participants_updated": "请查看接收人安排",
        "reviewer_daily_reminder": "请处理待审核稿件",
        "decision_updated": "请查看确认状态",
        "decision_withdrawn": "请查看撤回状态",
        "comment_added": "请查看新留言",
        "completed": "请查看内部完成状态",
        "archived": "请查看存档状态",
        "deleted": "请查看删除状态",
        "restored": "请查看恢复状态",
    }
    return prompts.get(event_key, "请查看流程更新")


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_targets。
def _packaging_approval_dingtalk_targets(
    contacts: list[dict[str, object]],
) -> tuple[list[str], list[str], list[str], list[str]]:
    at_mobiles: list[str] = []
    at_user_ids: list[str] = []
    recipient_names: list[str] = []
    mention_tokens: list[str] = []
    seen_mobiles: set[str] = set()
    seen_user_ids: set[str] = set()
    seen_recipient_names: set[str] = set()
    seen_mention_tokens: set[str] = set()

    for contact in contacts:
        mobile = _packaging_approval_dingtalk_mobile(contact.get("dingtalk_mobile"))
        user_id = str(contact.get("dingtalk_userid") or "").strip()
        name = _packaging_approval_dingtalk_display_name(contact)

        if mobile and mobile not in seen_mobiles:
            at_mobiles.append(mobile)
            seen_mobiles.add(mobile)
        if user_id and user_id not in seen_user_ids:
            at_user_ids.append(user_id)
            seen_user_ids.add(user_id)
        if name and name not in seen_recipient_names:
            recipient_names.append(name)
            seen_recipient_names.add(name)
        mention_token = _packaging_approval_dingtalk_mention_token(
            contact,
            mobile=mobile,
            user_id=user_id,
            name=name,
        )
        if mention_token and mention_token not in seen_mention_tokens:
            mention_tokens.append(mention_token)
            seen_mention_tokens.add(mention_token)

    return at_mobiles, at_user_ids, recipient_names, mention_tokens


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_fallback_mention_names。
def _packaging_approval_dingtalk_fallback_mention_names(contacts: list[dict[str, object]]) -> list[str]:
    fallback_names: list[str] = []
    seen_names: set[str] = set()
    for contact in contacts:
        mobile = _packaging_approval_dingtalk_mobile(contact.get("dingtalk_mobile"))
        user_id = str(contact.get("dingtalk_userid") or "").strip()
        if mobile or user_id:
            continue
        name = _packaging_approval_dingtalk_display_name(contact)
        if not name:
            continue
        if name in seen_names:
            continue
        fallback_names.append(name)
        seen_names.add(name)
    return fallback_names


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_mention_line。
def _packaging_approval_dingtalk_mention_line(event_key: str, mention_tokens: list[str]) -> str:
    if not mention_tokens:
        return ""
    mentions = " ".join(f"@{token}" for token in mention_tokens)
    return f"{mentions} {_packaging_approval_dingtalk_prompt(event_key)}"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_plain_rows。
def _packaging_approval_dingtalk_plain_rows(event_key: str, rows: list[tuple[str, object]]) -> list[str]:
    return [
        f"{_packaging_approval_dingtalk_row_label(str(label), value)}：{_packaging_approval_dingtalk_row_value(event_key, str(label), value, rows)}"
        for label, value in rows
    ]


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_event_emoji。
def _packaging_approval_dingtalk_event_emoji(event_key: str, rows: list[tuple[str, object]]) -> str:
    values_by_label = {str(label): str(value or "") for label, value in rows}
    if event_key == "decision_updated":
        result_text = values_by_label.get("确认结果", "")
        status_text = values_by_label.get("审核状态", "")
        if "全部" in status_text and "通过" in status_text:
            return "🎉"
        if "需修改" in result_text:
            return "🔧"
        return "✅"
    return {
        "project_created": "🆕",
        "version_uploaded": "📤",
        "participants_updated": "👥",
        "decision_withdrawn": "↩️",
        "comment_added": "💬",
        "completed": "🎉",
        "archived": "🗂️",
        "deleted": "🗑️",
        "restored": "♻️",
        "reviewer_daily_reminder": "⏰",
    }.get(event_key, "🔔")


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_event_display_label。
def _packaging_approval_dingtalk_event_display_label(
    event_key: str,
    fallback_label: str,
    rows: list[tuple[str, object]],
) -> str:
    if event_key != "decision_updated":
        return fallback_label
    values_by_label = {str(label): str(value or "") for label, value in rows}
    result_text = values_by_label.get("确认结果", "")
    status_text = values_by_label.get("审核状态", "")
    if "全部" in status_text and "通过" in status_text:
        return "全部通过"
    if "需修改" in result_text:
        return "需修改"
    if "通过" in result_text or "确认" in result_text:
        return "审核通过"
    return fallback_label


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_row_label。
def _packaging_approval_dingtalk_row_label(label: str, value: object) -> str:
    return str(label or "").strip()


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_value_emoji。
def _packaging_approval_dingtalk_value_emoji(
    event_key: str,
    label: str,
    value: object,
    rows: list[tuple[str, object]],
) -> str:
    text = str(value or "")
    if label == "确认结果":
        if "需修改" in text:
            return "🔧"
        if "通过" in text or "确认" in text:
            return "✅"
    if label == "审核状态" and "全部" in text and "通过" in text:
        return "🎉"
    if label == "AI预审":
        return "🤖"
    if label == "动作":
        return _packaging_approval_dingtalk_event_emoji(event_key, rows)
    return ""


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_row_value。
def _packaging_approval_dingtalk_row_value(
    event_key: str,
    label: str,
    value: object,
    rows: list[tuple[str, object]],
) -> str:
    text = str(value or "")
    emoji = _packaging_approval_dingtalk_value_emoji(event_key, label, value, rows)
    if not emoji or emoji in text:
        return text
    return f"{text} {emoji}"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_contacts。
def _packaging_approval_dingtalk_contacts(
    project: dict[str, object],
    *,
    role_keys: list[str] | None = None,
    include_participants: bool = True,
    include_creator: bool = False,
    include_user_ids: list[int] | None = None,
) -> list[dict[str, object]]:
    allowed_roles = {str(role_key or "").strip() for role_key in role_keys or []}
    contacts: list[dict[str, object]] = []
    seen: set[tuple[str, object]] = set()

    # 通用逻辑：处理相关业务逻辑，对应 add_contact。
    def add_contact(raw: dict[str, object], *, role_key: str = "") -> None:
        user_id = raw.get("user_id") if raw.get("user_id") not in {None, ""} else raw.get("id")
        key = ("id", int(user_id)) if user_id not in {None, ""} else (
            "name",
            str(raw.get("display_name") or raw.get("username") or "").strip().lower(),
        )
        if key in seen:
            return
        seen.add(key)
        display_name = str(raw.get("display_name") or raw.get("username") or "").strip()
        contacts.append(
            {
                "user_id": int(user_id) if user_id not in {None, ""} else None,
                "display_name": display_name,
                "role_key": role_key,
                "role_label": _packaging_approval_role_label(role_key) if role_key else "",
                "dingtalk_mobile": _packaging_approval_dingtalk_mobile(raw.get("dingtalk_mobile")),
                "dingtalk_userid": str(raw.get("dingtalk_userid") or "").strip(),
                "dingtalk_unionid": str(raw.get("dingtalk_unionid") or "").strip(),
                "dingtalk_mention_name": str(raw.get("dingtalk_mention_name") or "").strip().lstrip("@"),
            }
        )

    # 通用逻辑：处理相关业务逻辑，对应 add_user_by_id。
    def add_user_by_id(user_id: object, *, role_key: str = "") -> None:
        try:
            user = get_user_by_id(_ensure_auth_store(), int(user_id))
        except Exception:
            user = None
        if user is not None:
            add_contact(user, role_key=role_key)

    project_id = int(project.get("id") or 0)
    if include_participants:
        for participant in list_packaging_approval_participants(_ensure_packaging_approval_db(), project_id=project_id):
            role_key = str(participant.get("role_key") or "").strip()
            if allowed_roles and role_key not in allowed_roles:
                continue
            user = None
            try:
                if participant.get("user_id") not in {None, ""}:
                    user = get_user_by_id(_ensure_auth_store(), int(participant["user_id"]))
            except Exception:
                user = None
            add_contact({**participant, **(user or {})}, role_key=role_key)

    if include_creator and project.get("created_by_user_id") not in {None, ""}:
        add_user_by_id(project["created_by_user_id"], role_key="design")

    for user_id in include_user_ids or []:
        if user_id not in {None, ""}:
            add_user_by_id(user_id, role_key="design")

    return contacts


# 包装审批：处理相关业务逻辑，对应 packaging_approval_notify_dingtalk。
def _packaging_approval_delivery_result(result: object) -> tuple[str, bool]:
    """Return the public count bucket and whether delivery is uncertain.

    A DingTalk business error includes an ``errcode`` and is a known terminal
    rejection.  Transport failures and malformed/empty success responses do
    not prove that DingTalk did not accept the message, so they must retain a
    pre-send reminder claim instead of allowing an immediate retry.
    """

    status = str(getattr(result, "status", "") or "").strip().lower()
    errcode = getattr(result, "errcode", None)
    if status == "sent":
        if errcode in {0, "0"}:
            return "sent", False
        return "failed", True
    if status == "skipped":
        return "skipped", False
    if status == "failed":
        return "failed", errcode is None
    return "failed", True


def _packaging_approval_notification_channel(
    event_key: str,
    *,
    notification_variant: str = "",
    trigger_source: str = "",
) -> str:
    """Select the external channel without letting generic keys bypass policy."""

    if not PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED:
        return "dingtalk"
    key = str(event_key or "").strip()
    variant = str(notification_variant or "").strip()
    source = str(trigger_source or "").strip()
    if key == "reviewer_daily_reminder":
        return "dingtalk"
    if key == "participants_updated" and variant == "participants_changed":
        return "dingtalk"
    if key == "decision_updated" and variant == "all_approved":
        return "dingtalk"
    if source == "admin_manual":
        return "silent"
    if key == "decision_updated":
        return "email" if variant == "changes_requested" else "silent"
    if key in PACKAGING_APPROVAL_EMAIL_DIGEST_EVENT_KEYS:
        return "email"
    return "silent"


def _packaging_approval_email_current_state(project: dict[str, object]) -> str:
    if project.get("deleted_at"):
        return "已删除"
    if project.get("archived_at"):
        return "已存档"
    return {
        "reviewing": "内部审核中",
        "needs_revision": "需修改",
        "approved_internal": "内部已定稿",
        "sent_to_customer": "内部完成",
    }.get(str(project.get("status") or "").strip(), "")


def _packaging_approval_notify_dingtalk(
    event_key: str,
    *,
    project_id: int,
    version: dict[str, object] | None = None,
    note: str = "",
    role_keys: list[str] | None = None,
    include_participants: bool = True,
    include_creator: bool = False,
    include_version_uploader: bool = False,
    include_user_ids: list[int] | None = None,
    extra_fields: list[tuple[str, object]] | None = None,
    notification_variant: str = "",
    source_event_key: str = "",
    trigger_source: str = "",
    include_delivery_outcome: bool = False,
) -> dict[str, int]:
    counts = {"sent": 0, "skipped": 0, "failed": 0}
    primary_delivery_attempted = False
    primary_delivery_uncertain = False
    event_labels = {
        "project_created": "新建确认流程",
        "participants_updated": "调整接收人",
        "version_uploaded": "上传新版本",
        "reviewer_daily_reminder": "待办催办",
        "decision_updated": "确认状态更新",
        "decision_withdrawn": "撤回确认",
        "comment_added": "新增评论",
        "completed": "内部完成",
        "archived": "存档校样",
        "deleted": "删除校样",
        "restored": "恢复校样",
    }
    event_label = event_labels.get(event_key, "流程更新")
    try:
        project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
        if project is None:
            counts["skipped"] += 1
            return counts
        if version is None and project.get("current_version_id"):
            version = get_packaging_approval_version(_ensure_packaging_approval_db(), int(project["current_version_id"]))
        target_user_ids: list[int] = []
        for raw_user_id in include_user_ids or []:
            try:
                user_id = int(raw_user_id)
            except Exception:
                continue
            if user_id > 0 and user_id not in target_user_ids:
                target_user_ids.append(user_id)
        if include_version_uploader and version and version.get("uploaded_by_user_id") not in {None, ""}:
            uploader_user_id = int(version["uploaded_by_user_id"])
            if uploader_user_id not in target_user_ids:
                target_user_ids.append(uploader_user_id)
        contacts = _packaging_approval_dingtalk_contacts(
            project,
            role_keys=role_keys,
            include_participants=include_participants,
            include_creator=include_creator,
            include_user_ids=target_user_ids,
        )
        at_mobiles, at_user_ids, recipient_names, mention_tokens = _packaging_approval_dingtalk_targets(contacts)
        fallback_mention_names = _packaging_approval_dingtalk_fallback_mention_names(contacts)
        actor_name = _display_name(getattr(g, "auth_user", None)) or "系统"
        detail_url = _external_url_for("packaging_approval_project_detail", project_id=project_id)
        version_label = str((version or {}).get("version_label") or "").strip()
        rows: list[tuple[str, object]] = [
            ("项目", project.get("title") or f"包装设计稿 #{project_id}"),
            ("当前版本", version_label or "未标记"),
            ("动作", event_label),
            ("操作人", actor_name),
            ("接收人", "、".join(recipient_names) if recipient_names else "未指定"),
        ]
        rows.extend(extra_fields or [])
        if note:
            rows.append(("说明", note))
        delivery_channel = _packaging_approval_notification_channel(
            event_key,
            notification_variant=notification_variant,
            trigger_source=trigger_source,
        )
        if delivery_channel == "email":
            digest_fields = list(extra_fields or [])
            current_state = _packaging_approval_email_current_state(project)
            if current_state:
                digest_fields.append(("当前状态", current_state))
            digest_result = enqueue_packaging_email_digest_notification(
                event_key=event_key,
                project=project,
                version=version,
                actor=getattr(g, "auth_user", None) or "系统",
                detail_url=detail_url,
                note=note,
                extra_fields=digest_fields,
                contacts=contacts,
                notification_variant=notification_variant,
                source_event_key=source_event_key,
                occurred_at=time.time(),
            )
            queued = int(digest_result.queued_recipient_count)
            duplicates = int(digest_result.duplicate_recipient_count)
            failed = int(digest_result.failed_recipient_count)
            counts["queued"] = queued
            counts["duplicates"] = duplicates
            counts["skipped"] += int(digest_result.skipped_recipient_count)
            counts["failed"] += failed
            if digest_result.error_code and queued + duplicates + failed == 0:
                counts["failed"] += 1
            if include_delivery_outcome:
                counts["uncertain"] = 0
            return counts
        if delivery_channel != "dingtalk":
            counts["skipped"] += 1
            if include_delivery_outcome:
                counts["uncertain"] = 0
            return counts
        mention_line = _packaging_approval_dingtalk_mention_line(event_key, mention_tokens)
        event_display_label = _packaging_approval_dingtalk_event_display_label(event_key, event_label, rows)
        rows = [(label, event_display_label if str(label) == "动作" else value) for label, value in rows]
        event_emoji = _packaging_approval_dingtalk_event_emoji(event_key, rows)
        title_suffix = f" {event_emoji}" if event_emoji else ""
        markdown_lines = [f"### 包装设计稿提醒：{event_display_label}{title_suffix}", ""]
        markdown_lines.extend(
            f"- **{_packaging_approval_dingtalk_row_label(str(label), value)}**：{_packaging_approval_dingtalk_row_value(event_key, str(label), value, rows)}"
            for label, value in rows
        )
        markdown_lines.extend(["", f"[打开确认页面]({detail_url})"])
        if mention_line:
            markdown_lines.extend(["", mention_line])
        markdown = "\n".join(markdown_lines)
        text_lines = [f"包装设计稿提醒：{event_display_label}{title_suffix}", ""]
        text_lines.extend(_packaging_approval_dingtalk_plain_rows(event_key, rows))
        text_lines.extend(["", f"打开确认页面：{detail_url}"])
        if mention_line:
            text_lines.extend(["", mention_line])
        text_message = "\n".join(text_lines)
        notification_payload = {
            "created_at": time.time(),
            "event_key": event_key,
            "project_id": project_id,
            "version_id": (version or {}).get("id"),
            "recipient_count": len(contacts),
            "at_mobile_count": len(at_mobiles),
            "at_userid_count": len(at_user_ids),
            "mention_name_count": len(mention_tokens),
            "mention_token_count": len(mention_tokens),
            "fallback_mention_count": len(fallback_mention_names),
            "fallback_mention_names": fallback_mention_names[:20],
            "trigger_source": trigger_source,
        }
        for channel in ("test", "primary"):
            try:
                config = _dingtalk_bot_config(channel)
                channel_payload = {
                    **notification_payload,
                    "bot_enabled": config.enabled,
                    "webhook_configured": bool(config.webhook.strip()),
                }
                if channel == "test" and not (config.enabled or config.webhook.strip()):
                    _packaging_approval_dingtalk_log(
                        {
                            **channel_payload,
                            "status": "skipped",
                            "message": "test_bot_not_configured",
                            "errcode": None,
                        },
                        channel=channel,
                    )
                    if channel == "primary":
                        counts["skipped"] += 1
                    continue
                if mention_line:
                    if channel == "primary":
                        primary_delivery_attempted = True
                    result = send_text_message(
                        config,
                        content=text_message,
                        at_mobiles=at_mobiles,
                        at_user_ids=at_user_ids,
                    )
                    message_type = "text"
                else:
                    if channel == "primary":
                        primary_delivery_attempted = True
                    result = send_markdown_message(
                        config,
                        title=f"包装设计稿{event_label}",
                        markdown=markdown,
                    )
                    message_type = "markdown"
                _packaging_approval_dingtalk_log(
                    {
                        **channel_payload,
                        "status": result.status,
                        "message": result.message,
                        "errcode": result.errcode,
                        "message_type": message_type,
                    },
                    channel=channel,
                )
                if channel == "primary":
                    status_key, result_uncertain = _packaging_approval_delivery_result(result)
                    counts[status_key] += 1
                    primary_delivery_uncertain = primary_delivery_uncertain or result_uncertain
            except Exception as channel_exc:
                _packaging_approval_dingtalk_log(
                    {
                        **notification_payload,
                        "status": "failed",
                        "message": str(channel_exc)[:300],
                    },
                    channel=channel,
                )
                if channel == "primary":
                    counts["failed"] += 1
                    if primary_delivery_attempted:
                        primary_delivery_uncertain = True
    except Exception as exc:
        _packaging_approval_dingtalk_log(
            {
                "created_at": time.time(),
                "event_key": event_key,
                "project_id": project_id,
                "status": "failed",
                "message": str(exc)[:300],
            }
        )
        counts["failed"] += 1
        if primary_delivery_attempted:
            primary_delivery_uncertain = True
    if include_delivery_outcome:
        counts["uncertain"] = int(primary_delivery_uncertain)
    return counts


# 钉钉待办：处理相关业务逻辑，对应 dingtalk_todo_config。
def _dingtalk_todo_config() -> DingTalkTodoConfig:
    return DingTalkTodoConfig(
        app_key=DINGTALK_TODO_APP_KEY,
        app_secret=DINGTALK_TODO_APP_SECRET,
        creator_union_id=DINGTALK_TODO_CREATOR_UNION_ID,
        enabled=DINGTALK_TODO_ENABLED,
        timeout_seconds=DINGTALK_TODO_TIMEOUT_SECONDS,
        base_url=DINGTALK_TODO_BASE_URL,
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_todo_log。
def _packaging_approval_dingtalk_todo_log(payload: dict[str, object]) -> None:
    try:
        PACKAGING_APPROVAL_DINGTALK_TODO_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with PACKAGING_APPROVAL_DINGTALK_TODO_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    except Exception:
        return


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_todo_union_id。
def _packaging_approval_dingtalk_todo_union_id(contact: dict[str, object] | None) -> str:
    return str((contact or {}).get("dingtalk_unionid") or "").strip()


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_todo_source_id。
def _packaging_approval_dingtalk_todo_source_id(
    *,
    project_id: int,
    version_id: int | None,
    task_type: str,
    role_key: str,
    user_id: int | None,
) -> str:
    role_marker = re.sub(r"[^0-9A-Za-z_-]+", "", str(role_key or "")) or "general"
    type_marker = re.sub(r"[^0-9A-Za-z_-]+", "", str(task_type or "")) or "task"
    return f"pkg:{int(project_id)}:{int(version_id or 0)}:{type_marker}:{role_marker}:{int(user_id or 0)}"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dingtalk_todo_due_ms。
def _packaging_approval_dingtalk_todo_due_ms(value: object) -> int | None:
    timestamp = _packaging_approval_timestamp(value)
    if timestamp <= 0:
        return None
    return int(timestamp * 1000)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_design_todo_contacts。
def _packaging_approval_design_todo_contacts(
    project: dict[str, object],
    version: dict[str, object] | None,
) -> list[dict[str, object]]:
    contacts: list[dict[str, object]] = []
    seen: set[int] = set()

    # 通用逻辑：处理相关业务逻辑，对应 add_user。
    def add_user(raw_user_id: object) -> None:
        try:
            user_id = int(raw_user_id or 0)
        except Exception:
            user_id = 0
        if user_id <= 0 or user_id in seen:
            return
        contact = _packaging_approval_user_contact(user_id, "design")
        if contact:
            contacts.append(contact)
            seen.add(user_id)

    add_user(project.get("created_by_user_id"))
    add_user((version or {}).get("uploaded_by_user_id"))
    return contacts


# 包装审批：处理相关业务逻辑，对应 packaging_approval_supervisor_contact。
def _packaging_approval_supervisor_contact() -> dict[str, object] | None:
    target_mobile = _packaging_approval_dingtalk_mobile(PACKAGING_APPROVAL_SUPERVISOR_MOBILE)
    if not target_mobile:
        return None
    for user in _packaging_approval_active_users():
        if _packaging_approval_dingtalk_mobile(user.get("dingtalk_mobile")) == target_mobile:
            return {
                "user_id": int(user.get("id") or 0),
                "display_name": str(user.get("display_name") or user.get("username") or "系统管理员"),
                "role_key": "admin",
                "role_label": "系统管理员",
                "dingtalk_mobile": target_mobile,
                "dingtalk_userid": str(user.get("dingtalk_userid") or ""),
                "dingtalk_unionid": str(user.get("dingtalk_unionid") or ""),
                "dingtalk_mention_name": str(user.get("dingtalk_mention_name") or ""),
            }
    return None


# 包装审批：处理相关业务逻辑，对应 packaging_approval_add_supervisor_todo。
def _packaging_approval_add_supervisor_todo(
    desired: list[dict[str, object]],
    *,
    project_id: int,
    version_id: int,
    title: str,
    version_label: str,
    status: str,
    detail_url: str,
    due_time_ms: int | None,
) -> None:
    contact = _packaging_approval_supervisor_contact()
    if not contact:
        return
    user_id = int(contact.get("user_id") or 0)
    if user_id <= 0:
        return
    source_id = _packaging_approval_dingtalk_todo_source_id(
        project_id=project_id,
        version_id=version_id,
        task_type="admin_copy",
        role_key="admin",
        user_id=user_id,
    )
    action = "跟进修改进度" if status == "needs_revision" else "监督审核进度"
    desired.append(
        {
            "source_id": source_id,
            "project_id": project_id,
            "version_id": version_id,
            "task_type": "admin_copy",
            "role_key": "admin",
            "role_label": "系统管理员",
            "user_id": user_id,
            "recipient_name": _packaging_approval_dingtalk_display_name(contact),
            "dingtalk_unionid": _packaging_approval_dingtalk_todo_union_id(contact),
            "subject": f"{action}：{title}"[:200],
            "description": f"{title} {version_label} 仍在包装设计稿确认流程中，请监督各角色处理进度。",
            "detail_url": detail_url,
            "due_time_ms": due_time_ms,
        }
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_desired_dingtalk_todos。
def _packaging_approval_desired_dingtalk_todos(project_id: int) -> list[dict[str, object]]:
    project = get_packaging_approval_project(_ensure_packaging_approval_db(), project_id)
    if project is None:
        return []
    if project.get("deleted_at") or project.get("archived_at"):
        return []

    view = _packaging_approval_project_view(project)
    status = str(view.get("effective_status") or view.get("status") or "")
    if status in {"deleted", "archived", "sent_to_customer", "approved_internal"}:
        return []

    current_version = view.get("current_version") or {}
    try:
        version_id = int(current_version.get("id") or view.get("current_version_id") or 0)
    except Exception:
        version_id = 0
    if version_id <= 0:
        return []

    title = str(view.get("title") or f"包装设计稿 #{project_id}").strip()
    detail_url = _external_url_for("packaging_approval_project_detail", project_id=project_id)
    version_label = str(current_version.get("version_label") or "当前版本").strip()
    deadline = view.get("deadline") or {}
    due_ms = _packaging_approval_dingtalk_todo_due_ms(deadline.get("due_at"))
    desired: list[dict[str, object]] = []

    if status == "needs_revision":
        for contact in _packaging_approval_design_todo_contacts(view, current_version):
            user_id = int(contact.get("user_id") or 0)
            if user_id <= 0:
                continue
            source_id = _packaging_approval_dingtalk_todo_source_id(
                project_id=project_id,
                version_id=version_id,
                task_type="revision",
                role_key="design",
                user_id=user_id,
            )
            desired.append(
                {
                    "source_id": source_id,
                    "project_id": project_id,
                    "version_id": version_id,
                    "task_type": "revision",
                    "role_key": "design",
                    "role_label": "设计",
                    "user_id": user_id,
                    "recipient_name": _packaging_approval_dingtalk_display_name(contact),
                    "dingtalk_unionid": _packaging_approval_dingtalk_todo_union_id(contact),
                    "subject": f"上传包装设计稿新版：{title}"[:200],
                    "description": f"{title} {version_label} 已被要求修改，请上传新版后重新发起确认。",
                    "detail_url": detail_url,
                    "due_time_ms": None,
                }
            )
        _packaging_approval_add_supervisor_todo(
            desired,
            project_id=project_id,
            version_id=version_id,
            title=title,
            version_label=version_label,
            status=status,
            detail_url=detail_url,
            due_time_ms=None,
        )
        return desired

    if status != "reviewing":
        return []

    for person in list((view.get("summary") or {}).get("pending_reviewer_people") or []):
        try:
            user_id = int(person.get("user_id") or 0)
        except Exception:
            user_id = 0
        if user_id <= 0:
            continue
        role_key = str(person.get("role_key") or "").strip()
        contact = _packaging_approval_user_contact(user_id, role_key) or {}
        role_label = str(person.get("role_label") or _packaging_approval_role_label(role_key))
        source_id = _packaging_approval_dingtalk_todo_source_id(
            project_id=project_id,
            version_id=version_id,
            task_type="review",
            role_key=role_key,
            user_id=user_id,
        )
        desired.append(
            {
                "source_id": source_id,
                "project_id": project_id,
                "version_id": version_id,
                "task_type": "review",
                "role_key": role_key,
                "role_label": role_label,
                "user_id": user_id,
                "recipient_name": _packaging_approval_dingtalk_display_name(contact) or str(person.get("name") or ""),
                "dingtalk_unionid": _packaging_approval_dingtalk_todo_union_id(contact),
                "subject": f"{role_label}确认包装设计稿：{title}"[:200],
                "description": f"请确认 {title} {version_label}。打开工具站后可查看稿件、AI预审、留言和确认按钮。",
                "detail_url": detail_url,
                "due_time_ms": due_ms,
            }
        )
    _packaging_approval_add_supervisor_todo(
        desired,
        project_id=project_id,
        version_id=version_id,
        title=title,
        version_label=version_label,
        status=status,
        detail_url=detail_url,
        due_time_ms=due_ms,
    )
    return desired


# 包装审批：处理相关业务逻辑，对应 packaging_approval_close_dingtalk_todo。
def _packaging_approval_close_dingtalk_todo(
    config: DingTalkTodoConfig,
    task: dict[str, object],
    *,
    reason: str,
) -> None:
    source_id = str(task.get("source_id") or "").strip()
    if not source_id:
        return
    task_id = str(task.get("task_id") or "").strip()
    if task_id:
        result = complete_todo_task(config, task_id=task_id)
        status = "completed" if result.status == "completed" else "closed"
        message = result.message or reason
        response = result.response or {}
    else:
        result = None
        status = "closed"
        message = reason or "no_task_id"
        response = {}
    update_packaging_approval_dingtalk_todo_result(
        _ensure_packaging_approval_db(),
        source_id=source_id,
        status=status,
        last_error="" if status == "completed" else message,
        last_response=response,
        completed=True,
    )
    _packaging_approval_dingtalk_todo_log(
        {
            "created_at": time.time(),
            "action": "close",
            "reason": reason,
            "project_id": task.get("project_id"),
            "version_id": task.get("version_id"),
            "source_id": source_id,
            "task_id": task_id,
            "status": status,
            "remote_status": (result.status if result else "local_only"),
            "message": message,
        }
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_keep_extra_dingtalk_todo。
def _packaging_approval_keep_extra_dingtalk_todo(
    task: dict[str, object],
    desired: list[dict[str, object]],
) -> bool:
    task_type = str(task.get("task_type") or "").strip()
    if task_type != "admin_copy":
        return False
    if str(task.get("status") or "") != "sent" or not str(task.get("task_id") or "").strip():
        return False
    task_unionid = str(task.get("dingtalk_unionid") or "").strip()
    return bool(desired) and not any(
        str(item.get("task_type") or "") == "admin_copy"
        and str(item.get("dingtalk_unionid") or "").strip() == task_unionid
        for item in desired
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_sync_dingtalk_todos。
def _packaging_approval_sync_dingtalk_todos(project_id: int, *, reason: str) -> None:
    try:
        config = _dingtalk_todo_config()
        desired = _packaging_approval_desired_dingtalk_todos(project_id)
        desired_by_source = {str(item.get("source_id") or ""): item for item in desired if item.get("source_id")}
        active_statuses = {"pending", "sent", "failed", "skipped"}
        existing = list_packaging_approval_dingtalk_todos(
            _ensure_packaging_approval_db(),
            project_id=project_id,
            statuses=active_statuses,
        )
        for task in existing:
            source_id = str(task.get("source_id") or "")
            desired_task = desired_by_source.get(source_id)
            if not desired_task:
                if _packaging_approval_keep_extra_dingtalk_todo(task, desired):
                    continue
                _packaging_approval_close_dingtalk_todo(config, task, reason=reason)
                continue
            if (
                str(task.get("status") or "") == "sent"
                and str(task.get("task_id") or "").strip()
                and str(task.get("dingtalk_unionid") or "").strip() == str(desired_task.get("dingtalk_unionid") or "").strip()
            ):
                continue

        for spec in desired:
            source_id = str(spec.get("source_id") or "").strip()
            if not source_id:
                continue
            existing_task = get_packaging_approval_dingtalk_todo(
                _ensure_packaging_approval_db(),
                source_id=source_id,
            )
            if (
                existing_task
                and str(existing_task.get("status") or "") == "sent"
                and str(existing_task.get("task_id") or "").strip()
                and str(existing_task.get("dingtalk_unionid") or "").strip() == str(spec.get("dingtalk_unionid") or "").strip()
            ):
                continue

            if (
                existing_task
                and str(existing_task.get("status") or "") == "sent"
                and str(existing_task.get("task_id") or "").strip()
                and str(existing_task.get("dingtalk_unionid") or "").strip() != str(spec.get("dingtalk_unionid") or "").strip()
            ):
                _packaging_approval_close_dingtalk_todo(config, existing_task, reason="unionid_changed")

            upsert_packaging_approval_dingtalk_todo(
                _ensure_packaging_approval_db(),
                source_id=source_id,
                project_id=int(spec.get("project_id") or project_id),
                version_id=int(spec["version_id"]) if spec.get("version_id") else None,
                task_type=str(spec.get("task_type") or ""),
                role_key=str(spec.get("role_key") or ""),
                user_id=int(spec["user_id"]) if spec.get("user_id") else None,
                dingtalk_unionid=str(spec.get("dingtalk_unionid") or ""),
                subject=str(spec.get("subject") or ""),
                detail_url=str(spec.get("detail_url") or ""),
                status="pending",
            )
            if not str(spec.get("dingtalk_unionid") or "").strip():
                update_packaging_approval_dingtalk_todo_result(
                    _ensure_packaging_approval_db(),
                    source_id=source_id,
                    status="skipped",
                    last_error="dingtalk_unionid_missing",
                )
                _packaging_approval_dingtalk_todo_log(
                    {
                        "created_at": time.time(),
                        "action": "create",
                        "reason": reason,
                        "project_id": project_id,
                        "version_id": spec.get("version_id"),
                        "source_id": source_id,
                        "task_type": spec.get("task_type"),
                        "role_key": spec.get("role_key"),
                        "user_id": spec.get("user_id"),
                        "recipient_name": spec.get("recipient_name"),
                        "status": "skipped",
                        "message": "dingtalk_unionid_missing",
                    }
                )
                continue

            result = create_todo_task(
                config,
                source_id=source_id,
                subject=str(spec.get("subject") or ""),
                detail_url=str(spec.get("detail_url") or ""),
                executor_union_ids=[str(spec.get("dingtalk_unionid") or "")],
                description=str(spec.get("description") or ""),
                due_time_ms=int(spec["due_time_ms"]) if spec.get("due_time_ms") else None,
            )
            update_packaging_approval_dingtalk_todo_result(
                _ensure_packaging_approval_db(),
                source_id=source_id,
                status=result.status,
                task_id=result.task_id,
                last_error="" if result.status == "sent" else result.message,
                last_response=result.response or {},
            )
            _packaging_approval_dingtalk_todo_log(
                {
                    "created_at": time.time(),
                    "action": "create",
                    "reason": reason,
                    "project_id": project_id,
                    "version_id": spec.get("version_id"),
                    "source_id": source_id,
                    "task_type": spec.get("task_type"),
                    "role_key": spec.get("role_key"),
                    "user_id": spec.get("user_id"),
                    "recipient_name": spec.get("recipient_name"),
                    "unionid_configured": bool(str(spec.get("dingtalk_unionid") or "").strip()),
                    "todo_enabled": config.enabled,
                    "todo_configured": config.ready,
                    "status": result.status,
                    "task_id": result.task_id,
                    "message": result.message,
                    "errcode": result.errcode,
                }
            )
    except Exception as exc:
        _packaging_approval_dingtalk_todo_log(
            {
                "created_at": time.time(),
                "action": "sync",
                "reason": reason,
                "project_id": project_id,
                "status": "failed",
                "message": str(exc)[:300],
            }
        )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_read_reminder_state。
def _packaging_approval_reminder_state_names() -> tuple[str, str]:
    state_path = PACKAGING_APPROVAL_DINGTALK_REMINDER_STATE_PATH
    return state_path.name, state_path.with_suffix(".lock").name


def _packaging_approval_reminder_state_parent() -> Path:
    """Return an absolute state directory without traversing untrusted links.

    macOS exposes root-owned ``/var`` and ``/tmp`` compatibility links, so the
    first path component is resolved only when that link is owned by root.  All
    remaining components are opened one at a time with ``O_NOFOLLOW`` below.
    """

    parent = Path(os.path.abspath(os.fspath(PACKAGING_APPROVAL_DINGTALK_REMINDER_STATE_PATH.parent)))
    parts = parent.parts
    if len(parts) > 1:
        root_alias = Path(parent.anchor) / parts[1]
        try:
            alias_stat = os.lstat(root_alias)
        except OSError:
            alias_stat = None
        if alias_stat is not None and stat.S_ISLNK(alias_stat.st_mode):
            if alias_stat.st_uid != 0:
                raise PackagingReminderStateError("包装提醒状态目录位于不可信的根级链接下")
            parent = Path(os.path.realpath(root_alias)).joinpath(*parts[2:])
    return parent


def _packaging_approval_open_reminder_directory(path: Path, *, create: bool) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise PackagingReminderStateError("当前平台不支持安全的包装提醒状态目录")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | nofollow
    )
    try:
        current_fd = os.open(path.anchor or os.sep, flags)
    except OSError as exc:
        raise PackagingReminderStateError("包装提醒状态根目录不可安全打开") from exc

    try:
        for component in path.parts[1:]:
            try:
                next_fd = os.open(component, flags, dir_fd=current_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, 0o700, dir_fd=current_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(component, flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        directory_stat = os.fstat(current_fd)
        if not stat.S_ISDIR(directory_stat.st_mode):
            raise PackagingReminderStateError("包装提醒状态目录不是普通目录")
        return current_fd
    except PackagingReminderStateError:
        os.close(current_fd)
        raise
    except OSError as exc:
        os.close(current_fd)
        raise PackagingReminderStateError("包装提醒状态目录不可安全打开") from exc


def _packaging_approval_open_reminder_state_dir(*, create: bool) -> int:
    return _packaging_approval_open_reminder_directory(
        _packaging_approval_reminder_state_parent(),
        create=create,
    )


def _packaging_approval_open_reminder_guard_dir(*, create: bool) -> int:
    return _packaging_approval_open_reminder_directory(
        _packaging_approval_reminder_state_parent().parent,
        create=create,
    )


def _packaging_approval_validate_reminder_state_dir(directory_fd: int) -> None:
    try:
        current_fd = _packaging_approval_open_reminder_state_dir(create=False)
    except PackagingReminderStateError:
        raise
    try:
        opened = os.fstat(directory_fd)
        current = os.fstat(current_fd)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(current.st_mode)
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
        ):
            raise PackagingReminderStateError("包装提醒状态目录在使用期间被替换")
    finally:
        os.close(current_fd)


def _packaging_approval_reminder_directory_signature(directory_fd: int) -> tuple[int, ...]:
    directory_stat = os.fstat(directory_fd)
    if not stat.S_ISDIR(directory_stat.st_mode):
        raise PackagingReminderStateError("包装提醒状态目录不是普通目录")
    return (
        directory_stat.st_dev,
        directory_stat.st_ino,
        directory_stat.st_nlink,
        directory_stat.st_size,
        directory_stat.st_mtime_ns,
        directory_stat.st_ctime_ns,
    )


def _packaging_approval_open_linux_reminder_fence(directory_fd: int, lock_fd: int) -> int | None:
    """Watch the exact locked inodes for ABA moves on Linux.

    Linux does not guarantee that a rename-away/rename-back cycle changes the
    file or directory timestamps exposed by ``fstat``.  inotify's self-move
    events are attached to the already-open inodes, so the cycle remains
    observable even after the original pathname has been restored.
    """

    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        inotify_init1 = libc.inotify_init1
        inotify_add_watch = libc.inotify_add_watch
        inotify_init1.argtypes = [ctypes.c_int]
        inotify_init1.restype = ctypes.c_int
        inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        inotify_add_watch.restype = ctypes.c_int
    except (AttributeError, OSError) as exc:
        raise PackagingReminderStateError("当前 Linux 平台缺少包装提醒目录代际保护") from exc

    watch_fd = inotify_init1(os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    if watch_fd < 0:
        error_number = ctypes.get_errno()
        raise PackagingReminderStateError("无法建立包装提醒目录代际保护") from OSError(
            error_number,
            os.strerror(error_number),
        )

    # inotify masks from linux/inotify.h.  Child-file changes are deliberately
    # excluded from the directory watch because durable state writes replace a
    # sibling JSON file.  The lock inode has no legitimate writes or moves.
    directory_mask = 0x00000400 | 0x00000800 | 0x00002000  # DELETE_SELF | MOVE_SELF | UNMOUNT
    lock_mask = (
        0x00000002  # MODIFY
        | 0x00000004  # ATTRIB
        | 0x00000008  # CLOSE_WRITE
        | directory_mask
    )
    try:
        for watched_fd, mask in ((directory_fd, directory_mask), (lock_fd, lock_mask)):
            watch_path = os.fsencode(f"/proc/self/fd/{watched_fd}")
            if inotify_add_watch(watch_fd, watch_path, mask) < 0:
                error_number = ctypes.get_errno()
                raise OSError(error_number, os.strerror(error_number))
        return watch_fd
    except OSError as exc:
        os.close(watch_fd)
        raise PackagingReminderStateError("无法监控包装提醒锁或状态目录代际") from exc


def _packaging_approval_validate_linux_reminder_fence(watch_fd: int | None) -> None:
    if watch_fd is None:
        return
    try:
        event_data = os.read(watch_fd, 64 * 1024)
    except BlockingIOError:
        return
    except OSError as exc:
        raise PackagingReminderStateError("包装提醒目录代际保护无法验证") from exc
    if event_data:
        raise PackagingReminderStateError("包装提醒锁或状态目录在临界区内被替换或改写")


def _packaging_approval_refresh_reminder_directory_fence(directory_fd: int) -> None:
    fence = _PACKAGING_APPROVAL_REMINDER_DIRECTORY_FENCE.get()
    if fence is None or fence.get("directory_fd") != directory_fd:
        return
    fence["signature"] = _packaging_approval_reminder_directory_signature(directory_fd)


def _packaging_approval_validate_reminder_directory_fence(directory_fd: int) -> None:
    fence = _PACKAGING_APPROVAL_REMINDER_DIRECTORY_FENCE.get()
    if fence is None or fence.get("directory_fd") != directory_fd:
        raise PackagingReminderStateError("包装提醒状态目录缺少临界区代际保护")
    _packaging_approval_validate_linux_reminder_fence(fence.get("linux_watch_fd"))
    if fence.get("signature") != _packaging_approval_reminder_directory_signature(directory_fd):
        raise PackagingReminderStateError("包装提醒锁或状态目录在临界区内被替换或改写")


@contextmanager
def _packaging_approval_reminder_state_dir(
    *,
    create: bool,
    directory_fd: int | None = None,
):
    owns_fd = directory_fd is None
    if directory_fd is None:
        directory_fd = _packaging_approval_open_reminder_state_dir(create=create)
    try:
        _packaging_approval_validate_reminder_state_dir(directory_fd)
        yield directory_fd
        _packaging_approval_validate_reminder_state_dir(directory_fd)
    finally:
        if owns_fd:
            os.close(directory_fd)


def _packaging_approval_open_regular_at(
    directory_fd: int,
    name: str,
    flags: int,
    *,
    mode: int = 0o600,
) -> int:
    safe_flags = (
        flags
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        file_fd = os.open(name, safe_flags, mode, dir_fd=directory_fd)
    except OSError as exc:
        raise PackagingReminderStateError(f"包装提醒协调文件不可安全打开：{name}") from exc
    try:
        file_stat = os.fstat(file_fd)
        entry_stat = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
            raise PackagingReminderStateError(f"包装提醒协调文件不是单链接普通文件：{name}")
        if (file_stat.st_dev, file_stat.st_ino) != (entry_stat.st_dev, entry_stat.st_ino):
            raise PackagingReminderStateError(f"包装提醒协调文件在打开期间被替换：{name}")
        return file_fd
    except Exception:
        os.close(file_fd)
        raise


def _packaging_approval_validate_reminder_state(data: object) -> dict[str, object]:
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        raise PackagingReminderStateError("包装提醒状态文件结构无效")
    for key, record in data["items"].items():
        if not isinstance(key, str) or not key or not isinstance(record, dict):
            raise PackagingReminderStateError("包装提醒状态记录结构无效")
        explicit_slot = record.get("last_slot_index", record.get("reminder_slot_index"))
        if explicit_slot is not None:
            if isinstance(explicit_slot, bool) or not isinstance(explicit_slot, int) or explicit_slot <= 0:
                raise PackagingReminderStateError("包装提醒状态记录的周期编号无效")
        else:
            legacy_timestamp = record.get("last_attempted_at", record.get("last_reminded_at"))
            if (
                isinstance(legacy_timestamp, bool)
                or not isinstance(legacy_timestamp, (int, float))
                or not math.isfinite(float(legacy_timestamp))
                or float(legacy_timestamp) <= 0
            ):
                raise PackagingReminderStateError("包装提醒状态记录缺少可信周期")
        for timestamp_key in ("last_attempted_at", "last_reminded_at"):
            value = record.get(timestamp_key)
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise PackagingReminderStateError("包装提醒状态记录的时间无效")
    return data


def _packaging_approval_read_reminder_state(
    *,
    directory_fd: int | None = None,
) -> dict[str, object]:
    state_name, _ = _packaging_approval_reminder_state_names()
    try:
        with _packaging_approval_reminder_state_dir(
            create=False,
            directory_fd=directory_fd,
        ) as state_directory_fd:
            try:
                state_fd = _packaging_approval_open_regular_at(state_directory_fd, state_name, os.O_RDONLY)
            except PackagingReminderStateError as exc:
                if isinstance(exc.__cause__, FileNotFoundError):
                    return {"items": {}}
                raise
            with os.fdopen(state_fd, "rb", closefd=True) as handle:
                raw = handle.read(PACKAGING_APPROVAL_REMINDER_STATE_MAX_BYTES + 1)
    except PackagingReminderStateError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return {"items": {}}
        raise
    if len(raw) > PACKAGING_APPROVAL_REMINDER_STATE_MAX_BYTES:
        raise PackagingReminderStateError("包装提醒状态文件超过安全大小限制")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackagingReminderStateError("包装提醒状态文件格式无效") from exc
    return _packaging_approval_validate_reminder_state(data)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_write_reminder_state。
def _packaging_approval_write_reminder_state(
    state: dict[str, object],
    *,
    directory_fd: int | None = None,
) -> None:
    _packaging_approval_validate_reminder_state(state)
    try:
        payload = (
            json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PackagingReminderStateError("包装提醒状态无法序列化") from exc
    if len(payload) > PACKAGING_APPROVAL_REMINDER_STATE_MAX_BYTES:
        raise PackagingReminderStateError("包装提醒状态超过安全大小限制")

    state_name, _ = _packaging_approval_reminder_state_names()
    temp_name = f".{state_name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    with _packaging_approval_reminder_state_dir(
        create=True,
        directory_fd=directory_fd,
    ) as state_directory_fd:
        temp_fd = -1
        try:
            temp_fd = _packaging_approval_open_regular_at(
                state_directory_fd,
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            )
            with os.fdopen(temp_fd, "wb", closefd=True) as handle:
                temp_fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())

            try:
                target_stat = os.stat(state_name, dir_fd=state_directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                target_stat = None
            if target_stat is not None and (
                not stat.S_ISREG(target_stat.st_mode) or target_stat.st_nlink != 1
            ):
                raise PackagingReminderStateError("拒绝替换不安全的包装提醒状态文件")
            os.replace(
                temp_name,
                state_name,
                src_dir_fd=state_directory_fd,
                dst_dir_fd=state_directory_fd,
            )
            os.fsync(state_directory_fd)
        except PackagingReminderStateError:
            raise
        except OSError as exc:
            raise PackagingReminderStateError("包装提醒状态无法安全持久化") from exc
        finally:
            if temp_fd >= 0:
                os.close(temp_fd)
            try:
                os.unlink(temp_name, dir_fd=state_directory_fd)
            except FileNotFoundError:
                pass
        _packaging_approval_refresh_reminder_directory_fence(state_directory_fd)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_reminder_base_url。
def _packaging_approval_reminder_base_url() -> str:
    candidates = [_normalize_external_url(PUBLIC_BASE_URL)]
    candidates.extend(_normalize_external_url(url) for url in PUBLIC_ACCESS_URLS)
    for candidate in candidates:
        if candidate:
            return candidate
    return f"http://127.0.0.1:{PORT}"


# 包装审批：处理相关业务逻辑，对应 packaging_approval_markdown_inline。
def _packaging_approval_markdown_inline(value: object) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "").strip())


# 包装审批：处理相关业务逻辑，对应 packaging_approval_user_contact。
def _packaging_approval_user_contact(user_id: int, role_key: str = "") -> dict[str, object] | None:
    try:
        user = get_user_by_id(_ensure_auth_store(), int(user_id))
    except Exception:
        user = None
    if not user:
        return None
    display_name = _display_name(user) or str(user.get("username") or "").strip()
    return {
        "user_id": int(user_id),
        "display_name": display_name,
        "role_key": role_key,
        "role_label": _packaging_approval_role_label(role_key) if role_key else "",
        "dingtalk_mobile": _packaging_approval_dingtalk_mobile(user.get("dingtalk_mobile")),
        "dingtalk_userid": str(user.get("dingtalk_userid") or "").strip(),
        "dingtalk_unionid": str(user.get("dingtalk_unionid") or "").strip(),
        "dingtalk_mention_name": str(user.get("dingtalk_mention_name") or "").strip().lstrip("@"),
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_pending_reviewer_reminder_items。
def _packaging_approval_pending_reviewer_reminder_items(
    now: float | None = None,
    *,
    include_not_due: bool = False,
) -> list[dict[str, object]]:
    current_time = float(now or time.time())
    db_path = _ensure_packaging_approval_db()
    items: list[dict[str, object]] = []
    projects = _packaging_approval_dedupe_project_views(
        [
            _packaging_approval_project_view(project)
            for project in list_packaging_approval_projects(db_path, limit=1000)
        ]
    )
    for project in projects:
        if str(project.get("effective_status") or project.get("status") or "") not in {"reviewing", "needs_revision"}:
            continue
        current_version = project.get("current_version") or {}
        try:
            project_id = int(project.get("id") or 0)
            version_id = int((current_version or {}).get("id") or project.get("current_version_id") or 0)
        except Exception:
            continue
        if not project_id or not version_id:
            continue
        deadline = project.get("deadline") or {}
        started_at = _packaging_approval_timestamp(deadline.get("started_at"))
        if not started_at:
            started_at = _packaging_approval_timestamp((current_version or {}).get("created_at"))
        if not started_at:
            continue
        if (
            not include_not_due
            and _portal_work_seconds_between(started_at, current_time)
            < PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS
        ):
            continue
        for person in list((project.get("summary") or {}).get("pending_reviewer_people") or []):
            try:
                user_id = int(person.get("user_id") or 0)
            except Exception:
                user_id = 0
            if user_id <= 0:
                continue
            role_key = str(person.get("role_key") or "").strip()
            contact = _packaging_approval_user_contact(user_id, role_key)
            display_name = str(
                _packaging_approval_dingtalk_display_name(contact or {})
                or person.get("name")
                or (contact or {}).get("display_name")
                or ""
            ).strip()
            reminder_key = f"{project_id}:{version_id}:{user_id}"
            items.append(
                {
                    "key": reminder_key,
                    "project_id": project_id,
                    "version_id": version_id,
                    "user_id": user_id,
                    "user_name": display_name or f"用户{user_id}",
                    "role_key": role_key,
                    "role_label": str(person.get("role_label") or _packaging_approval_role_label(role_key)),
                    "project_title": str(project.get("title") or f"包装设计稿 #{project_id}"),
                    "version_label": str((current_version or {}).get("version_label") or "当前版本"),
                    "detail_url": _external_url_for("packaging_approval_project_detail", project_id=project_id),
                    "deadline": deadline,
                    "deadline_label": str(deadline.get("label") or "待处理"),
                    "due_label": str(deadline.get("due_label") or ""),
                    "started_at": started_at,
                    "contact": contact or {},
                }
            )
    return items


# 包装审批：处理相关业务逻辑，对应 packaging_approval_reminder_item_due。
def _packaging_approval_reminder_item_due(
    item: dict[str, object],
    state_items: dict[str, object],
    *,
    now: float,
    force: bool = False,
) -> bool:
    if force:
        return True
    current_slot_index = _packaging_approval_reminder_slot_index(item, now)
    if current_slot_index <= 0:
        return False
    key = str(item.get("key") or "")
    record = state_items.get(key)
    last_slot_index = _packaging_approval_reminder_record_slot_index(item, record)
    if current_slot_index <= last_slot_index:
        return False

    # Slot boundaries alone are not enough: a manual send just before a new
    # slot (or a delayed automatic send near the end of one) must not be
    # followed by another notification a few seconds later.  Keep at least one
    # work-day interval between attempts, including pre-send claims whose
    # network outcome may be unknown.
    if isinstance(record, dict):
        last_attempted_at = _packaging_approval_timestamp(
            record.get("last_attempted_at") or record.get("last_reminded_at")
        )
        if last_attempted_at:
            if last_attempted_at > now:
                return False
            if (
                _portal_work_seconds_between(last_attempted_at, now)
                < PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS
            ):
                return False
    return True


# 包装审批：处理相关业务逻辑，对应 packaging_approval_reminder_slot_index。
def _packaging_approval_reminder_slot_index(item: dict[str, object], now: float) -> int:
    started_at = _packaging_approval_timestamp(item.get("started_at"))
    if not started_at:
        return 0
    elapsed = _portal_work_seconds_between(started_at, now)
    if elapsed < PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS:
        return 0
    return int(elapsed // PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_reminder_record_slot_index。
def _packaging_approval_reminder_record_slot_index(
    item: dict[str, object],
    record: object,
) -> int:
    if not isinstance(record, dict):
        return 0
    try:
        explicit_slot = int(record.get("last_slot_index") or record.get("reminder_slot_index") or 0)
    except Exception:
        explicit_slot = 0
    if explicit_slot > 0:
        return explicit_slot

    # Legacy reminder records were timestamp-based. A weekend record should not consume
    # the next workday's whole-day countdown reminder.
    last_attempted_at = _packaging_approval_timestamp(
        record.get("last_attempted_at") or record.get("last_reminded_at")
    )
    if not last_attempted_at or _portal_is_weekend(_portal_datetime_from_timestamp(last_attempted_at)):
        return 0
    started_at = _packaging_approval_timestamp(item.get("started_at"))
    if not started_at or last_attempted_at < started_at:
        return 0
    elapsed = _portal_work_seconds_between(started_at, last_attempted_at)
    return int(elapsed // PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_reminder_process_lock。
@contextmanager
def _packaging_approval_reminder_process_lock(*, blocking: bool = False):
    _, lock_name = _packaging_approval_reminder_state_names()
    guard_fd = _packaging_approval_open_reminder_guard_dir(create=True)
    guard_locked = False
    operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    try:
        try:
            fcntl.flock(guard_fd, operation)
            guard_locked = True
        except BlockingIOError:
            yield False
            return
        with _packaging_approval_reminder_state_dir(create=True) as directory_fd:
            guard_generation = os.fstat(guard_fd)
            lock_fd = _packaging_approval_open_regular_at(
                directory_fd,
                lock_name,
                os.O_RDWR | os.O_CREAT,
            )
            lock_locked = False
            fence_token = None
            linux_watch_fd = None
            try:
                try:
                    fcntl.flock(lock_fd, operation)
                    lock_locked = True
                except BlockingIOError:
                    yield False
                    return
                lock_generation = os.fstat(lock_fd)
                entry_stat = os.stat(lock_name, dir_fd=directory_fd, follow_symlinks=False)
                if (lock_generation.st_dev, lock_generation.st_ino) != (
                    entry_stat.st_dev,
                    entry_stat.st_ino,
                ):
                    raise PackagingReminderStateError("包装提醒锁在获取期间被替换")
                linux_watch_fd = _packaging_approval_open_linux_reminder_fence(directory_fd, lock_fd)
                fence_token = _PACKAGING_APPROVAL_REMINDER_DIRECTORY_FENCE.set(
                    {
                        "directory_fd": directory_fd,
                        "signature": _packaging_approval_reminder_directory_signature(directory_fd),
                        "linux_watch_fd": linux_watch_fd,
                    }
                )
                _packaging_approval_validate_reminder_state_dir(directory_fd)
                yield directory_fd
                _packaging_approval_validate_reminder_state_dir(directory_fd)
                final_lock_stat = os.fstat(lock_fd)
                entry_stat = os.stat(lock_name, dir_fd=directory_fd, follow_symlinks=False)
                if (
                    (
                        final_lock_stat.st_dev,
                        final_lock_stat.st_ino,
                        final_lock_stat.st_size,
                        final_lock_stat.st_mtime_ns,
                        final_lock_stat.st_ctime_ns,
                    )
                    != (
                        lock_generation.st_dev,
                        lock_generation.st_ino,
                        lock_generation.st_size,
                        lock_generation.st_mtime_ns,
                        lock_generation.st_ctime_ns,
                    )
                    or (final_lock_stat.st_dev, final_lock_stat.st_ino)
                    != (entry_stat.st_dev, entry_stat.st_ino)
                ):
                    raise PackagingReminderStateError("包装提醒锁在临界区内被替换或改写")
                _packaging_approval_validate_reminder_directory_fence(directory_fd)
                current_guard_fd = _packaging_approval_open_reminder_guard_dir(create=False)
                try:
                    current_guard = os.fstat(current_guard_fd)
                    final_guard = os.fstat(guard_fd)
                    if (
                        final_guard.st_dev,
                        final_guard.st_ino,
                        final_guard.st_mtime_ns,
                        final_guard.st_ctime_ns,
                    ) != (
                        guard_generation.st_dev,
                        guard_generation.st_ino,
                        guard_generation.st_mtime_ns,
                        guard_generation.st_ctime_ns,
                    ) or (final_guard.st_dev, final_guard.st_ino) != (
                        current_guard.st_dev,
                        current_guard.st_ino,
                    ):
                        raise PackagingReminderStateError("包装提醒守护目录在临界区内被替换")
                finally:
                    os.close(current_guard_fd)
            finally:
                if fence_token is not None:
                    _PACKAGING_APPROVAL_REMINDER_DIRECTORY_FENCE.reset(fence_token)
                if linux_watch_fd is not None:
                    os.close(linux_watch_fd)
                if lock_locked:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
    finally:
        if guard_locked:
            fcntl.flock(guard_fd, fcntl.LOCK_UN)
        os.close(guard_fd)


# 包装审批：在自动提醒使用的同一进程锁内完成手动催办，避免并发重复发送。
def _packaging_approval_send_manual_reviewer_reminder(
    *,
    project_id: int,
    user_ids: list[int],
    message: str,
    send_callback: Callable[[list[int]], dict[str, int]],
) -> tuple[dict[str, int], int]:
    user_id_set: set[int] = set()
    for raw_user_id in user_ids:
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            continue
        if user_id > 0:
            user_id_set.add(user_id)

    with _packaging_approval_reminder_process_lock(blocking=True) as state_directory_fd:
        if state_directory_fd is False:
            raise PackagingReminderStateError("包装提醒协调锁不可用")

        # The timestamp must be sampled after acquiring the shared automatic /
        # manual lock.  Sampling it in the route before waiting on the lock can
        # claim the wrong reminder slot at a boundary.
        sent_at = time.time()

        state = _packaging_approval_read_reminder_state(directory_fd=state_directory_fd)
        state_items = state.setdefault("items", {})
        if not isinstance(state_items, dict):
            raise PackagingReminderStateError("包装提醒状态记录结构无效")

        claim_id = uuid.uuid4().hex
        claimed_records: list[tuple[str, dict[str, object], int, int]] = []
        missing_record = object()
        previous_records: dict[str, object] = {}
        if user_id_set:
            for item in _packaging_approval_pending_reviewer_reminder_items(
                sent_at,
                include_not_due=True,
            ):
                try:
                    item_project_id = int(item.get("project_id") or 0)
                    item_user_id = int(item.get("user_id") or 0)
                except (TypeError, ValueError):
                    continue
                if item_project_id != int(project_id) or item_user_id not in user_id_set:
                    continue
                slot_index = _packaging_approval_reminder_slot_index(item, sent_at)
                key = str(item.get("key") or "").strip()
                if not key:
                    continue

                existing_record = state_items.get(key, missing_record)
                if isinstance(existing_record, dict):
                    last_slot_index = _packaging_approval_reminder_record_slot_index(
                        item,
                        existing_record,
                    )
                    if slot_index > 0 and last_slot_index >= slot_index:
                        continue
                    last_attempted_at = _packaging_approval_timestamp(
                        existing_record.get("last_attempted_at")
                        or existing_record.get("last_reminded_at")
                    )
                    within_interval = bool(
                        last_attempted_at
                        and (
                            last_attempted_at > sent_at
                            or _portal_work_seconds_between(last_attempted_at, sent_at)
                            < PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS
                        )
                    )
                    if within_interval:
                        continue

                previous_records[key] = existing_record
                claimed_records.append((key, item, item_user_id, slot_index))
                claim_record: dict[str, object] = {
                    "claim_id": claim_id,
                    "last_attempted_at": sent_at,
                    "last_status": "claimed",
                    "last_message": "admin_manual_pre_send_claim",
                    "project_id": item.get("project_id"),
                    "version_id": item.get("version_id"),
                    "user_id": item_user_id,
                    "manual": True,
                }
                if slot_index > 0:
                    claim_record["last_slot_index"] = slot_index
                state_items[key] = claim_record
            if claimed_records:
                state["updated_at"] = sent_at
                _packaging_approval_write_reminder_state(
                    state,
                    directory_fd=state_directory_fd,
                )

        if not claimed_records:
            return {"sent": 0, "skipped": 1, "failed": 0}, 0

        eligible_user_ids = sorted({item_user_id for _, _, item_user_id, _ in claimed_records})
        counts = send_callback(eligible_user_ids)
        if not isinstance(counts, dict):
            raise PackagingReminderStateError("手动包装提醒发送结果结构无效")
        delivery_uncertain = bool(int(counts.get("uncertain") or 0))
        if int(counts.get("sent") or 0) > 0:
            status = "sent"
        elif int(counts.get("skipped") or 0) > 0:
            status = "skipped"
        else:
            status = "failed"

        # A normal return with no successful delivery is a known terminal
        # result: nothing was sent, so restore the state that existed before
        # the claim and let an administrator retry after fixing the cause.
        # Exceptions deliberately bypass this block and leave the claim in
        # place because the network outcome is unknown.
        if delivery_uncertain:
            return counts, 0

        if status != "sent":
            for key, _item, _item_user_id, _slot_index in claimed_records:
                previous_record = previous_records[key]
                if previous_record is missing_record:
                    state_items.pop(key, None)
                else:
                    state_items[key] = previous_record
            state["updated_at"] = sent_at
            _packaging_approval_write_reminder_state(
                state,
                directory_fd=state_directory_fd,
            )
            return counts, 0

        if claimed_records:
            for key, item, item_user_id, slot_index in claimed_records:
                record = {
                    "claim_id": claim_id,
                    "last_attempted_at": sent_at,
                    "last_status": status,
                    "last_message": message or "admin_manual",
                    "project_id": item.get("project_id"),
                    "version_id": item.get("version_id"),
                    "user_id": item_user_id,
                    "manual": True,
                }
                if slot_index > 0:
                    record["last_slot_index"] = slot_index
                if status == "sent":
                    record["last_reminded_at"] = sent_at
                state_items[key] = record
            state["updated_at"] = sent_at
            _packaging_approval_write_reminder_state(
                state,
                directory_fd=state_directory_fd,
            )
        return counts, len(claimed_records) if status == "sent" else 0


# 包装审批：处理相关业务逻辑，对应 packaging_approval_decision_process_lock。
@contextmanager
def _packaging_approval_decision_process_lock(project_id: int, version_id: int, role_key: str):
    safe_role = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(role_key or "role"))[:40] or "role"
    lock_dir = PACKAGING_APPROVAL_STATE_DIR / "decision_locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{int(project_id)}-{int(version_id)}-{safe_role}.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_send_due_reviewer_reminders。
def _packaging_approval_send_due_reviewer_reminders(*, force: bool = False) -> dict[str, int]:
    counts = {"sent": 0, "skipped": 0, "failed": 0}
    config = _dingtalk_bot_config("primary")
    if not config.ready:
        return counts
    current_time = time.time()
    if _portal_is_weekend(_portal_datetime_from_timestamp(current_time)):
        return counts
    with _packaging_approval_reminder_process_lock() as state_directory_fd:
        if state_directory_fd is False:
            return counts
        return _packaging_approval_send_due_reviewer_reminders_locked(
            current_time=current_time,
            counts=counts,
            config=config,
            force=force,
            directory_fd=state_directory_fd,
        )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_send_due_reviewer_reminders_locked。
def _packaging_approval_send_due_reviewer_reminders_locked(
    *,
    current_time: float,
    counts: dict[str, int],
    config: DingTalkBotConfig,
    force: bool,
    directory_fd: int | None = None,
) -> dict[str, int]:
    with PACKAGING_APPROVAL_REMINDER_LOCK:
        state = _packaging_approval_read_reminder_state(directory_fd=directory_fd)
        state_items = state.setdefault("items", {})
        if not isinstance(state_items, dict):
            state_items = {}
            state["items"] = state_items
        pending_items = _packaging_approval_pending_reviewer_reminder_items(current_time)
        due_items = [
            item
            for item in pending_items
            if _packaging_approval_reminder_item_due(item, state_items, now=current_time, force=force)
        ]
        grouped: dict[int, list[dict[str, object]]] = {}
        for item in due_items:
            try:
                user_id = int(item.get("user_id") or 0)
            except Exception:
                continue
            if user_id > 0:
                grouped.setdefault(user_id, []).append(item)

        for user_id, user_items in grouped.items():
            reminder_slot_indices = sorted(
                {
                    _packaging_approval_reminder_slot_index(item, current_time)
                    for item in user_items
                }
            )
            reminder_slot_indices = [slot_index for slot_index in reminder_slot_indices if slot_index > 0]
            user_items.sort(
                key=lambda item: (
                    float(((item.get("deadline") or {}).get("due_at") or 0)),
                    str(item.get("project_title") or ""),
                )
            )
            first_item = user_items[0]
            contact = dict(first_item.get("contact") or {})
            at_mobiles, at_user_ids, _, mention_tokens = _packaging_approval_dingtalk_targets([contact] if contact else [])
            fallback_mention_names = _packaging_approval_dingtalk_fallback_mention_names([contact] if contact else [])
            mention_line = _packaging_approval_dingtalk_mention_line("reviewer_daily_reminder", mention_tokens)
            if not mention_line:
                mention_line = f"{first_item.get('user_name') or '审稿人'} 请处理待审核稿件"
            text_lines = [
                "包装设计稿待办催办 ⏰",
                "",
                mention_line,
                "",
                f"待办数量：{len(user_items)}",
                "提醒周期：每 24 小时一次",
                "",
            ]
            for index, item in enumerate(user_items[:8], start=1):
                deadline = item.get("deadline") or {}
                title = _packaging_approval_markdown_inline(item.get("project_title"))
                role_label = _packaging_approval_markdown_inline(item.get("role_label"))
                version_label = _packaging_approval_markdown_inline(item.get("version_label"))
                deadline_label = _packaging_approval_markdown_inline(item.get("deadline_label") or deadline.get("label") or "待处理")
                due_label = _packaging_approval_markdown_inline(item.get("due_label") or deadline.get("due_label") or "")
                detail_url = str(item.get("detail_url") or "")
                text_lines.extend(
                    [
                        f"{index}. {title}",
                        f"   当前版本：{version_label}",
                        f"   审核角色：{role_label}",
                        f"   截止时间：{due_label or '未记录'}",
                        f"   剩余时间：{deadline_label}",
                        f"   打开确认页面：{detail_url}",
                    ]
                )
            if len(user_items) > 8:
                text_lines.extend(["", f"还有 {len(user_items) - 8} 个待办，请打开包装设计稿确认页查看。"])

            # Persist the current reminder slots before making the external call.
            # A crash after DingTalk accepts the request must not make the next
            # timer invocation send the same slot again.
            claim_id = uuid.uuid4().hex
            for item in user_items:
                reminder_slot_index = _packaging_approval_reminder_slot_index(item, current_time)
                state_items[str(item.get("key") or "")] = {
                    "claim_id": claim_id,
                    "last_attempted_at": current_time,
                    "last_slot_index": reminder_slot_index,
                    "last_status": "claimed",
                    "last_message": "pre_send_claim",
                    "project_id": item.get("project_id"),
                    "version_id": item.get("version_id"),
                    "user_id": user_id,
                }
            state["updated_at"] = current_time
            _packaging_approval_write_reminder_state(state, directory_fd=directory_fd)

            result = send_text_message(
                config,
                content="\n".join(text_lines),
                at_mobiles=at_mobiles,
                at_user_ids=at_user_ids,
            )
            status_key = result.status if result.status in counts else "failed"
            counts[status_key] += 1
            project_ids = [int(item.get("project_id") or 0) for item in user_items]
            version_ids = [int(item.get("version_id") or 0) for item in user_items]
            _packaging_approval_dingtalk_log(
                {
                    "created_at": current_time,
                    "event_key": "reviewer_daily_reminder",
                    "user_id": user_id,
                    "recipient_count": 1,
                    "project_ids": project_ids,
                    "version_ids": version_ids,
                    "item_count": len(user_items),
                    "reminder_slot_indices": reminder_slot_indices,
                    "at_mobile_count": len(at_mobiles),
                    "at_userid_count": len(at_user_ids),
                    "mention_token_count": len(mention_tokens),
                    "fallback_mention_count": len(fallback_mention_names),
                    "fallback_mention_names": fallback_mention_names[:20],
                    "bot_enabled": config.enabled,
                    "webhook_configured": bool(config.webhook.strip()),
                    "message_type": "text",
                    "status": result.status,
                    "message": result.message,
                    "errcode": result.errcode,
                },
                channel="primary",
            )
            for item in user_items:
                reminder_slot_index = _packaging_approval_reminder_slot_index(item, current_time)
                record = {
                    "claim_id": claim_id,
                    "last_attempted_at": current_time,
                    "last_slot_index": reminder_slot_index,
                    "last_status": result.status,
                    "last_message": result.message,
                    "project_id": item.get("project_id"),
                    "version_id": item.get("version_id"),
                    "user_id": user_id,
                }
                if result.status == "sent":
                    record["last_reminded_at"] = current_time
                state_items[str(item.get("key") or "")] = record
            state["updated_at"] = current_time
            _packaging_approval_write_reminder_state(state, directory_fd=directory_fd)
        return counts


# 包装审批：保留旧入口用于尽早暴露错误接线；提醒只允许由 systemd timer 触发。
def _ensure_packaging_approval_reminder_scheduler_started() -> None:
    raise RuntimeError("包装审批催办必须由独立 systemd timer 运行，禁止在 Web Worker 中启动")
