"""Owner-scoped web routes for the personal 263 mailbox integration.

The route layer deliberately keeps network access explicit: the inbox page only
reads cached headers, one message body is fetched on demand, and SMTP is entered
only after a durable single-send claim has been recorded.
"""
from __future__ import annotations

import hmac
import ipaddress
from io import BytesIO
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import getaddresses
from pathlib import Path
from typing import Any, Callable

from flask import g, Flask, abort, flash, make_response, redirect, render_template, request, session, url_for, send_file

from .folders import MailFolder, STARRED, STAR_PREFIX, validate_wire_folder
from .ai_service import AI_ERROR_MESSAGES, MailboxAIError
from .crypto import CredentialCipher, CredentialIntegrityError, CredentialKeyError
from .models import (
    ConnectionStatus,
    MailboxConnection,
    MailboxCredentials,
    MessageSummary,
    ReplyDraft,
    SendState,
)
from .provider_263 import (
    AttachmentDownload,
    MAX_ATTACHMENT_METADATA,
    Mailbox263Error,
    MailboxAuthenticationError,
    MailboxConnectionError,
    MailboxMessageTooLargeError,
    MailboxNotFoundError,
    MailboxProtocolError,
    MailboxStaleUidError,
    MailboxTimeoutError,
    MailboxValidationError,
    MessageDetail,
)
from .store import (
    DEFAULT_FOLDER,
    DraftRevisionConflictError,
    DraftTransitionError,
    MailboxConnectionChangedError,
    MailboxRecordNotFoundError,
    MailboxStore,
    MailboxStoreError,
    MailboxUnresolvedSendError,
)


MAILBOX_CSRF_SESSION_KEY = "_personal_mailbox_csrf"
MAILBOX_CSRF_MAX_AGE_SECONDS = 4 * 60 * 60
MAILBOX_AI_BODY_MAX_CHARS = 50_000
MAILBOX_DRAFT_BODY_MAX_CHARS = 500_000
MAILBOX_SMALL_FORM_MAX_BYTES = 32 * 1024
MAILBOX_AI_FORM_MAX_BYTES = 128 * 1024
MAILBOX_SEND_FORM_MAX_BYTES = 8 * 1024 * 1024
MAILBOX_MAX_PAGE_NUMBER = 10_000
MAILBOX_COMPOSE_FOLDER = "OUTBOX"
MAILBOX_COMPOSE_UID_VALIDITY = 1
MAILBOX_COMPOSE_UID = 1
MAILBOX_MAX_RECIPIENTS = 20


class MailboxInputError(ValueError):
    """A bounded local form error whose fixed message is safe to show."""


@dataclass(frozen=True)
class GeneratedMailboxReply:
    """AI output after the user has explicitly consented to one message."""

    subject: str
    body_text: str = field(repr=False)
    provider: str = ""
    model: str = ""


@dataclass(frozen=True)
class MailboxRouteDeps:
    db_path: Path
    enabled: bool
    credential_key: str = field(repr=False)
    allowed_domains: tuple[str, ...]
    recent_limit: int
    current_user: Callable[[], dict[str, object] | None]
    current_user_id: Callable[[], int | None]
    gateway_factory: Callable[[str], Any]
    generate_reply: Callable[[MessageDetail, str, str, str], GeneratedMailboxReply]
    ai_service_name: Callable[[], str]
    forbidden_credential_keys: tuple[str, ...] = field(default=(), repr=False)


def _normalized_domains(values: tuple[str, ...]) -> tuple[str, ...]:
    domains: list[str] = []
    for value in values:
        domain = str(value or "").strip().strip("@").rstrip(".").lower()
        if not domain or "." not in domain or any(char.isspace() for char in domain):
            continue
        if domain not in domains:
            domains.append(domain)
    return tuple(domains)


def _configuration_error(deps: MailboxRouteDeps) -> str:
    if not deps.enabled:
        return "个人邮箱功能尚未启用。"
    if not _normalized_domains(deps.allowed_domains):
        return "个人邮箱允许域名尚未配置，请联系管理员。"
    try:
        CredentialCipher.from_key(deps.credential_key)
    except CredentialKeyError:
        return "个人邮箱安全配置尚未完成，请联系管理员。"
    mailbox_key = str(deps.credential_key or "").strip().encode("utf-8")
    for forbidden_key in deps.forbidden_credential_keys:
        candidate = str(forbidden_key or "").strip().encode("utf-8")
        if candidate and hmac.compare_digest(mailbox_key, candidate):
            return "个人邮箱安全配置尚未完成，请联系管理员。"
    return ""


def _store(deps: MailboxRouteDeps) -> MailboxStore:
    error = _configuration_error(deps)
    if error:
        raise CredentialKeyError(error)
    return MailboxStore(deps.db_path, CredentialCipher.from_key(deps.credential_key))


def _current_owner_id(deps: MailboxRouteDeps) -> int:
    owner_user_id = deps.current_user_id()
    if owner_user_id is None or int(owner_user_id) <= 0:
        abort(401)
    return int(owner_user_id)


def _require_secure_transport() -> None:
    """Allow mailbox data only over HTTPS, except explicit local loopback use."""

    if request.is_secure:
        return
    raw_remote = str(request.remote_addr or "").strip()
    try:
        remote = ipaddress.ip_address(raw_remote)
        if isinstance(remote, ipaddress.IPv6Address) and remote.ipv4_mapped is not None:
            remote = remote.ipv4_mapped
    except ValueError:
        remote = None
    if remote is not None and remote.is_loopback:
        return
    abort(403, description="个人邮箱仅允许通过 HTTPS 或本机地址访问。")


def _require_post_size(limit_bytes: int) -> None:
    """Apply a route-specific cap before Flask parses any mailbox form data."""

    limit = max(1, int(limit_bytes))
    request.max_content_length = limit
    content_length = request.content_length
    if content_length is not None and content_length > limit:
        abort(413, description="邮箱请求内容过大。")


def _csrf_token(deps: MailboxRouteDeps) -> str:
    owner_user_id = _current_owner_id(deps)
    now = int(time.time())
    payload = session.get(MAILBOX_CSRF_SESSION_KEY)
    if isinstance(payload, dict):
        try:
            token = str(payload.get("token") or "")
            issued_at = int(payload.get("issued_at") or 0)
            token_owner = int(payload.get("owner_user_id") or 0)
        except (TypeError, ValueError):
            token = ""
            issued_at = 0
            token_owner = 0
        if (
            token
            and token_owner == owner_user_id
            and 0 <= now - issued_at <= MAILBOX_CSRF_MAX_AGE_SECONDS
        ):
            return token
    token = secrets.token_urlsafe(32)
    session[MAILBOX_CSRF_SESSION_KEY] = {
        "token": token,
        "issued_at": now,
        "owner_user_id": owner_user_id,
    }
    return token


def _require_csrf(deps: MailboxRouteDeps) -> None:
    supplied = str(request.form.get("csrf_token") or "")
    payload = session.get(MAILBOX_CSRF_SESSION_KEY)
    if not isinstance(payload, dict):
        abort(400, description="页面校验已失效，请刷新后重试。")
    try:
        expected = str(payload.get("token") or "")
        issued_at = int(payload.get("issued_at") or 0)
        token_owner = int(payload.get("owner_user_id") or 0)
    except (TypeError, ValueError):
        abort(400, description="页面校验已失效，请刷新后重试。")
    age = int(time.time()) - issued_at
    if (
        not supplied
        or not expected
        or token_owner != _current_owner_id(deps)
        or age < 0
        or age > MAILBOX_CSRF_MAX_AGE_SECONDS
        or not hmac.compare_digest(supplied, expected)
    ):
        abort(400, description="页面校验已失效，请刷新后重试。")


def _private_response(template_name: str, **context: object):
    response = make_response(render_template(template_name, **context))
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


def _timestamp(value: datetime | None) -> float | None:
    return None if value is None else value.timestamp()


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, MailboxAIError):
        return exc.code
    if isinstance(exc, MailboxAuthenticationError):
        return "auth_failed"
    if isinstance(exc, MailboxTimeoutError):
        return "provider_timeout"
    if isinstance(exc, MailboxConnectionError):
        return "provider_unreachable"
    if isinstance(exc, MailboxStaleUidError):
        return "uidvalidity_changed"
    if isinstance(exc, MailboxMessageTooLargeError):
        return "message_too_large"
    if isinstance(exc, MailboxNotFoundError):
        return "message_not_found"
    if isinstance(exc, MailboxProtocolError):
        return "provider_protocol_error"
    if isinstance(exc, MailboxValidationError):
        return "invalid_mailbox_input"
    if isinstance(exc, CredentialIntegrityError):
        return "credential_unreadable"
    if isinstance(exc, MailboxStoreError):
        return "mailbox_store_error"
    return "mailbox_operation_failed"


def _error_message(code: str) -> str:
    return {
        **AI_ERROR_MESSAGES,
        "auth_failed": "客户端授权码已失效，请重新授权。",
        "provider_timeout": "连接263邮箱超时，请稍后手动重试。",
        "provider_unreachable": "暂时无法连接263邮箱，请稍后手动重试。",
        "uidvalidity_changed": "收件箱编号已变化，请先刷新邮件列表。",
        "message_too_large": "这封邮件超过工作台的安全读取上限，请到263网页邮箱查看。",
        "message_not_found": "邮件可能已被移动或删除，请刷新列表。",
        "provider_protocol_error": "263邮箱返回异常，请稍后手动重试。",
        "invalid_mailbox_input": "邮箱输入不符合安全要求，请检查后重试。",
        "credential_unreadable": "邮箱授权信息无法读取，请重新连接邮箱。",
        "credentials_missing": "邮箱授权信息不存在，请重新连接邮箱。",
        "mailbox_store_error": "邮箱数据暂时不可用，请稍后重试。",
        "send_result_unknown": "发送结果不确定。系统不会自动重试，请先到263“已发送”中核对。",
        "send_already_claimed": "这封草稿已经发送或正在处理，不能重复发送。",
    }.get(str(code or ""), "邮箱操作没有完成，请稍后手动重试。")


def _connection_view(connection: object) -> dict[str, object]:
    status = getattr(connection, "status", ConnectionStatus.ERROR)
    status_value = status.value if isinstance(status, ConnectionStatus) else str(status or "error")
    error_code = str(getattr(connection, "last_error_code", "") or "")
    return {
        "email_address": str(getattr(connection, "account_email", "") or ""),
        "status": status_value,
        "status_label": {
            "connected": "正常",
            "syncing": "同步中",
            "checking": "验证中",
            "auth_failed": "需要重新授权",
            "error": "连接异常",
            "disconnected": "尚未连接",
        }.get(status_value, "连接异常"),
        "unread_count": int(getattr(connection, "unread_count", 0) or 0),
        "last_synced_at": _timestamp(getattr(connection, "last_successful_sync_at", None)),
        "last_error": _error_message(error_code) if error_code else "",
        "has_credentials": bool(getattr(connection, "has_credentials", False)),
    }


def _summary_view(summary: MessageSummary) -> dict[str, object]:
    return {
        "folder": summary.folder,
        "uid_validity": summary.uid_validity,
        "uid": summary.remote_uid,
        "subject": summary.subject,
        "sender_name": summary.sender_name,
        "sender_email": summary.sender_address,
        "received_at": _timestamp(summary.received_at),
        "is_unread": summary.is_unread,
        "has_attachments": summary.has_attachments,
        "size_bytes": summary.size_bytes,
    }


def _address_text(items: object) -> str:
    rendered: list[str] = []
    for item in items or ():
        name = str(getattr(item, "display_name", "") or "").strip()
        address = str(getattr(item, "address", "") or "").strip()
        if name and address:
            rendered.append(f"{name} <{address}>")
        elif address or name:
            rendered.append(address or name)
    return ", ".join(rendered)


def _message_view(message: MessageDetail) -> dict[str, object]:
    return {
        "uid": message.uid,
        "uid_validity": message.uid_validity,
        "subject": message.subject,
        "sender_name": message.sender.display_name,
        "sender_email": message.sender.address,
        "to_text": _address_text(message.to),
        "cc_text": _address_text(message.cc),
        "received_at": _timestamp(message.received_at),
        "date_text": "",
        "body_text": message.text,
        "attachments": [
            {
                "index": index,
                "filename": item.filename,
                "content_type": item.content_type,
                "size": item.size_bytes,
            }
            for index, item in enumerate(message.attachments)
        ],
    }


def _draft_view(draft: ReplyDraft) -> dict[str, object]:
    is_compose = draft.source_folder == MAILBOX_COMPOSE_FOLDER
    return {
        "id": draft.draft_id,
        "source_uid": draft.source_uid,
        "source_uid_validity": draft.source_uid_validity,
        "recipient_email": draft.to_addresses[0] if draft.to_addresses else "",
        "to_text": ", ".join(draft.to_addresses),
        "cc_text": ", ".join(draft.cc_addresses),
        "is_compose": is_compose,
        "source_folder": draft.source_folder,
        "kind_label": "新邮件" if is_compose else "回复邮件",
        "subject": draft.subject,
        "body_text": draft.body_text,
        "status": draft.send_state.value,
        "status_label": {
            "draft": "待确认",
            "sending": "发送处理中",
            "sent": "已发送",
            "send_unknown": "发送结果不确定",
        }.get(draft.send_state.value, "状态异常"),
        "revision": draft.revision,
        "last_send_error": _error_message(draft.last_send_error_code)
        if draft.last_send_error_code
        else "",
    }


def _draft_counts(store: MailboxStore, owner_user_id: int) -> dict[str, int]:
    """Derive small navigation counts from owner-scoped draft state only."""

    drafts = store.list_reply_drafts(owner_user_id, limit=200)
    return {
        "draft": sum(1 for item in drafts if item.send_state is SendState.DRAFT),
        "sent": sum(1 for item in drafts if item.send_state is SendState.SENT),
        "uncertain": sum(1 for item in drafts if item.send_state is SendState.SEND_UNKNOWN),
    }


def _email_and_domain(raw_value: object, allowed_domains: tuple[str, ...]) -> tuple[str, str]:
    email_address = str(raw_value or "").strip().lower()
    if (
        len(email_address) > 320
        or email_address.count("@") != 1
        or any(char.isspace() for char in email_address)
        or "\r" in email_address
        or "\n" in email_address
    ):
        raise MailboxInputError("请输入有效的完整公司邮箱地址。")
    local_part, domain = email_address.rsplit("@", 1)
    domains = _normalized_domains(allowed_domains)
    if not local_part or domain not in domains:
        raise MailboxInputError(f"只允许连接 @{domains[0]} 邮箱。")
    return email_address, domain


def _bounded_form_text(name: str, *, limit: int, required: bool = False) -> str:
    value = str(request.form.get(name) or "").strip()
    if required and not value:
        raise MailboxInputError("请填写完整后再继续。")
    if "\x00" in value or len(value) > limit:
        raise MailboxInputError("填写内容包含无效字符或过长，请检查后重试。")
    return value


def _mailbox_page_number(value: object, *, default: int = 1) -> int:
    """Parse a bounded one-based inbox page without accepting loose cursors."""

    raw = str(value or "").strip()
    if not raw:
        return default
    try:
        page_number = int(raw)
    except (TypeError, ValueError) as exc:
        raise MailboxInputError("邮件页码无效，请从收件箱重新浏览。") from exc
    if not 1 <= page_number <= MAILBOX_MAX_PAGE_NUMBER:
        raise MailboxInputError("邮件页码超出安全范围，请从收件箱重新浏览。")
    return page_number


def _safe_reply_recipient(value: object) -> str:
    address = str(value or "").strip()
    if (
        not address
        or len(address) > 320
        or address.count("@") != 1
        or any(char.isspace() for char in address)
        or "\r" in address
        or "\n" in address
    ):
        raise MailboxInputError("原邮件发件地址无效，不能自动建立回复。")
    return address


def _safe_reply_subject(value: object) -> str:
    subject = str(value or "").strip() or "Re: 邮件回复"
    if "\x00" in subject or "\r" in subject or "\n" in subject or len(subject) > 500:
        raise MailboxInputError("邮件主题不符合安全要求。")
    return subject


def _safe_outbound_subject(value: object) -> str:
    """Validate a user-authored subject without inventing a reply prefix."""

    subject = str(value or "").strip()
    if "\x00" in subject or "\r" in subject or "\n" in subject or len(subject) > 500:
        raise MailboxInputError("邮件主题不符合安全要求。")
    return subject


def _recipient_addresses(value: object, *, field_name: str, required: bool = False) -> tuple[str, ...]:
    """Accept a small explicit address list while rejecting display-name/header syntax."""

    raw = str(value or "").strip()
    if not raw:
        if required:
            raise MailboxInputError(f"请至少填写一个{field_name}。")
        return ()
    if len(raw) > 8_000 or "\x00" in raw or "\r" in raw:
        raise MailboxInputError(f"{field_name}格式不符合安全要求。")
    parts = [part.strip() for part in raw.replace(";", ",").replace("\n", ",").split(",")]
    if not parts or any(not part for part in parts):
        raise MailboxInputError(f"{field_name}请用英文逗号分隔。")
    parsed = getaddresses(parts)
    if len(parsed) != len(parts) or any(name.strip() for name, _address in parsed):
        raise MailboxInputError(f"{field_name}请填写纯邮箱地址，不要包含姓名或尖括号。")
    addresses: list[str] = []
    seen: set[str] = set()
    for _name, address in parsed:
        normalized = _safe_reply_recipient(address)
        folded = normalized.casefold()
        if folded not in seen:
            seen.add(folded)
            addresses.append(normalized)
    if required and not addresses:
        raise MailboxInputError(f"请至少填写一个{field_name}。")
    if len(addresses) > MAILBOX_MAX_RECIPIENTS:
        raise MailboxInputError(f"单封邮件最多允许 {MAILBOX_MAX_RECIPIENTS} 个收件人与抄送地址。")
    return tuple(addresses)


def _combined_recipients(to_addresses: tuple[str, ...], cc_addresses: tuple[str, ...]) -> None:
    if len({address.casefold() for address in (*to_addresses, *cc_addresses)}) > MAILBOX_MAX_RECIPIENTS:
        raise MailboxInputError(f"单封邮件最多允许 {MAILBOX_MAX_RECIPIENTS} 个收件人与抄送地址。")


def _default_reply_subject(value: object) -> str:
    subject = _safe_reply_subject(value)
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def _load_credentials(store: MailboxStore, owner_user_id: int) -> MailboxCredentials:
    credentials = store.load_credentials(owner_user_id)
    if credentials is None:
        try:
            store.record_sync_failure(
                owner_user_id,
                error_code="credentials_missing",
                auth_failed=True,
            )
        except MailboxStoreError:
            pass
        raise CredentialIntegrityError("missing mailbox credentials")
    return credentials


def _selected_folder() -> str:
    value = getattr(g, "mailbox_folder", None) or request.args.get("folder") or request.form.get("folder") or DEFAULT_FOLDER
    actual = value.removeprefix(STAR_PREFIX) if value.startswith(STAR_PREFIX) else value
    if value != STARRED:
        try:
            validate_wire_folder(actual)
        except ValueError as exc:
            abort(400, description="邮箱文件夹无效。")
    return value


def _folder_directory(deps, credentials):
    cached = getattr(g, "mailbox_directory", None)
    if cached is not None:
        return cached
    _, domain = _email_and_domain(credentials.account_email, deps.allowed_domains)
    gateway = deps.gateway_factory(domain)
    folders = gateway.list_folders(credentials.account_email, credentials.authorization_code) if hasattr(gateway, "list_folders") else (MailFolder(DEFAULT_FOLDER, "收件箱", "inbox"),)
    g.mailbox_directory = folders
    return folders


def _folder_gateway(deps, credentials, folder):
    _, domain = _email_and_domain(credentials.account_email, deps.allowed_domains)
    gateway = deps.gateway_factory(domain)
    if folder == DEFAULT_FOLDER:
        return gateway
    actual = folder.removeprefix(STAR_PREFIX)
    if not any(f.name == actual and f.selectable for f in _folder_directory(deps, credentials)):
        raise MailboxRecordNotFoundError("邮箱文件夹不存在。")
    return gateway.for_folder(actual, flagged_only=folder.startswith(STAR_PREFIX))


def _sync_mailbox(
    deps: MailboxRouteDeps,
    store: MailboxStore,
    owner_user_id: int,
    credentials: MailboxCredentials,
    *,
    page_number: int = 1,
    before_uid: int | None = None,
    reset_history: bool = True,
    folder: str = DEFAULT_FOLDER,
):
    _email, domain = _email_and_domain(credentials.account_email, deps.allowed_domains)
    expected_account = credentials.account_email
    store.record_sync_started(
        owner_user_id,
        expected_account_email=expected_account,
    )
    try:
        result = _folder_gateway(deps, credentials, folder).sync_recent(
            credentials.account_email,
            credentials.authorization_code,
            limit=max(1, int(deps.recent_limit)),
            before_uid=before_uid,
        )
        cached_at = datetime.now(timezone.utc)
        summaries = tuple(
            MessageSummary(
                owner_user_id=owner_user_id,
                folder=folder,
                uid_validity=result.uid_validity,
                remote_uid=item.uid,
                message_id=item.message_id,
                subject=item.subject,
                sender_name=item.sender.display_name,
                sender_address=item.sender.address,
                received_at=item.received_at,
                is_unread=item.is_unread,
                has_attachments=item.has_attachments,
                size_bytes=item.size_bytes,
                cached_at=cached_at,
            )
            for item in result.messages
        )
        page = store.replace_message_page(
            owner_user_id,
            folder=folder,
            page_number=page_number,
            uid_validity=result.uid_validity,
            requested_before_uid=before_uid,
            next_before_uid=result.next_before_uid,
            summaries=summaries,
            expected_account_email=expected_account,
            reset_history=reset_history,
        )
        store.record_sync_success(
            owner_user_id,
            unread_count=result.unread_count if folder == DEFAULT_FOLDER else store.get_connection(owner_user_id).unread_count,
            expected_account_email=expected_account,
        )
        return page
    except Exception as exc:
        code = _error_code(exc)
        try:
            store.record_sync_failure(
                owner_user_id,
                error_code=code,
                auth_failed=isinstance(exc, (MailboxAuthenticationError, CredentialIntegrityError)),
                expected_account_email=expected_account,
            )
        except (MailboxStoreError, MailboxConnectionChangedError):
            pass
        raise


def build_workbench_mailbox_summary(
    deps: MailboxRouteDeps,
    owner_user_id: int,
) -> dict[str, object]:
    """Return cached owner-only data for the main workbench; never use network."""

    configuration_error = _configuration_error(deps)
    summary: dict[str, object] = {
        "enabled": bool(deps.enabled),
        "available": not configuration_error,
        "configured": False,
        "email_address": "",
        "unread_count": 0,
        "status": "disabled" if configuration_error else "disconnected",
        "last_synced_at": None,
    }
    if configuration_error:
        return summary
    try:
        connection = _store(deps).get_connection(owner_user_id)
    except Exception:
        summary["available"] = False
        summary["status"] = "error"
        return summary
    if connection is None:
        return summary
    view = _connection_view(connection)
    summary.update(
        {
            "configured": True,
            "email_address": view["email_address"],
            "unread_count": view["unread_count"],
            "status": view["status"],
            "last_synced_at": view["last_synced_at"],
        }
    )
    return summary


def register_mailbox_routes(app: Flask, deps: MailboxRouteDeps) -> None:
    """Register the personal-mailbox endpoints on the portal app."""

    @app.context_processor
    def mailbox_navigation():
        if not request.endpoint or "mailbox" not in request.endpoint:
            return {}
        try:
            owner = _current_owner_id(deps)
            store = _store(deps)
            connection = store.get_connection(owner)
            if connection is None:
                return {}
            folder = _selected_folder()
            try:
                folders = _folder_directory(deps, _load_credentials(store, owner))
                error = ""
            except Exception:
                folders = (MailFolder(DEFAULT_FOLDER, "收件箱", "inbox"),)
                error = "文件夹列表暂时不可用，请刷新重试。"
            selected = next((f for f in folders if f.name == folder), None)
            role = selected.role if selected else "folder"
            label = selected.label if selected else "邮箱"
            if folder.startswith(STARRED):
                role, label = "starred", "星标邮件"
                actual = next((f for f in folders if f.name == folder.removeprefix(STAR_PREFIX)), None)
                if actual:
                    label = "星标 · " + actual.label
            if folder.startswith("@local-"):
                role = folder.removeprefix("@local-")
                label = "草稿箱" if role == "drafts" else "已发送"
            if request.endpoint in ("account_mailbox_draft", "compose_account_mailbox"):
                role = "drafts"
            navigation = []
            for f in folders:
                endpoint = {"drafts":"account_mailbox_drafts", "sent":"account_mailbox_sent"}.get(f.role)
                href = url_for(endpoint) if endpoint else url_for("account_mailbox", folder=f.name)
                navigation.append(dict(label=f.label, icon=f.icon, href=href, active=(f.role == role if role in ("drafts", "sent") else f.name == folder), selectable=f.selectable, depth=f.depth, count=connection.unread_count if f.role == "inbox" else f.unread_count))
            navigation.insert(1, dict(label="星标邮件", icon="star", href=url_for("account_mailbox", folder=STARRED), active=role == "starred", selectable=True, depth=0, count=None))
            for missing_role, missing_label in (("sent","已发送"),("drafts","草稿箱")):
                if not any(f.role == missing_role for f in folders):
                    navigation.append(dict(label=missing_label, icon="file-pen-line" if missing_role == "drafts" else "send", href=url_for("account_mailbox_"+missing_role), active=role==missing_role, selectable=True, depth=0, count=None))
            local = []
            if role in ("drafts", "sent"):
                states = (SendState.SENT,) if role == "sent" else (SendState.DRAFT, SendState.SEND_UNKNOWN, SendState.SENDING)
                local = [_draft_view(d) for d in store.list_reply_drafts(owner, states=states, limit=100)]
            return dict(starred_sources=[dict(label=f.label, href=url_for("account_mailbox", folder=STAR_PREFIX+f.name)) for f in folders if f.selectable], mail_folders=navigation, folder_error=error, selected_folder=folder, folder_label=label, folder_role=role, local_drafts=local, draft_counts=_draft_counts(store,owner))
        except Exception:
            return dict(mail_folders=[], folder_error="文件夹列表暂时不可用。", selected_folder=DEFAULT_FOLDER, folder_label="收件箱", local_drafts=[])

    def _starred_messages(store, owner, credentials, refresh=False):
        items = []
        for f in _folder_directory(deps, credentials):
            if not f.selectable:
                continue
            key = STAR_PREFIX + f.name
            page = store.get_message_page(owner, folder=key, page_number=1)
            if refresh or page is None:
                page = _sync_mailbox(deps, store, owner, credentials, folder=key)
            items.extend(_summary_view(m) for m in page.messages)
        return sorted(items, key=lambda m: m["received_at"] or 0, reverse=True)

    def account_mailbox():
        _require_secure_transport()
        try:
            inbox_page_number = _mailbox_page_number(request.args.get("page"))
        except MailboxInputError:
            abort(404)
        folder = _selected_folder()
        configuration_error = _configuration_error(deps)
        connection_view: dict[str, object] | None = None
        message_views: list[dict[str, object]] = []
        inbox_page: dict[str, object] | None = None
        page_missing = False
        can_go_previous = False
        draft_counts = {"draft": 0, "sent": 0, "uncertain": 0}
        if not configuration_error:
            try:
                owner_user_id = _current_owner_id(deps)
                store = _store(deps)
                connection = store.get_connection(owner_user_id)
                if connection is not None:
                    connection_view = _connection_view(connection)
                    draft_counts = _draft_counts(store, owner_user_id)
                    cached_page = store.get_message_page(
                        owner_user_id,
                        folder=folder,
                        page_number=inbox_page_number,
                    )
                    if cached_page is None and folder != DEFAULT_FOLDER and folder != STARRED and inbox_page_number == 1:
                        cached_page = _sync_mailbox(deps, store, owner_user_id, _load_credentials(store, owner_user_id), folder=folder)
                    if cached_page is None:
                        page_missing = inbox_page_number > 1
                    else:
                        message_views = [
                            _summary_view(item) for item in cached_page.messages
                        ]
                        inbox_page = {
                            "number": cached_page.page_number,
                            "next_before_uid": cached_page.next_before_uid,
                            "cached_at": _timestamp(cached_page.cached_at),
                        }
                    if folder == STARRED:
                        message_views = _starred_messages(store, owner_user_id, _load_credentials(store, owner_user_id))
                        inbox_page = None
                    can_go_previous = (
                        inbox_page_number > 1
                        and store.get_message_page(
                            owner_user_id,
                            folder=folder,
                            page_number=inbox_page_number - 1,
                        )
                        is not None
                    )
            except Exception:
                configuration_error = "邮箱数据暂时不可用，请稍后重试。"
        domains = _normalized_domains(deps.allowed_domains)
        return _private_response(
            "account_mailbox.html",
            mailbox_enabled=bool(deps.enabled),
            mailbox_config_error=configuration_error,
            allowed_domain=" / ".join(domains) if domains else "公司域名",
            connection=connection_view,
            messages=message_views,
            inbox_page_number=inbox_page_number,
            inbox_page=inbox_page,
            page_missing=page_missing,
            can_go_previous=can_go_previous,
            draft_counts=draft_counts,
            csrf_token=_csrf_token(deps),
        )

    def connect_account_mailbox():
        _require_secure_transport()
        _require_post_size(MAILBOX_SMALL_FORM_MAX_BYTES)
        _require_csrf(deps)
        owner_user_id = _current_owner_id(deps)
        try:
            store = _store(deps)
            email_address, domain = _email_and_domain(
                request.form.get("email_address"), deps.allowed_domains
            )
            authorization_code = _bounded_form_text(
                "authorization_code", limit=1024, required=True
            )
            gateway = deps.gateway_factory(domain)
            gateway.probe_credentials(email_address, authorization_code)
            user = deps.current_user() or {}
            existing = store.get_connection(owner_user_id)
            store.configure_connection(
                owner_user_id=owner_user_id,
                account_email=email_address,
                display_name=str(user.get("display_name") or user.get("username") or "")[:120],
            )
            try:
                store.store_credentials(
                    owner_user_id,
                    MailboxCredentials(
                        account_email=email_address,
                        authorization_code=authorization_code,
                    ),
                )
            except Exception:
                if existing is None:
                    try:
                        store.delete_connection(
                            owner_user_id,
                            expected_account_email=email_address,
                        )
                    except MailboxStoreError:
                        pass
                raise
            credentials = MailboxCredentials(
                account_email=email_address,
                authorization_code=authorization_code,
            )
            try:
                _sync_mailbox(deps, store, owner_user_id, credentials)
            except Exception as sync_exc:
                flash(f"邮箱已连接，但首次同步没有完成：{_error_message(_error_code(sync_exc))}")
            else:
                flash("个人263邮箱已连接，并已同步最近邮件。")
        except MailboxInputError as exc:
            flash(str(exc))
        except CredentialKeyError:
            flash("个人邮箱安全配置尚未完成，请联系管理员。")
        except MailboxUnresolvedSendError:
            flash("当前邮箱存在发送中或发送结果不确定的邮件。请先到263“已发送”中人工核对，系统未切换邮箱或清除记录。")
        except Exception as exc:
            flash(f"邮箱连接失败：{_error_message(_error_code(exc))}")
        return redirect(url_for("account_mailbox"))

    def refresh_account_mailbox():
        _require_secure_transport()
        _require_post_size(MAILBOX_SMALL_FORM_MAX_BYTES)
        _require_csrf(deps)
        folder = _selected_folder()
        owner_user_id = _current_owner_id(deps)
        try:
            store = _store(deps)
            credentials = _load_credentials(store, owner_user_id)
            _starred_messages(store, owner_user_id, credentials, refresh=True) if folder == STARRED else _sync_mailbox(deps, store, owner_user_id, credentials, folder=folder)
            flash("最近邮件已刷新。")
        except Exception as exc:
            flash(f"邮件刷新失败：{_error_message(_error_code(exc))}")
        return redirect(url_for("account_mailbox", **({"folder":folder} if folder != DEFAULT_FOLDER else {})))

    def load_account_mailbox_page():
        """Fetch exactly the next older page from the verified IMAP cursor chain."""

        _require_secure_transport()
        _require_post_size(MAILBOX_SMALL_FORM_MAX_BYTES)
        _require_csrf(deps)
        folder = _selected_folder()
        owner_user_id = _current_owner_id(deps)
        try:
            page_number = _mailbox_page_number(request.form.get("page_number"))
            if page_number <= 1:
                raise MailboxInputError("请刷新收件箱以重新获取最新邮件。")
            store = _store(deps)
            already_cached = store.get_message_page(
                owner_user_id,
                folder=folder,
                page_number=page_number,
            )
            if already_cached is not None:
                return redirect(url_for("account_mailbox", folder=folder, page=page_number))
            previous_page = store.get_message_page(
                owner_user_id,
                folder=folder,
                page_number=page_number - 1,
            )
            if previous_page is None:
                raise MailboxInputError("请从已加载的上一页继续浏览历史邮件。")
            if previous_page.next_before_uid is None:
                flash("已经是最早的邮件。")
                return redirect(url_for("account_mailbox", folder=folder, page=page_number - 1))
            credentials = _load_credentials(store, owner_user_id)
            _sync_mailbox(
                deps,
                store,
                owner_user_id,
                credentials,
                page_number=page_number,
                before_uid=previous_page.next_before_uid,
                reset_history=False,
                folder=folder,
            )
            flash(f"已加载第 {page_number} 页较早邮件。")
            return redirect(url_for("account_mailbox", folder=folder, page=page_number))
        except MailboxInputError as exc:
            flash(str(exc))
        except Exception as exc:
            flash(f"历史邮件加载失败：{_error_message(_error_code(exc))}")
        return redirect(url_for("account_mailbox", **({"folder":folder} if folder != DEFAULT_FOLDER else {})))

    def disconnect_account_mailbox():
        _require_secure_transport()
        _require_post_size(MAILBOX_SMALL_FORM_MAX_BYTES)
        _require_csrf(deps)
        owner_user_id = _current_owner_id(deps)
        if request.form.get("confirm_disconnect") != "1":
            flash("请先确认断开会清除本地授权信息、邮件摘要和草稿。")
            return redirect(url_for("account_mailbox"))
        try:
            store = _store(deps)
            if store.has_unresolved_sends(owner_user_id):
                flash("存在发送中或发送结果不确定的邮件。请先到263“已发送”中人工核对，当前不会断开或清除记录。")
                return redirect(url_for("account_mailbox"))
            deleted = store.delete_connection(owner_user_id)
            flash("个人邮箱已断开，本地授权信息、邮件摘要和草稿已清除。" if deleted else "当前没有已连接邮箱。")
        except MailboxUnresolvedSendError:
            flash("存在发送中或发送结果不确定的邮件。请先到263“已发送”中人工核对，当前不会断开或清除记录。")
        except Exception:
            flash("邮箱数据暂时无法清除，请稍后重试。")
        return redirect(url_for("account_mailbox"))

    def _fetch_owned_message(
        uid_validity: int,
        uid: int,
        attachment_index: int | None = None,
    ) -> tuple[MailboxStore, MailboxConnection, MailboxCredentials, MessageDetail | AttachmentDownload]:
        owner_user_id = _current_owner_id(deps)
        store = _store(deps)
        connection = store.get_connection(owner_user_id)
        if connection is None:
            raise MailboxRecordNotFoundError("mailbox connection missing")
        summary = store.get_message_summary(
            owner_user_id,
            folder=_selected_folder(),
            uid_validity=uid_validity,
            remote_uid=uid,
        )
        if summary is None:
            raise MailboxRecordNotFoundError("owned cached message missing")
        credentials = _load_credentials(store, owner_user_id)
        if (
            credentials.account_email.casefold()
            != connection.account_email.casefold()
        ):
            raise MailboxConnectionChangedError(
                "mailbox connection changed during message fetch"
            )
        _email, domain = _email_and_domain(credentials.account_email, deps.allowed_domains)
        try:
            gateway = _folder_gateway(deps, credentials, _selected_folder())
            fetch = gateway.fetch_message if attachment_index is None else gateway.fetch_attachment
            options = {} if attachment_index is None else {"attachment_index": attachment_index}
            message = fetch(
                credentials.account_email,
                credentials.authorization_code,
                uid=uid,
                expected_uid_validity=uid_validity,
                **options,
            )
        except MailboxAuthenticationError as exc:
            try:
                store.record_sync_failure(
                    owner_user_id,
                    error_code="auth_failed",
                    auth_failed=True,
                    expected_account_email=credentials.account_email,
                )
            except (MailboxStoreError, MailboxConnectionChangedError):
                pass
            raise exc
        current_connection = store.get_connection(owner_user_id)
        if (current_connection is None
            or current_connection.account_email.casefold() != connection.account_email.casefold()
            or _load_credentials(store, owner_user_id) != credentials):
            raise MailboxConnectionChangedError("mailbox changed during fetch")
        return store, connection, credentials, message

    def account_mailbox_message(uid_validity: int, uid: int):
        _require_secure_transport()
        try:
            inbox_page_number = _mailbox_page_number(request.args.get("page"))
        except MailboxInputError:
            abort(404)
        try:
            _store_result, connection, _credentials, message = _fetch_owned_message(
                uid_validity,
                uid,
            )
        except MailboxRecordNotFoundError:
            abort(404)
        except Exception as exc:
            flash(_error_message(_error_code(exc)))
            return redirect(url_for("account_mailbox", page=inbox_page_number, folder=_selected_folder()))
        owner_user_id = _current_owner_id(deps)
        cached_page = _store_result.get_message_page(
            owner_user_id, folder=_selected_folder(), page_number=inbox_page_number,
        )
        message_views = [_summary_view(item) for item in cached_page.messages] if cached_page else []
        inbox_page = {
            "number": cached_page.page_number,
            "next_before_uid": cached_page.next_before_uid,
        } if cached_page else None
        return _private_response(
            "account_mailbox_message.html",
            connection=_connection_view(connection),
            message=_message_view(message),
            messages=message_views,
            inbox_page=inbox_page,
            page_missing=cached_page is None,
            can_go_previous=inbox_page_number > 1,
            draft_counts=_draft_counts(_store_result, owner_user_id),
            csrf_token=_csrf_token(deps),
            ai_service_name=str(deps.ai_service_name() or "已配置的 AI 服务"),
            inbox_page_number=inbox_page_number,
        )

    def download_account_mailbox_attachment(uid_validity: int, uid: int, attachment_index: int):
        _require_secure_transport()
        _current_owner_id(deps)
        if not 0 <= attachment_index < MAX_ATTACHMENT_METADATA:
            abort(404)
        try:
            _, _, _, attachment = _fetch_owned_message(uid_validity, uid, attachment_index)
        except (MailboxRecordNotFoundError, MailboxNotFoundError):
            abort(404)
        except Exception as exc:
            abort(400, description=_error_message(_error_code(exc)))
        response = send_file(
            BytesIO(attachment.data), mimetype="application/octet-stream",
            as_attachment=True, download_name=attachment.filename,
            conditional=False, etag=False, max_age=0,
        )
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def generate_account_mailbox_draft(uid_validity: int, uid: int):
        _require_secure_transport()
        _require_post_size(MAILBOX_AI_FORM_MAX_BYTES)
        _require_csrf(deps)
        try:
            inbox_page_number = _mailbox_page_number(request.args.get("page"))
        except MailboxInputError:
            abort(404)
        if request.form.get("confirm_ai") != "1":
            flash("只有明确同意处理当前邮件后，才能生成 AI 回复草稿。")
            return redirect(
                url_for(
                    "account_mailbox_message",
                    uid_validity=uid_validity,
                    uid=uid,
                    page=inbox_page_number,
                    folder=_selected_folder(),
                )
        )
        try:
            store, _connection, credentials, message = _fetch_owned_message(
                uid_validity,
                uid,
            )
            if len(message.text) > MAILBOX_AI_BODY_MAX_CHARS:
                raise MailboxInputError("邮件正文过长，不能安全提交给 AI；请在263邮箱中人工处理。")
            recipient = _safe_reply_recipient(message.sender.address)
            requirements = _bounded_form_text("reply_requirements", limit=2_000)
            preferred_language = _bounded_form_text("preferred_language", limit=40)
            tone = _bounded_form_text("tone", limit=120)
            generated = deps.generate_reply(message, requirements, preferred_language, tone)
            subject = _safe_reply_subject(generated.subject or _default_reply_subject(message.subject))
            body_text = str(generated.body_text or "").strip()
            if (
                not body_text
                or "\x00" in body_text
                or len(body_text) > MAILBOX_DRAFT_BODY_MAX_CHARS
            ):
                raise MailboxInputError("AI 回复草稿为空或过长，未保存草稿。")
            draft = store.create_reply_draft(
                owner_user_id=_current_owner_id(deps),
                expected_account_email=credentials.account_email,
                source_folder=_selected_folder(),
                source_uid_validity=uid_validity,
                source_uid=uid,
                source_message_id=message.message_id,
                subject=subject,
                to_addresses=(recipient,),
                cc_addresses=(),
                body_text=body_text,
                ai_provider=str(generated.provider or "")[:80],
                ai_model=str(generated.model or "")[:120],
            )
            flash("回复草稿已生成，请检查后再发送。")
            return redirect(url_for("account_mailbox_draft", draft_id=draft.draft_id))
        except MailboxInputError as exc:
            flash(str(exc))
        except MailboxRecordNotFoundError:
            abort(404)
        except Exception as exc:
            flash(f"回复草稿生成失败：{_error_message(_error_code(exc))}")
        return redirect(
            url_for(
                "account_mailbox_message",
                uid_validity=uid_validity,
                uid=uid,
                page=inbox_page_number,
                    folder=_selected_folder(),
            )
        )

    def compose_account_mailbox():
        """Render a blank, owner-scoped compose form; it does not contact SMTP."""

        _require_secure_transport()
        owner_user_id = _current_owner_id(deps)
        try:
            store = _store(deps)
            connection = store.get_connection(owner_user_id)
        except Exception:
            abort(404)
        if connection is None:
            return redirect(url_for("account_mailbox"))
        return _private_response(
            "account_mailbox_compose.html",
            connection=_connection_view(connection),
            csrf_token=_csrf_token(deps),
        )

    def create_account_mailbox_compose_draft():
        _require_secure_transport()
        _require_post_size(MAILBOX_SEND_FORM_MAX_BYTES)
        _require_csrf(deps)
        owner_user_id = _current_owner_id(deps)
        try:
            store = _store(deps)
            connection = store.get_connection(owner_user_id)
            if connection is None:
                abort(404)
            credentials = _load_credentials(store, owner_user_id)
            to_addresses = _recipient_addresses(
                request.form.get("to_addresses"),
                field_name="收件人",
                required=True,
            )
            cc_addresses = _recipient_addresses(
                request.form.get("cc_addresses"),
                field_name="抄送",
            )
            _combined_recipients(to_addresses, cc_addresses)
            subject = _safe_outbound_subject(request.form.get("subject"))
            body_text = _bounded_form_text(
                "body_text", limit=MAILBOX_DRAFT_BODY_MAX_CHARS, required=True
            )
            draft = store.create_reply_draft(
                owner_user_id=owner_user_id,
                expected_account_email=credentials.account_email,
                source_folder=MAILBOX_COMPOSE_FOLDER,
                source_uid_validity=MAILBOX_COMPOSE_UID_VALIDITY,
                source_uid=MAILBOX_COMPOSE_UID,
                source_message_id="",
                subject=subject,
                to_addresses=to_addresses,
                cc_addresses=cc_addresses,
                body_text=body_text,
                ai_provider="",
                ai_model="",
            )
            flash("邮件草稿已保存，请再次核对后发送。")
            return redirect(url_for("account_mailbox_draft", draft_id=draft.draft_id))
        except MailboxInputError as exc:
            flash(str(exc))
        except Exception as exc:
            flash(f"保存邮件草稿失败：{_error_message(_error_code(exc))}")
        return redirect(url_for("compose_account_mailbox"))

    def _special_folder(role):
        _require_secure_transport()
        store = _store(deps)
        owner = _current_owner_id(deps)
        if store.get_connection(owner) is None:
            return redirect(url_for("account_mailbox"))
        try:
            folders = _folder_directory(deps, _load_credentials(store, owner))
            selected = next((f for f in folders if f.role == role and f.selectable), None)
            if selected:
                g.mailbox_folder = selected.name
                return account_mailbox()
        except Exception:
            flash("服务器文件夹暂时不可用，仍可查看工作台记录。")
        g.mailbox_folder = "@local-" + role
        return _private_response("account_mailbox_message.html", connection=_connection_view(store.get_connection(owner)), messages=[], inbox_page=None, inbox_page_number=1, page_missing=False, can_go_previous=False, csrf_token=_csrf_token(deps))

    def account_mailbox_drafts():
        return _special_folder("drafts")

    def account_mailbox_sent():
        return _special_folder("sent")

    def account_mailbox_draft(draft_id: str):
        _require_secure_transport()
        owner_user_id = _current_owner_id(deps)
        try:
            store = _store(deps)
            connection = store.get_connection(owner_user_id)
            draft = store.get_reply_draft(owner_user_id, draft_id)
        except Exception:
            abort(404)
        if connection is None or draft is None:
            abort(404)
        return _private_response(
            "account_mailbox_draft.html",
            connection=_connection_view(connection),
            draft=_draft_view(draft),
            csrf_token=_csrf_token(deps),
        )

    def send_account_mailbox_draft(draft_id: str):
        _require_secure_transport()
        _require_post_size(MAILBOX_SEND_FORM_MAX_BYTES)
        _require_csrf(deps)
        owner_user_id = _current_owner_id(deps)
        if request.form.get("confirm_send") != "1":
            flash("请先确认已经核对收件人、主题和正文。")
            return redirect(url_for("account_mailbox_draft", draft_id=draft_id))
        claimed = False
        credentials: MailboxCredentials | None = None
        try:
            store = _store(deps)
            connection = store.get_connection(owner_user_id)
            draft = store.get_reply_draft(owner_user_id, draft_id)
            if connection is None or draft is None:
                abort(404)
            if draft.send_state is not SendState.DRAFT:
                raise DraftTransitionError(draft.send_state, SendState.SENDING)
            subject = _safe_outbound_subject(request.form.get("subject"))
            body_text = _bounded_form_text(
                "body_text", limit=MAILBOX_DRAFT_BODY_MAX_CHARS, required=True
            )
            if draft.source_folder == MAILBOX_COMPOSE_FOLDER:
                to_addresses = _recipient_addresses(
                    request.form.get("to_addresses"),
                    field_name="收件人",
                    required=True,
                )
                cc_addresses = _recipient_addresses(
                    request.form.get("cc_addresses"),
                    field_name="抄送",
                )
                _combined_recipients(to_addresses, cc_addresses)
            else:
                to_addresses = draft.to_addresses
                cc_addresses = draft.cc_addresses
            try:
                expected_revision = int(request.form.get("revision") or 0)
            except (TypeError, ValueError) as exc:
                raise DraftRevisionConflictError("草稿版本无效，请刷新后重试。") from exc
            updated = store.update_reply_draft(
                owner_user_id,
                draft_id,
                subject=subject,
                to_addresses=to_addresses,
                cc_addresses=cc_addresses,
                body_text=body_text,
                expected_revision=expected_revision,
            )
            credentials = _load_credentials(store, owner_user_id)
            _email, domain = _email_and_domain(credentials.account_email, deps.allowed_domains)
            gateway = deps.gateway_factory(domain)
            message_id = gateway.generate_message_id(
                credentials.account_email,
                idempotency_key=updated.idempotency_key,
            )
            claimed_draft = store.begin_send(
                owner_user_id,
                draft_id,
                expected_revision=updated.revision,
            )
            claimed = True
            result = gateway.send_reply(
                credentials.account_email,
                credentials.authorization_code,
                to=claimed_draft.to_addresses,
                cc=claimed_draft.cc_addresses,
                subject=claimed_draft.subject,
                body_text=claimed_draft.body_text,
                message_id=message_id,
                in_reply_to=claimed_draft.source_message_id,
                references=(claimed_draft.source_message_id,)
                if claimed_draft.source_message_id
                else (),
            )
            store.mark_sent(
                owner_user_id,
                draft_id,
                remote_message_id=result.message_id,
            )
            flash("邮件已通过你的263邮箱发送。")
        except DraftTransitionError:
            flash(_error_message("send_already_claimed"))
        except DraftRevisionConflictError:
            flash("草稿内容已变化，本次未发送。请刷新后重新核对。")
        except MailboxInputError as exc:
            flash(str(exc))
        except Exception as exc:
            if claimed:
                try:
                    store.mark_send_unknown(
                        owner_user_id,
                        draft_id,
                        error_code="send_result_unknown",
                    )
                except Exception:
                    pass
            if isinstance(exc, MailboxAuthenticationError):
                try:
                    if credentials is not None:
                        store.record_sync_failure(
                            owner_user_id,
                            error_code="auth_failed",
                            auth_failed=True,
                            expected_account_email=credentials.account_email,
                        )
                except Exception:
                    pass
            flash(
                _error_message("send_result_unknown")
                if claimed
                else f"邮件发送前检查失败：{_error_message(_error_code(exc))}"
            )
        return redirect(url_for("account_mailbox_draft", draft_id=draft_id))

    app.add_url_rule(
        "/account/mailbox",
        endpoint="account_mailbox",
        view_func=account_mailbox,
        methods=["GET"],
    )
    app.add_url_rule(
        "/account/mailbox/connect",
        endpoint="connect_account_mailbox",
        view_func=connect_account_mailbox,
        methods=["POST"],
    )
    app.add_url_rule(
        "/account/mailbox/refresh",
        endpoint="refresh_account_mailbox",
        view_func=refresh_account_mailbox,
        methods=["POST"],
    )
    app.add_url_rule(
        "/account/mailbox/page",
        endpoint="load_account_mailbox_page",
        view_func=load_account_mailbox_page,
        methods=["POST"],
    )
    app.add_url_rule(
        "/account/mailbox/disconnect",
        endpoint="disconnect_account_mailbox",
        view_func=disconnect_account_mailbox,
        methods=["POST"],
    )
    app.add_url_rule(
        "/account/mailbox/messages/<int:uid_validity>/<int:uid>",
        endpoint="account_mailbox_message",
        view_func=account_mailbox_message,
        methods=["GET"],
    )
    app.add_url_rule(
        "/account/mailbox/messages/<int:uid_validity>/<int:uid>/attachments/<int:attachment_index>/download",
        endpoint="download_account_mailbox_attachment",
        view_func=download_account_mailbox_attachment,
        methods=["GET"],
    )
    app.add_url_rule(
        "/account/mailbox/messages/<int:uid_validity>/<int:uid>/draft",
        endpoint="generate_account_mailbox_draft",
        view_func=generate_account_mailbox_draft,
        methods=["POST"],
    )
    app.add_url_rule(
        "/account/mailbox/compose",
        endpoint="compose_account_mailbox",
        view_func=compose_account_mailbox,
        methods=["GET"],
    )
    app.add_url_rule(
        "/account/mailbox/compose",
        endpoint="create_account_mailbox_compose_draft",
        view_func=create_account_mailbox_compose_draft,
        methods=["POST"],
    )
    app.add_url_rule(
        "/account/mailbox/drafts",
        endpoint="account_mailbox_drafts",
        view_func=account_mailbox_drafts,
        methods=["GET"],
    )
    app.add_url_rule(
        "/account/mailbox/sent",
        endpoint="account_mailbox_sent",
        view_func=account_mailbox_sent,
        methods=["GET"],
    )
    app.add_url_rule(
        "/account/mailbox/drafts/<draft_id>",
        endpoint="account_mailbox_draft",
        view_func=account_mailbox_draft,
        methods=["GET"],
    )
    app.add_url_rule(
        "/account/mailbox/drafts/<draft_id>/send",
        endpoint="send_account_mailbox_draft",
        view_func=send_account_mailbox_draft,
        methods=["POST"],
    )


__all__ = [
    "GeneratedMailboxReply",
    "MailboxRouteDeps",
    "build_workbench_mailbox_summary",
    "register_mailbox_routes",
]
