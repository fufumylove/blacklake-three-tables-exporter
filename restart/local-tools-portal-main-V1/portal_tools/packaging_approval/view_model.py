"""View-model helpers for packaging approval pages."""
from __future__ import annotations

import re
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import g, request, url_for


def configure_packaging_approval_view_model_service(bindings: dict[str, object]) -> None:
    """Bind app-level helpers used by the legacy packaging approval view code."""
    globals().update(bindings)


# 包装审批：处理相关业务逻辑，对应 packaging_approval_version_view。
def _packaging_approval_version_view(
    version: dict[str, object],
    *,
    current_version_id: int | None = None,
    include_page_meta: bool = False,
) -> dict[str, object]:
    version_id = int(version.get("id") or 0)
    original_name = str(version.get("original_name") or "")
    suffix = Path(original_name).suffix.lower()
    file_kind_label = _packaging_approval_version_file_label(version)
    can_preview = _packaging_approval_can_preview_version(version)
    project_id = int(version.get("project_id") or 0)
    page_count = _packaging_approval_pdf_page_count(version) if can_preview and include_page_meta else (1 if can_preview else 0)
    page_routes = [
        {
            "page": page_number,
            "image_route": url_for("preview_packaging_approval_version_image", version_id=version_id, page=page_number),
            "view_route": url_for(
                "packaging_approval_project_detail",
                project_id=project_id,
                version_id=version_id,
                page=page_number,
            )
            if project_id
            else "",
        }
        for page_number in range(1, page_count + 1)
    ] if include_page_meta and can_preview else []
    return {
        **version,
        "is_current": bool(current_version_id and version_id == current_version_id),
        "file_kind_label": file_kind_label,
        "file_extension": suffix,
        "can_preview": can_preview,
        "size_label": _format_storage_bytes(version.get("size_bytes")),
        "download_route": url_for("download_packaging_approval_version", version_id=version_id),
        "preview_route": url_for("preview_packaging_approval_version", version_id=version_id) if can_preview else "",
        "page_image_route": url_for("preview_packaging_approval_version_image", version_id=version_id, page=1) if can_preview and shutil.which("pdftoppm") else "",
        "thumbnail_route": url_for("preview_packaging_approval_version_thumbnail", version_id=version_id, page=1) if can_preview and shutil.which("pdftoppm") else "",
        "compact_thumbnail_route": url_for(
            "preview_packaging_approval_version_thumbnail",
            version_id=version_id,
            page=1,
            variant="compact",
        ) if can_preview and shutil.which("pdftoppm") else "",
        "page_count": page_count,
        "page_routes": page_routes,
        "view_route": url_for("packaging_approval_project_detail", project_id=project_id, version_id=version_id) if project_id else "",
    }


# 包装审批：先确定选中版本，再只为该版本读取真实页数和页码路由。
def _packaging_approval_version_views(
    raw_versions: list[dict[str, object]],
    *,
    current_version_id: int | None = None,
    requested_version_id: int | None = None,
) -> tuple[list[dict[str, object]], int | None]:
    available_ids = {
        int(version.get("id") or 0)
        for version in raw_versions
        if int(version.get("id") or 0) > 0
    }
    current_key = int(current_version_id or 0)
    selected_version_id = current_key if current_key in available_ids else None
    if requested_version_id and int(requested_version_id) in available_ids:
        selected_version_id = int(requested_version_id)
    selected_key = int(selected_version_id or 0)
    versions = [
        _packaging_approval_version_view(
            version,
            current_version_id=current_version_id,
            include_page_meta=int(version.get("id") or 0) == selected_key,
        )
        for version in raw_versions
    ]
    return versions, selected_version_id


# 包装审批：处理相关业务逻辑，对应 packaging_approval_timestamp。
def _packaging_approval_timestamp(value: object) -> float:
    try:
        timestamp = float(value or 0)
    except Exception:
        timestamp = 0.0
    return timestamp if timestamp > 0 else 0.0


# 包装审批：处理相关业务逻辑，对应 packaging_approval_duration_label。
def _packaging_approval_duration_label(seconds: float) -> str:
    remaining = max(int(seconds), 0)
    total_minutes = max(0, int((remaining + 59) // 60))
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days:
        return f"剩 {days}天{hours}小时{minutes}分钟"
    if hours:
        return f"剩 {hours}小时{minutes}分钟"
    return f"剩 {minutes}分钟"


# 站点通用：处理相关业务逻辑，对应 portal_is_weekend。
def _portal_is_weekend(moment: datetime) -> bool:
    return _portal_datetime(moment).weekday() >= 5


# 站点通用：处理相关业务逻辑，对应 portal_next_work_moment。
def _portal_next_work_moment(moment: datetime) -> datetime:
    current = _portal_datetime(moment)
    while _portal_is_weekend(current):
        current = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return current


# 站点通用：处理相关业务逻辑，对应 portal_next_midnight。
def _portal_next_midnight(moment: datetime) -> datetime:
    return (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


# 站点通用：处理相关业务逻辑，对应 portal_add_work_seconds。
def _portal_add_work_seconds(start_timestamp: float, seconds: float) -> float:
    current = _portal_next_work_moment(_portal_datetime_from_timestamp(start_timestamp))
    remaining = max(float(seconds), 0.0)
    while remaining > 0:
        current = _portal_next_work_moment(current)
        day_end = _portal_next_midnight(current)
        span = max((day_end - current).total_seconds(), 0.0)
        if span <= 0:
            current = day_end
            continue
        step = min(remaining, span)
        current += timedelta(seconds=step)
        remaining -= step
    return current.timestamp()


# 站点通用：处理相关业务逻辑，对应 portal_work_seconds_between。
def _portal_work_seconds_between(start_timestamp: float, end_timestamp: float) -> float:
    start = float(start_timestamp or 0)
    end = float(end_timestamp or 0)
    if end <= start:
        return 0.0
    current = _portal_datetime_from_timestamp(start)
    finish = _portal_datetime_from_timestamp(end)
    total = 0.0
    guard = 0
    while current < finish and guard < 4000:
        guard += 1
        current = _portal_next_work_moment(current)
        if current >= finish:
            break
        segment_end = min(_portal_next_midnight(current), finish)
        if not _portal_is_weekend(current):
            total += max((segment_end - current).total_seconds(), 0.0)
        current = segment_end
    return total


# 包装审批：处理相关业务逻辑，对应 packaging_approval_deadline_view。
def _packaging_approval_deadline_view(
    started_at: object,
    *,
    reviewer_total_count: int = 0,
    reviewer_done_count: int = 0,
    now: float | None = None,
) -> dict[str, object]:
    start_timestamp = _packaging_approval_timestamp(started_at)
    if not start_timestamp:
        return {}
    current_time = float(now or time.time())
    due_at = _portal_add_work_seconds(start_timestamp, PACKAGING_APPROVAL_REVIEW_WINDOW_SECONDS)
    remaining_calendar_seconds = due_at - current_time
    remaining_seconds = (
        _portal_work_seconds_between(current_time, due_at)
        if remaining_calendar_seconds > 0
        else remaining_calendar_seconds
    )
    total_count = max(int(reviewer_total_count or 0), 0)
    done_count = max(min(int(reviewer_done_count or 0), total_count), 0) if total_count else 0
    pending_count = max(total_count - done_count, 0)
    is_complete = total_count > 0 and pending_count == 0
    is_overdue = remaining_calendar_seconds < 0 and not is_complete
    is_urgent = 0 <= remaining_seconds <= PACKAGING_APPROVAL_REVIEW_WARNING_SECONDS and not is_complete
    if is_complete:
        status_key = "complete"
        label = "已完成"
        card_label = f"{done_count}/{total_count} 人已处理"
    elif is_overdue:
        status_key = "overdue"
        label = "已超时"
        card_label = f"{pending_count} 人已超时"
    elif is_urgent:
        status_key = "urgent"
        label = _packaging_approval_duration_label(remaining_seconds)
        card_label = label
    else:
        status_key = "active"
        label = _packaging_approval_duration_label(remaining_seconds)
        card_label = label
    return {
        "started_at": start_timestamp,
        "due_at": due_at,
        "due_label": _portal_datetime_from_timestamp(due_at).strftime("%m-%d %H:%M"),
        "remaining_seconds": int(remaining_seconds),
        "remaining_calendar_seconds": int(remaining_calendar_seconds),
        "label": label,
        "card_label": card_label,
        "status_key": status_key,
        "is_complete": is_complete,
        "is_overdue": is_overdue,
        "is_urgent": is_urgent,
        "timezone": PORTAL_TIMEZONE_NAME,
        "workday_count": 3,
        "reviewer_total_count": total_count,
        "reviewer_done_count": done_count,
        "reviewer_pending_count": pending_count,
    }


def _packaging_approval_deadline_status_view(
    deadline: dict[str, object],
    effective_status: object,
) -> dict[str, object]:
    if str(effective_status or "") != "needs_revision":
        return deadline
    return {
        **deadline,
        "status_key": "revision",
        "label": "需修改",
        "card_label": "需要上传新版",
        "is_complete": False,
        "is_overdue": False,
        "is_urgent": False,
        "is_static": True,
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_decision_summary。
def _packaging_approval_decision_summary(
    project: dict[str, object],
    decisions: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    current_version_id = project.get("current_version_id")
    version_id = int(current_version_id) if current_version_id else None
    if decisions is None:
        decisions = (
            list_packaging_approval_decisions(
                _ensure_packaging_approval_db(),
                project_id=int(project["id"]),
                version_id=version_id,
            )
            if version_id
            else []
        )
    by_role = {str(item.get("role_key") or ""): item for item in decisions}
    participant_role_keys = _packaging_approval_project_participant_role_keys(int(project["id"]))
    scoped_roles = [
        role for role in PACKAGING_APPROVAL_ROLES
        if not participant_role_keys or str(role.get("key") or "") in participant_role_keys
    ]
    role_items = []
    approved_count = 0
    revision_count = 0
    for role in scoped_roles:
        key = str(role["key"])
        decision = by_role.get(key)
        decision_key = str((decision or {}).get("decision") or "").strip()
        if decision_key == "approved":
            approved_count += 1
        if decision_key == "changes_requested":
            revision_count += 1
        role_items.append(
            {
                **role,
                "decision": decision_key,
                "decision_label": PACKAGING_APPROVAL_DECISION_LABELS.get(decision_key, "待确认"),
                "note": str((decision or {}).get("note") or ""),
                "decided_by_user_id": (decision or {}).get("decided_by_user_id"),
                "decided_by_name": str((decision or {}).get("decided_by_name") or ""),
                "decided_at": (decision or {}).get("decided_at"),
                "is_approved": decision_key == "approved",
                "needs_revision": decision_key == "changes_requested",
                "is_pending": decision_key not in {"approved", "changes_requested"},
            }
        )
    total = len(scoped_roles)
    return {
        "roles": role_items,
        "review_scope_keys": [str(role.get("key") or "") for role in scoped_roles],
        "has_review_scope": bool(participant_role_keys),
        "approved_count": approved_count,
        "revision_count": revision_count,
        "pending_count": max(total - approved_count - revision_count, 0),
        "total_count": total,
        "all_approved": total > 0 and approved_count == total and revision_count == 0 and version_id is not None,
        "has_revision": revision_count > 0,
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_reviewer_people。
def _packaging_approval_reviewer_people(
    summary: dict[str, object],
    participants_by_role: dict[str, list[dict[str, object]]],
    *,
    comments: list[dict[str, object]] | None = None,
    version_id: int | None = None,
    deadline: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    comment_activity_by_user: dict[int, float] = {}
    version_marker = int(version_id) if version_id else None
    for comment in comments or []:
        if version_marker and int(comment.get("version_id") or 0) != version_marker:
            continue
        try:
            user_id = int(comment.get("created_by_user_id") or 0)
        except Exception:
            continue
        if user_id <= 0:
            continue
        comment_activity_by_user[user_id] = max(
            comment_activity_by_user.get(user_id, 0.0),
            _packaging_approval_timestamp(comment.get("created_at")),
        )

    people: list[dict[str, object]] = []
    deadline_status = str((deadline or {}).get("status_key") or "")
    pending_status_key = "overdue" if deadline_status == "overdue" else "pending"
    pending_status_label = "待处理"
    pending_deadline_label = str((deadline or {}).get("label") or "")
    for role in list(summary.get("roles") or []):
        role_key = str(role.get("key") or "").strip()
        role_label = str(role.get("label") or _packaging_approval_role_label(role_key))
        decision_key = str(role.get("decision") or "").strip()
        assigned = list(participants_by_role.get(role_key) or [])
        decided_by_name = str(role.get("decided_by_name") or "").strip()
        try:
            decided_by_user_id = int(role.get("decided_by_user_id") or 0)
        except Exception:
            decided_by_user_id = 0
        decision_status = {
            "approved": ("approved", "已通过"),
            "changes_requested": ("revision", "请求修改"),
        }.get(decision_key)
        inherited_decision_label = {
            "approved": "角色已通过",
            "changes_requested": "角色需修改",
        }.get(decision_key, "")

        if assigned:
            for person in assigned:
                name = str(person.get("label") or person.get("display_name") or person.get("username") or "").strip()
                if not name:
                    name = f"用户{person.get('user_id') or ''}".strip() or "未命名用户"
                try:
                    user_id = int(person.get("user_id") or 0)
                except Exception:
                    user_id = 0
                comment_at = comment_activity_by_user.get(user_id, 0.0) if user_id else 0.0
                decision_matches_user = bool(decision_status and user_id and decided_by_user_id == user_id)
                decision_applies_to_single_reviewer = bool(decision_status and len(assigned) == 1 and not decided_by_user_id)
                if decision_status:
                    # Decisions are stored per version and role, so one reviewer's
                    # decision completes the role for every assigned recipient.
                    status_key, status_label = decision_status
                    if not (decision_matches_user or decision_applies_to_single_reviewer) and inherited_decision_label:
                        status_label = inherited_decision_label
                    action_at = role.get("decided_at")
                    deadline_label = ""
                elif comment_at:
                    status_key = "commented"
                    status_label = "已评论"
                    action_at = comment_at
                    deadline_label = ""
                else:
                    status_key = pending_status_key
                    status_label = pending_status_label
                    action_at = None
                    deadline_label = pending_deadline_label
                people.append(
                    {
                        "role_key": role_key,
                        "role_label": role_label,
                        "user_id": user_id,
                        "name": name,
                        "status_key": status_key,
                        "status_label": status_label,
                        "deadline_label": deadline_label,
                        "note": str(role.get("note") or ""),
                        "decided_at": role.get("decided_at"),
                        "commented_at": comment_at or None,
                        "action_at": action_at,
                    }
                )
            continue

        if decision_status and decided_by_name:
            status_key, status_label = decision_status
            people.append(
                {
                    "role_key": role_key,
                    "role_label": role_label,
                    "user_id": decided_by_user_id or None,
                    "name": decided_by_name,
                    "status_key": status_key,
                    "status_label": status_label,
                    "deadline_label": "",
                    "note": str(role.get("note") or ""),
                    "decided_at": role.get("decided_at"),
                    "commented_at": None,
                    "action_at": role.get("decided_at"),
                }
            )
        else:
            people.append(
                {
                    "role_key": role_key,
                    "role_label": role_label,
                    "user_id": None,
                    "name": "未指定审核人",
                    "status_key": "missing",
                    "status_label": "未指定",
                    "deadline_label": pending_deadline_label,
                    "note": str(role.get("note") or ""),
                    "decided_at": role.get("decided_at"),
                    "commented_at": None,
                    "action_at": None,
                }
            )
    return people

# 包装审批：处理相关业务逻辑，对应 packaging_approval_project_view。
def _packaging_approval_project_view(project: dict[str, object]) -> dict[str, object]:
    refreshed = _packaging_approval_refresh_status(int(project["id"])) or project
    if "comment_count" in project and "comment_count" not in refreshed:
        refreshed["comment_count"] = int(project.get("comment_count") or 0)
    effective_status = str(refreshed.get("status") or "reviewing")
    if refreshed.get("deleted_at"):
        effective_status = "deleted"
    elif refreshed.get("archived_at"):
        effective_status = "archived"
    current_version_id = int(refreshed["current_version_id"]) if refreshed.get("current_version_id") else None
    decisions = (
        list_packaging_approval_decisions(
            _ensure_packaging_approval_db(),
            project_id=int(refreshed["id"]),
            version_id=current_version_id,
        )
        if current_version_id
        else []
    )
    summary = _packaging_approval_decision_summary(refreshed, decisions)
    current_version = get_packaging_approval_version(_ensure_packaging_approval_db(), current_version_id) if current_version_id else None
    current_version_started_at = _packaging_approval_timestamp(
        (current_version or {}).get("created_at")
        or refreshed.get("current_version_created_at")
        or refreshed.get("created_at")
    )
    current_version_comments = [
        comment for comment in list_packaging_approval_comments(
            _ensure_packaging_approval_db(),
            project_id=int(refreshed["id"]),
            limit=1000,
        )
        if current_version_id and int(comment.get("version_id") or 0) == int(current_version_id)
    ]
    participants = [
        _packaging_approval_participant_view(participant)
        for participant in list_packaging_approval_participants(
            _ensure_packaging_approval_db(),
            project_id=int(refreshed["id"]),
        )
    ]
    role_settings = list_packaging_approval_reviewer_role_settings(_ensure_packaging_approval_db())
    role_member_orders = list_packaging_approval_reviewer_role_member_orders(_ensure_packaging_approval_db())
    participants.sort(
        key=lambda item: (
            _packaging_approval_role_sort_order(str(item.get("role_key") or ""), role_settings),
            role_member_orders.get(str(item.get("role_key") or ""), {}).get(int(item.get("user_id") or 0)) or 100000,
            str(item.get("label") or "").lower(),
        )
    )
    participants_by_role = _packaging_approval_participants_by_role(participants)
    preliminary_deadline = _packaging_approval_deadline_view(current_version_started_at)
    reviewer_people = _packaging_approval_reviewer_people(
        summary,
        participants_by_role,
        comments=current_version_comments,
        version_id=current_version_id,
        deadline=preliminary_deadline,
    )
    total_count = int(summary.get("total_count") or 0)
    approved_count = int(summary.get("approved_count") or 0)
    reviewer_total_count = sum(1 for person in reviewer_people if str(person.get("status_key") or "") != "missing")
    reviewer_done_count = sum(
        1
        for person in reviewer_people
        if str(person.get("status_key") or "") in {"approved", "revision", "commented"}
    )
    reviewer_pending_people = [
        person
        for person in reviewer_people
        if str(person.get("status_key") or "") not in {"approved", "revision", "commented"}
    ]
    deadline = _packaging_approval_deadline_view(
        current_version_started_at,
        reviewer_total_count=reviewer_total_count,
        reviewer_done_count=reviewer_done_count,
    )
    deadline = _packaging_approval_deadline_status_view(deadline, effective_status)
    summary = {
        **summary,
        "reviewer_people": reviewer_people,
        "pending_reviewer_people": reviewer_pending_people,
        "reviewer_total_count": reviewer_total_count,
        "reviewer_done_count": reviewer_done_count,
        "reviewer_pending_count": max(reviewer_total_count - reviewer_done_count, 0),
        "reviewer_all_done": reviewer_total_count > 0 and reviewer_done_count >= reviewer_total_count,
        "reviewer_done_percent": int(round((reviewer_done_count / reviewer_total_count) * 100)) if reviewer_total_count else 0,
        "approved_percent": int(round((approved_count / total_count) * 100)) if total_count else 0,
    }
    current_user = getattr(g, "auth_user", None)
    assigned_review_role_keys = _packaging_approval_assigned_review_role_keys(participants_by_role)
    active_review_role_keys = _packaging_approval_review_role_keys_for_user(participants_by_role, current_user)
    review_scope_keys = {
        str(role_key)
        for role_key in list(summary.get("review_scope_keys") or [])
        if str(role_key) in PACKAGING_APPROVAL_REVIEW_ROLE_KEYS
    }
    active_review_roles = _packaging_approval_roles_for_keys(
        _packaging_approval_review_roles(),
        active_review_role_keys,
    )
    active_comment_role_keys = _packaging_approval_comment_role_keys_for_user(
        participants_by_role,
        refreshed,
        current_user,
    )
    active_comment_roles = _packaging_approval_roles_for_keys(
        _packaging_approval_comment_roles(),
        active_comment_role_keys,
    )
    assigned_review_roles = _packaging_approval_roles_for_keys(_packaging_approval_review_roles(), assigned_review_role_keys)
    decisions_by_role = {
        str(role.get("key") or ""): role
        for role in list(summary.get("roles") or [])
        if str(role.get("decision") or "") in {"approved", "changes_requested"}
    }
    withdrawable_review_roles = []
    if effective_status not in {"archived", "deleted", "sent_to_customer"}:
        withdrawable_review_roles = [
            {
                **role,
                "decision": decisions_by_role[str(role.get("key") or "")].get("decision"),
                "decision_label": decisions_by_role[str(role.get("key") or "")].get("decision_label"),
            }
            for role in active_review_roles
            if str(role.get("key") or "") in decisions_by_role
        ]
    can_manage = _packaging_approval_can_manage_project(refreshed, current_user)
    can_interact = _packaging_approval_can_interact_with_project(refreshed, participants_by_role, current_user)
    can_edit_participants = _packaging_approval_can_edit_participants(refreshed, current_user)
    return {
        **refreshed,
        "effective_status": effective_status,
        "status_label": _packaging_approval_status_label(effective_status),
        "status_class": _packaging_approval_status_class(effective_status),
        "detail_route": url_for("packaging_approval_project_detail", project_id=refreshed["id"]),
        "new_version_route": url_for("add_packaging_approval_version_route", project_id=refreshed["id"]),
        "participants_route": url_for("set_packaging_approval_participants_route", project_id=refreshed["id"]),
        "comment_route": url_for("add_packaging_approval_comment_route", project_id=refreshed["id"]),
        "decision_route": url_for("set_packaging_approval_decision_route", project_id=refreshed["id"]),
        "withdraw_decision_route": url_for("withdraw_packaging_approval_decision_route", project_id=refreshed["id"]),
        "send_route": url_for("send_packaging_approval_to_customer_route", project_id=refreshed["id"]),
        "archive_route": url_for("archive_packaging_approval_project_route", project_id=refreshed["id"]),
        "delete_route": url_for("delete_packaging_approval_project_route", project_id=refreshed["id"]),
        "restore_route": url_for("restore_packaging_approval_project_route", project_id=refreshed["id"]),
        "activity_route": url_for("packaging_approval_project_activity", project_id=refreshed["id"]),
        "send_label": "标记内部完成",
        "send_disabled_reason": "已选审核人全部确认后，才能标记内部完成。",
        "summary": summary,
        "participants": participants,
        "participants_by_role": participants_by_role,
        "deadline": deadline,
        "assigned_review_roles": assigned_review_roles,
        "review_scope_label": _packaging_approval_review_scope_label(review_scope_keys),
        "active_review_roles": active_review_roles,
        "active_comment_roles": active_comment_roles,
        "withdrawable_review_roles": withdrawable_review_roles,
        "can_review": bool(active_review_roles),
        "can_comment": bool(active_comment_roles),
        "can_interact": can_interact,
        "can_manage": can_manage,
        "can_edit_participants": can_edit_participants,
        "can_upload_version": _packaging_approval_can_upload_version(refreshed, current_user),
        "current_version": _packaging_approval_version_view(current_version, current_version_id=current_version_id) if current_version else None,
    }

# 包装审批：处理相关业务逻辑，对应 packaging_approval_project_identity。
def _packaging_approval_project_identity(project: dict[str, object]) -> tuple[str, str, str]:
    # 通用逻辑：规范化输入值或字段格式，对应 normalize。
    def normalize(value: object) -> str:
        return re.sub(r"\s+", " ", str(value or "").strip()).lower()

    return (
        normalize(project.get("title")),
        normalize(project.get("keycode")),
        normalize(project.get("customer")),
    )


# 包装审批：处理相关业务逻辑，对应 packaging_approval_dedupe_project_views。
def _packaging_approval_dedupe_project_views(projects: list[dict[str, object]]) -> list[dict[str, object]]:
    seen: set[tuple[str, str, str]] = set()
    deduped: list[dict[str, object]] = []
    for project in projects:
        identity = _packaging_approval_project_identity(project)
        if identity[0] and identity in seen:
            continue
        if identity[0]:
            seen.add(identity)
        deduped.append(project)
    return deduped


# 包装审批：在单次页面构建内复用同一项目视图，避免重复刷新和逐项目查询。
def _packaging_approval_request_project_view(
    project: dict[str, object],
    cache: dict[int, dict[str, object]],
) -> dict[str, object]:
    try:
        project_id = int(project.get("id") or 0)
    except (TypeError, ValueError):
        project_id = 0
    if project_id > 0 and project_id in cache:
        return cache[project_id]

    view = _packaging_approval_project_view(project)
    if project_id > 0:
        cache[project_id] = view
    return view

# 包装审批：处理相关业务逻辑，对应 packaging_approval_has_pending_review。
def _packaging_approval_has_pending_review(
    project: dict[str, object],
    role_keys: set[str],
    user: dict[str, object] | None = None,
) -> bool:
    if not role_keys:
        return False
    if str(project.get("status") or "") not in {"reviewing", "needs_revision"}:
        return False
    try:
        user_id = int((user or {}).get("id") or 0)
    except Exception:
        user_id = 0
    pending_people = list((project.get("summary") or {}).get("pending_reviewer_people") or [])
    if pending_people:
        for person in pending_people:
            role_key = str(person.get("role_key") or "")
            if role_key not in role_keys:
                continue
            if _is_admin(user) or not user_id:
                return True
            try:
                if int(person.get("user_id") or 0) == user_id:
                    return True
            except Exception:
                continue
        return False
    for role in (project.get("summary") or {}).get("roles", []):
        role_key = str(role.get("key") or "")
        if role_key in role_keys and role.get("is_pending"):
            return True
    return False


# 包装审批：处理相关业务逻辑，对应 packaging_approval_pending_people_for_user。
def _packaging_approval_pending_people_for_user(
    project: dict[str, object],
    user: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    user = user if user is not None else getattr(g, "auth_user", None)
    effective_status = str(project.get("effective_status") or project.get("status") or "")
    if effective_status not in {"reviewing", "needs_revision"}:
        return []
    result: list[dict[str, object]] = []
    if effective_status == "needs_revision" and bool(project.get("can_manage")):
        try:
            user_id = int((user or {}).get("id") or 0)
        except Exception:
            user_id = 0
        name = str(
            (user or {}).get("display_name")
            or (user or {}).get("username")
            or "设计修改"
        ).strip()
        result = [
            {
                "role_key": "design_revision",
                "role_label": "设计修改",
                "user_id": user_id or None,
                "name": name,
                "status_key": "needs_revision",
                "status_label": "需要上传新版",
                "deadline_label": "",
                "action_at": None,
            }
        ]
    # Revision follow-up and unfinished reviews are independent actions.
    pending_people = list((project.get("summary") or {}).get("pending_reviewer_people") or [])
    if not pending_people:
        return result
    if _is_admin(user):
        return result + pending_people
    try:
        user_id = int((user or {}).get("id") or 0)
    except Exception:
        user_id = 0
    if not user_id:
        return result
    for person in pending_people:
        try:
            if int(person.get("user_id") or 0) == user_id:
                result.append(person)
        except Exception:
            continue
    return result


# 包装审批：处理相关业务逻辑，对应 packaging_approval_personal_todo_projects。
def _packaging_approval_personal_todo_projects(
    user: dict[str, object] | None = None,
    *,
    query: str = "",
    limit: int = 1000,
    project_view_cache: dict[int, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    user = user if user is not None else getattr(g, "auth_user", None)
    raw_projects = list_packaging_approval_projects(
        _ensure_packaging_approval_db(),
        query=query,
        limit=limit,
    )
    if project_view_cache is None:
        projects = [_packaging_approval_project_view(project) for project in raw_projects]
    else:
        projects = [
            _packaging_approval_request_project_view(project, project_view_cache)
            for project in raw_projects
        ]
    return [
        project
        for project in _packaging_approval_dedupe_project_views(projects)
        if _packaging_approval_pending_people_for_user(project, user)
    ]


# 包装审批：处理相关业务逻辑，对应 packaging_approval_personal_todo_home_view。
def _packaging_approval_personal_todo_home_view(limit: int = 3) -> dict[str, object]:
    user = getattr(g, "auth_user", None)
    projects = _packaging_approval_personal_todo_projects(user, limit=1000)
    projects.sort(
        key=lambda project: (
            float(((project.get("deadline") or {}).get("due_at") or 0)),
            str(project.get("title") or ""),
        )
    )
    items: list[dict[str, object]] = []
    for project in projects[: max(int(limit or 0), 0)]:
        people = _packaging_approval_pending_people_for_user(project, user)
        role_labels = "、".join(
            dict.fromkeys(str(person.get("role_label") or "") for person in people if person.get("role_label"))
        )
        deadline = dict(project.get("deadline") or {})
        if str(project.get("effective_status") or project.get("status") or "") == "needs_revision":
            has_review = any(person.get("role_key") != "design_revision" for person in people)
            has_revision = any(person.get("role_key") == "design_revision" for person in people)
            if has_review:
                deadline["card_label"] = "待审核 · 需修改" if has_revision else "待你审核"
        items.append(
            {
                "title": project.get("title") or "包装设计稿",
                "detail_route": project.get("detail_route") or url_for("packaging_approval_home"),
                "version_label": (project.get("current_version") or {}).get("version_label") or "当前版本",
                "role_labels": role_labels or "审核人",
                "pending_count": len(people),
                "deadline": deadline,
            }
        )
    return {
        "count": len(projects),
        "items": items,
        "route": url_for("packaging_approval_home", todo=1),
    }


# 包装审批：处理相关业务逻辑，对应 packaging_approval_view_model。
def _packaging_approval_view_model(project_id: int | None = None) -> dict[str, object]:
    db_path = _ensure_packaging_approval_db()
    query = str(request.args.get("q") or "").strip()
    status = str(request.args.get("status") or "").strip().lower()
    if status not in {"", "reviewing", "needs_revision", "approved_internal", "sent_to_customer", "archived", "deleted"}:
        status = ""
    view_mode = str(request.args.get("view") or "grid").strip().lower()
    if view_mode not in {"grid", "list"}:
        view_mode = "grid"
    todo_only = str(request.args.get("todo") or "").strip().lower() in {"1", "true", "yes", "on"}
    if todo_only:
        status = ""
    current_user = getattr(g, "auth_user", None)
    project_views_by_id: dict[int, dict[str, object]] = {}

    # 通用逻辑：处理相关业务逻辑，对应 approval_home。
    def approval_home_route(**overrides: object) -> str:
        values: dict[str, object] = {"q": query, "status": status, "view": view_mode}
        if todo_only:
            values["todo"] = "1"
            values["status"] = ""
        values.update(overrides)
        cleaned = {
            key: value
            for key, value in values.items()
            if value not in {None, ""}
        }
        return url_for("packaging_approval_home", **cleaned)

    if todo_only:
        raw_projects = _packaging_approval_personal_todo_projects(
            current_user,
            query=query,
            limit=1000,
            project_view_cache=project_views_by_id,
        )
    else:
        raw_projects = [
            _packaging_approval_request_project_view(project, project_views_by_id)
            for project in list_packaging_approval_projects(db_path, query=query, status=status, limit=200)
        ]
    projects = _packaging_approval_dedupe_project_views(raw_projects) if status not in {"archived", "deleted"} else raw_projects
    recent_projects = [
        _packaging_approval_request_project_view(project, project_views_by_id)
        for project in list_packaging_approval_projects(db_path, limit=3)
    ]
    status_counts = {key: 0 for key in PACKAGING_APPROVAL_STATUS_LABELS}
    active_project_views = [
        _packaging_approval_request_project_view(project, project_views_by_id)
        for project in list_packaging_approval_projects(db_path, limit=1000)
    ]
    for project in _packaging_approval_dedupe_project_views(active_project_views):
        key = str(project.get("status") or "reviewing")
        if key in status_counts:
            status_counts[key] += 1
    status_counts["archived"] = len(list_packaging_approval_projects(db_path, status="archived", limit=1000))
    status_counts["deleted"] = len(list_packaging_approval_projects(db_path, status="deleted", limit=1000))
    current_project = _packaging_approval_detail_view(project_id) if project_id is not None else None
    inbox_count = status_counts.get("reviewing", 0) + status_counts.get("needs_revision", 0)
    approved_count = status_counts.get("approved_internal", 0) + status_counts.get("sent_to_customer", 0)
    review_roles = _packaging_approval_review_roles()
    comment_roles = _packaging_approval_comment_roles()
    current_user_review_roles = _packaging_approval_roles_for_keys(
        review_roles,
        _packaging_approval_allowed_review_role_keys(current_user),
    )
    current_user_comment_roles = _packaging_approval_roles_for_keys(
        comment_roles,
        _packaging_approval_allowed_comment_role_keys(current_user),
    )
    show_upload_entry = (not todo_only) and status in {"", "reviewing", "needs_revision"}
    can_create_project = _packaging_approval_can_create_project(current_user)
    pending_review_projects = _packaging_approval_dedupe_project_views(active_project_views)
    pending_review_count = sum(
        1
        for project in pending_review_projects
        if _packaging_approval_pending_people_for_user(project, current_user)
    )
    pending_role_labels = "、".join(
        str(role.get("label") or "")
        for role in current_user_review_roles
        if role.get("label")
    )
    notifications = _packaging_approval_event_views(limit=80, include_read_state=True, exclude_read=True)
    notification_teaser = dict(notifications[0]) if notifications else None
    fallback_projects = _packaging_approval_dedupe_project_views(active_project_views)
    fallback_notification_count = pending_review_count or sum(
        1 for project in fallback_projects if int((project.get("summary") or {}).get("pending_count") or 0) > 0
    )
    if notification_teaser is None and fallback_projects:
        fallback_project = fallback_projects[0]
        fallback_version = fallback_project.get("current_version") or {}
        notification_teaser = {
            "title": "待处理稿件" if int((fallback_project.get("summary") or {}).get("pending_count") or 0) else "最近稿件",
            "message": fallback_project.get("title") or "包装设计稿确认",
            "project_title": fallback_project.get("title") or "",
            "actor_name": "系统",
            "created_at": fallback_project.get("updated_at") or fallback_project.get("created_at"),
            "detail_route": fallback_project.get("detail_route") or url_for("packaging_approval_home"),
            "status": "todo" if int((fallback_project.get("summary") or {}).get("pending_count") or 0) else "done",
            "preview_image_route": (
                (fallback_version or {}).get("compact_thumbnail_route")
                or (fallback_version or {}).get("thumbnail_route")
                or (fallback_version or {}).get("page_image_route", "")
            ),
        }
    if notification_teaser:
        notification_teaser["preview_image_route"] = str(notification_teaser.get("preview_image_route") or "")
        try:
            project_id_for_teaser = int(notification_teaser.get("project_id") or 0)
            project_for_teaser = get_packaging_approval_project(db_path, project_id_for_teaser)
            if project_for_teaser and (project_for_teaser.get("archived_at") or project_for_teaser.get("deleted_at")):
                notification_teaser = None
                raise ValueError("inactive_project")
            version_id_for_teaser = int((project_for_teaser or {}).get("current_version_id") or 0)
            version_for_teaser = get_packaging_approval_version(db_path, version_id_for_teaser) if version_id_for_teaser else None
            if version_for_teaser is not None:
                teaser_version_view = _packaging_approval_version_view(
                    version_for_teaser,
                    current_version_id=version_id_for_teaser,
                )
                notification_teaser["preview_image_route"] = (
                    teaser_version_view.get("compact_thumbnail_route")
                    or teaser_version_view.get("thumbnail_route")
                    or teaser_version_view.get("page_image_route", "")
                )
        except Exception:
            if notification_teaser:
                notification_teaser["preview_image_route"] = ""
    display_notifications = notifications or ([notification_teaser] if notification_teaser else [])
    notification_unread_count = len(notifications) if notifications else fallback_notification_count
    notification_todo_count = sum(1 for item in notifications if str(item.get("status") or "") != "done") if notifications else fallback_notification_count
    notification_done_unread_count = sum(1 for item in notifications if str(item.get("status") or "") == "done")
    manual_notify = _admin_packaging_approval_manual_notify_context() if project_id is None and _is_admin(current_user) else None
    return {
        "query": query,
        "status": status,
        "todo_only": todo_only,
        "view_mode": view_mode,
        "result_count": len(projects),
        "nav_items": [
            {"key": "home", "label": "主页", "route": url_for("packaging_approval_home"), "count": ""},
            {"key": "todo", "label": "我的待办", "route": url_for("packaging_approval_home", todo=1), "count": pending_review_count},
            {"key": "inbox", "label": "收件箱", "route": url_for("packaging_approval_home", status="reviewing"), "count": inbox_count},
            {"key": "sent", "label": "内部完成", "route": url_for("packaging_approval_home", status="sent_to_customer"), "count": status_counts.get("sent_to_customer", 0)},
            {"key": "outbox", "label": "发件箱", "route": url_for("packaging_approval_home", status="needs_revision"), "count": status_counts.get("needs_revision", 0)},
            {"key": "approved", "label": "已定稿", "route": url_for("packaging_approval_home", status="approved_internal"), "count": approved_count},
            {"key": "all", "label": "所有文档", "route": url_for("packaging_approval_home"), "count": sum(status_counts.get(key, 0) for key in ("reviewing", "needs_revision", "approved_internal", "sent_to_customer"))},
            {"key": "archived", "label": "已存档", "route": url_for("packaging_approval_home", status="archived"), "count": status_counts.get("archived", 0)},
            {"key": "deleted", "label": "已删除", "route": url_for("packaging_approval_home", status="deleted"), "count": status_counts.get("deleted", 0)},
        ],
        "status_options": [
            {"key": key, "label": label, "count": status_counts.get(key, 0), "route": approval_home_route(status=key, todo="")}
            for key, label in PACKAGING_APPROVAL_STATUS_LABELS.items()
        ],
        "filter_status_options": [
            {"label": "我的待办", "route": url_for("packaging_approval_home", q=query, todo=1, view=view_mode), "active": todo_only},
            {"label": "校对中", "route": approval_home_route(status="reviewing", todo=""), "active": (not todo_only) and status == "reviewing"},
            {"label": "请求的待办事项", "route": approval_home_route(status="needs_revision", todo=""), "active": (not todo_only) and status == "needs_revision"},
            {"label": "带编辑者", "route": approval_home_route(status="reviewing", todo=""), "active": False},
            {"label": "需要新版本", "route": approval_home_route(status="needs_revision", todo=""), "active": False},
            {"label": "已定稿", "route": approval_home_route(status="approved_internal", todo=""), "active": (not todo_only) and status == "approved_internal"},
            {"label": "已存档", "route": approval_home_route(status="archived", todo=""), "active": (not todo_only) and status == "archived"},
            {"label": "已删除", "route": approval_home_route(status="deleted", todo=""), "active": (not todo_only) and status == "deleted"},
        ],
        "clear_filter_route": url_for("packaging_approval_home", q=query, view=view_mode),
        "grid_view_route": approval_home_route(view="grid"),
        "list_view_route": approval_home_route(view="list"),
        "projects": projects,
        "recent_projects": recent_projects,
        "current_project": current_project,
        "roles": review_roles,
        "review_roles": review_roles,
        "comment_roles": comment_roles,
        "current_user_review_roles": current_user_review_roles,
        "current_user_comment_roles": current_user_comment_roles,
        "pending_review_count": pending_review_count,
        "pending_review_role_label": pending_role_labels or "当前部门",
        "pending_review_route": url_for("packaging_approval_home", q=query, todo=1, view=view_mode),
        "show_upload_entry": show_upload_entry,
        "can_create_project": can_create_project,
        "default_role": _packaging_approval_default_role(),
        "default_review_role": _packaging_approval_default_review_role(),
        "default_comment_role": _packaging_approval_default_comment_role(),
        "user_options_by_role": _packaging_approval_user_options_by_role(),
        "create_route": url_for("create_packaging_approval_project_route"),
        "download_archive_route": url_for("download_packaging_approval_archive", q=query, status=status),
        "home_route": url_for("packaging_approval_home"),
        "reference": _packaging_reference_view_model(),
        "notifications": display_notifications,
        "notification_teaser": notification_teaser,
        "notification_unread_count": notification_unread_count,
        "notification_todo_count": notification_todo_count,
        "notification_done_unread_count": notification_done_unread_count,
        "notifications_route": url_for("packaging_approval_notifications"),
        "notification_read_route": url_for("mark_packaging_approval_notifications_read"),
        "manual_notify": manual_notify,
        "manual_notify_return_to": f"{_request_next_target()}#manual-dingtalk-notify" if manual_notify else "",
        "max_upload_mb": MAX_CONTENT_LENGTH_MB,
    }
