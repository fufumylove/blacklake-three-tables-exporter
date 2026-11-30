"""Durable hourly email digests for packaging-approval activity.

This module is deliberately independent from the DingTalk notification state.
Web workflows may enqueue one recipient-specific snapshot per source event; a
separate worker closes natural Asia/Shanghai hours and sends at most one email
to each portal user for that hour.

The channel is fail-closed and disabled by default.  Enqueueing never invokes
SMTP, and transport failures never alter the packaging workflow or DingTalk
records.  A pre-send SQLite claim plus deterministic Message-ID prevents a
worker restart from blindly repeating a possibly accepted message.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, Protocol
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from portal_tools.mailbox.outbound import (
    BackgroundMailboxSender,
    OutboundMailboxConfig,
    OutboundMailboxConfigurationError,
    check_background_mailbox_sender_readiness,
)
from portal_tools.mailbox.provider_263 import (
    Mailbox263Error,
    MailboxConnectionError,
    MailboxPartialSendError,
    MailboxSendError,
    MailboxSendUnknownError,
    MailboxValidationError,
)
from portal_tools.mailbox.store import mailbox_db_path
from portal_tools.packaging_approval.email_recipients import (
    PackagingEmailRecipientDirectory,
    PackagingEmailRecipientDirectoryConfig,
    PackagingEmailRecipientDirectoryError,
    PackagingEmailRecipientDirectoryNotReady,
)
from portal_tools.sqlite_readonly import (
    ImmutableSQLiteReadOnlyError,
    connect_immutable_read_only,
)


PACKAGING_EMAIL_DIGEST_SCHEMA_VERSION = 1
PACKAGING_EMAIL_DIGEST_TIMEZONE = "Asia/Shanghai"
PACKAGING_EMAIL_DIGEST_SUBJECT_PREFIX = "【包装设计稿·小时汇总】"
PACKAGING_EMAIL_DIGEST_BACKUP_ADDRESS = "it@orientgrow.com"

# These are the channel-specific event names accepted by the outbox.  Retained
# DingTalk events (daily reminder, all-approved and participant changes) are
# intentionally absent.  The caller must map only a ``changes_requested``
# decision into this channel; accepting generic ``decision_updated`` here could
# accidentally move the all-approved notification away from DingTalk.
PACKAGING_EMAIL_DIGEST_EVENT_LABELS: dict[str, str] = {
    "project_created": "新建确认流程",
    "version_uploaded": "上传新版本",
    "changes_requested": "提出修改",
    "decision_withdrawn": "撤回确认",
    "comment_added": "新增评论",
    "reply_added": "新增回复",
    "completed": "标记内部完成",
    "archived": "存档校样",
    "deleted": "删除校样",
}

_PROCESS_THREAD_LOCK = threading.Lock()
_MAX_RENDERED_EVENTS = 60
_BIDI_CONTROL_CHARACTERS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


class PackagingEmailDigestError(RuntimeError):
    """Base error for the independent hourly digest channel."""


class PackagingEmailDigestConfigurationError(PackagingEmailDigestError):
    """The digest environment or immutable configuration is invalid."""


class PackagingEmailDigestStateError(PackagingEmailDigestError):
    """The durable digest outbox cannot be used safely."""


class PackagingEmailDigestValidationError(PackagingEmailDigestError):
    """An event snapshot is not safe or complete enough to enqueue."""


class _Sender(Protocol):
    sender_user_id: int
    sender_email: str

    def message_id_for(self, idempotency_key: str) -> str: ...

    def send_plaintext(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        idempotency_key: str,
        message_id: str | None = None,
        bcc: Sequence[str] = (),
    ) -> object: ...


class _RecipientDirectory(Protocol):
    def ensure_ready(self, *, strict_read_only: bool = False) -> None: ...

    def recipient_address(self, owner_user_id: int) -> str | None: ...


class _ProjectStateProvider(Protocol):
    def ensure_ready(self, *, strict_read_only: bool = False) -> None: ...

    def project_states(
        self,
        recipient_user_id: int,
        project_ids: Sequence[int],
    ) -> Mapping[int, Mapping[str, object]]: ...


@dataclass(frozen=True, slots=True)
class PackagingEmailDigestConfig:
    enabled: bool
    database_path: Path
    lock_path: Path
    recipients: PackagingEmailRecipientDirectoryConfig
    outbound: OutboundMailboxConfig
    project_db_path: Path | None = None
    close_grace_seconds: float = 300.0
    max_attempts: int = 3
    max_digests_per_run: int = 100


@dataclass(frozen=True, slots=True)
class PackagingEmailDigestEvent:
    """Recipient-specific event snapshot written by a packaging workflow.

    ``source_event_key`` should identify the underlying packaging event, for
    example ``packaging-event:123``.  Together with ``recipient_user_id`` it is
    the durable deduplication key.  ``occurred_at`` is shown in the email, while
    the enqueue clock selects the natural-hour delivery window so a delayed
    write cannot reopen a window that has already been sent.
    """

    source_event_key: str
    recipient_user_id: int
    project_id: int
    project_title: str
    event_type: str
    occurred_at: float
    recipient_name: str = ""
    version_id: int | None = None
    version_label: str = ""
    actor_name: str = ""
    summary: str = ""
    detail_url: str = ""
    requires_action: bool = False
    action_text: str = ""
    current_state: str = ""


@dataclass(frozen=True, slots=True)
class PackagingEmailDigestEnqueueResult:
    enabled: bool
    accepted: bool = False
    duplicate: bool = False
    event_id: int = 0
    window_start: float = 0.0
    window_end: float = 0.0
    error_code: str = ""


@dataclass(frozen=True, slots=True)
class PackagingEmailDigestNotificationResult:
    """Bulk enqueue outcome for one notification and its recipient snapshot."""

    enabled: bool
    queued_recipient_count: int = 0
    duplicate_recipient_count: int = 0
    skipped_recipient_count: int = 0
    failed_recipient_count: int = 0
    error_code: str = ""

    def as_payload(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "queued": self.queued_recipient_count,
            "duplicate": self.duplicate_recipient_count,
            "skipped": self.skipped_recipient_count,
            "failed": self.failed_recipient_count,
            "error_code": self.error_code,
        }


@dataclass(slots=True)
class PackagingEmailDigestRunResult:
    enabled: bool
    ready: bool = False
    queued_events: int = 0
    due_groups: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    uncertain: int = 0
    busy: int = 0
    recovered_unknown: int = 0
    retried: int = 0
    exhausted_failures: int = 0
    unresolved_unknown: int = 0
    error_code: str = ""

    def as_payload(self) -> dict[str, object]:
        return {
            "email_digest_enabled": self.enabled,
            "email_digest_ready": self.ready,
            "email_digest_queued_events": self.queued_events,
            "email_digest_due_groups": self.due_groups,
            "email_digest_sent": self.sent,
            "email_digest_skipped": self.skipped,
            "email_digest_failed": self.failed,
            "email_digest_uncertain": self.uncertain,
            "email_digest_busy": self.busy,
            "email_digest_recovered_unknown": self.recovered_unknown,
            "email_digest_retried": self.retried,
            "email_digest_exhausted_failures": self.exhausted_failures,
            "email_digest_unresolved_unknown": self.unresolved_unknown,
            "email_digest_error_code": self.error_code,
        }


def default_packaging_email_digest_config() -> PackagingEmailDigestConfig:
    """Build a disabled-by-default channel config without importing Flask."""

    from portal_settings import (
        MAILBOX_ALLOWED_DOMAINS,
        MAILBOX_CREDENTIAL_KEY,
        MAILBOX_ENABLED,
        MAILBOX_IMAP_HOST,
        MAILBOX_IMAP_PORT,
        MAILBOX_MAX_MESSAGE_BYTES,
        MAILBOX_SMTP_HOST,
        MAILBOX_SMTP_PORT,
        MAILBOX_TIMEOUT_SECONDS,
        PACKAGING_EMAIL_SENDER_USER_ID,
        PORTAL_RUNTIME_DIR,
    )

    enabled = _strict_env_flag(
        "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED",
        default=False,
    )
    project_root = Path(__file__).resolve().parents[2]
    runtime_dir = (
        Path(PORTAL_RUNTIME_DIR).expanduser()
        if PORTAL_RUNTIME_DIR
        else project_root / ".runtime"
    )
    database_path = runtime_dir / "packaging_approval" / "email_hourly_digests.db"
    return PackagingEmailDigestConfig(
        enabled=enabled,
        database_path=database_path,
        lock_path=database_path.with_suffix(".lock"),
        recipients=PackagingEmailRecipientDirectoryConfig(
            directory_path=runtime_dir / "packaging_approval" / "email_recipients.db",
            auth_db_path=runtime_dir / "auth" / "users.db",
        ),
        outbound=OutboundMailboxConfig(
            db_path=mailbox_db_path(runtime_dir),
            mailbox_enabled=bool(MAILBOX_ENABLED),
            credential_key=MAILBOX_CREDENTIAL_KEY,
            allowed_domains=tuple(MAILBOX_ALLOWED_DOMAINS),
            imap_host=MAILBOX_IMAP_HOST,
            imap_port=MAILBOX_IMAP_PORT,
            smtp_host=MAILBOX_SMTP_HOST,
            smtp_port=MAILBOX_SMTP_PORT,
            timeout_seconds=MAILBOX_TIMEOUT_SECONDS,
            max_message_bytes=MAILBOX_MAX_MESSAGE_BYTES,
            sender_user_id=PACKAGING_EMAIL_SENDER_USER_ID,
        ),
        project_db_path=runtime_dir / "packaging_approval" / "packaging_approval.db",
    )


class PackagingProjectStateReader:
    """Read authoritative packaging project/version state without migrations."""

    def __init__(self, database_path: Path) -> None:
        self._database_path = Path(database_path)

    def ensure_ready(self, *, strict_read_only: bool = False) -> None:
        with _connect_project_state_read_only(
            self._database_path,
            strict_read_only=strict_read_only,
        ) as connection:
            project_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(packaging_projects)").fetchall()
            }
            version_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(packaging_versions)").fetchall()
            }
            participant_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(packaging_participants)").fetchall()
            }
            decision_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(packaging_decisions)").fetchall()
            }
        if not {
            "id",
            "title",
            "status",
            "archived_at",
            "deleted_at",
            "current_version_id",
            "created_by_user_id",
        }.issubset(project_columns) or not {
            "id",
            "version_label",
            "uploaded_by_user_id",
        }.issubset(version_columns):
            raise PackagingEmailDigestStateError("包装设计稿主库结构不受支持")
        if not {"project_id", "role_key", "user_id"}.issubset(participant_columns):
            raise PackagingEmailDigestStateError("包装设计稿审核人结构不受支持")
        if not {"project_id", "version_id", "role_key", "decision"}.issubset(
            decision_columns
        ):
            raise PackagingEmailDigestStateError("包装设计稿审核结果结构不受支持")

    def project_states(
        self,
        recipient_user_id: int,
        project_ids: Sequence[int],
    ) -> Mapping[int, Mapping[str, object]]:
        normalized_recipient_user_id = _positive_int(recipient_user_id, label="收件人")
        normalized = sorted({int(project_id) for project_id in project_ids if int(project_id) > 0})
        if not normalized:
            return {}
        placeholders = ",".join("?" for _ in normalized)
        with _connect_project_state_read_only(self._database_path) as connection:
            rows = connection.execute(
                f"""
                SELECT p.id, p.title, p.status, p.archived_at, p.deleted_at,
                       p.current_version_id, p.created_by_user_id,
                       v.version_label, v.uploaded_by_user_id
                FROM packaging_projects p
                LEFT JOIN packaging_versions v ON v.id = p.current_version_id
                WHERE p.id IN ({placeholders})
                """,
                normalized,
            ).fetchall()
            participant_rows = connection.execute(
                f"""
                SELECT project_id, role_key
                FROM packaging_participants
                WHERE user_id = ? AND project_id IN ({placeholders})
                """,
                (normalized_recipient_user_id, *normalized),
            ).fetchall()
            decision_rows = connection.execute(
                f"""
                SELECT d.project_id, d.role_key, d.decision
                FROM packaging_decisions d
                JOIN packaging_projects p
                  ON p.id = d.project_id AND p.current_version_id = d.version_id
                WHERE d.project_id IN ({placeholders})
                """,
                normalized,
            ).fetchall()
        participant_roles: dict[int, set[str]] = {}
        for participant in participant_rows:
            participant_roles.setdefault(int(participant["project_id"]), set()).add(
                str(participant["role_key"] or "").strip()
            )
        decided_roles: dict[int, set[str]] = {}
        for decision in decision_rows:
            decided_roles.setdefault(int(decision["project_id"]), set()).add(
                str(decision["role_key"] or "").strip()
            )
        return {
            int(row["id"]): {
                "project_id": int(row["id"]),
                "project_title": str(row["title"] or ""),
                "status": str(row["status"] or ""),
                "archived_at": row["archived_at"],
                "deleted_at": row["deleted_at"],
                "version_id": int(row["current_version_id"] or 0) or None,
                "version_label": str(row["version_label"] or ""),
                "current_state": _authoritative_project_state_label(row),
                "recipient_active": bool(
                    participant_roles.get(int(row["id"]))
                    or int(row["created_by_user_id"] or 0) == normalized_recipient_user_id
                    or int(row["uploaded_by_user_id"] or 0) == normalized_recipient_user_id
                ),
                "recipient_is_design_owner": bool(
                    int(row["created_by_user_id"] or 0) == normalized_recipient_user_id
                    or int(row["uploaded_by_user_id"] or 0) == normalized_recipient_user_id
                ),
                "recipient_pending_review": bool(
                    participant_roles.get(int(row["id"]), set())
                    - decided_roles.get(int(row["id"]), set())
                ),
            }
            for row in rows
        }


def enqueue_packaging_email_digest_notification(
    *,
    event_key: str,
    project: Mapping[str, object],
    version: Mapping[str, object] | None,
    actor: Mapping[str, object] | str,
    detail_url: str,
    note: str,
    extra_fields: Sequence[tuple[str, object]] | Mapping[str, object] | None,
    contacts: Sequence[Mapping[str, object]],
    notification_variant: str = "",
    source_event_key: str = "",
    occurred_at: float | None = None,
    config: PackagingEmailDigestConfig | None = None,
    now: float | None = None,
) -> PackagingEmailDigestNotificationResult:
    """Snapshot recipients and enqueue one workflow notification for each.

    This adapter mirrors the data already assembled by the packaging
    notification gateway.  It deliberately accepts portal ``user_id`` values,
    not email addresses or DingTalk identifiers, so recipient resolution stays
    in the controlled email directory at send time.
    """

    if config is None:
        try:
            selected_config = default_packaging_email_digest_config()
        except PackagingEmailDigestConfigurationError:
            return PackagingEmailDigestNotificationResult(
                enabled=False,
                error_code="invalid_enabled_flag",
            )
    else:
        selected_config = config
    if not selected_config.enabled:
        return PackagingEmailDigestNotificationResult(enabled=False)

    event_type = _notification_event_type(event_key, notification_variant)
    if not event_type:
        return PackagingEmailDigestNotificationResult(
            enabled=True,
            error_code="event_not_routed_to_email",
        )
    try:
        project_id = _positive_int(project.get("id"), label="稿件")
        project_title = _plain(project.get("title"), limit=240)
        if not project_title:
            raise PackagingEmailDigestValidationError("缺少稿件名称")
        version_id = (
            _positive_int(version.get("id"), label="版本")
            if version and version.get("id") not in {None, ""}
            else None
        )
        version_label = _plain((version or {}).get("version_label"), limit=80)
        event_time = _safe_float(time.time() if occurred_at is None else occurred_at)
        packaging_email_digest_hour_bounds(event_time)
        normalized_fields = _normalize_extra_fields(extra_fields)
        summary = _notification_summary(note, normalized_fields)
        current_state = _notification_current_state(normalized_fields)
        actor_name = _notification_actor_name(actor)
        requires_action, action_text = _notification_action(event_type, version_label)
        base_source_key = _plain(source_event_key, limit=200)
        if not base_source_key:
            raise PackagingEmailDigestValidationError("缺少稳定的业务事件键")
    except (PackagingEmailDigestValidationError, TypeError, ValueError):
        return PackagingEmailDigestNotificationResult(
            enabled=True,
            error_code="invalid_notification",
        )

    skipped = 0
    seen_user_ids: set[int] = set()
    pending_events: list[dict[str, object]] = []
    for contact in contacts:
        try:
            user_id = _positive_int(contact.get("user_id"), label="收件人")
        except PackagingEmailDigestValidationError:
            skipped += 1
            continue
        if user_id in seen_user_ids:
            skipped += 1
            continue
        seen_user_ids.add(user_id)
        recipient_name = _plain(
            contact.get("display_name")
            or contact.get("username")
            or contact.get("dingtalk_mention_name"),
            limit=120,
        )
        try:
            pending_events.append(
                _normalize_event(
                    PackagingEmailDigestEvent(
                        source_event_key=base_source_key,
                        recipient_user_id=user_id,
                        recipient_name=recipient_name,
                        project_id=project_id,
                        project_title=project_title,
                        version_id=version_id,
                        version_label=version_label,
                        event_type=event_type,
                        actor_name=actor_name,
                        summary=summary,
                        detail_url=detail_url,
                        requires_action=requires_action,
                        action_text=action_text,
                        current_state=current_state,
                        occurred_at=event_time,
                    )
                )
            )
        except PackagingEmailDigestValidationError:
            return PackagingEmailDigestNotificationResult(
                enabled=True,
                skipped_recipient_count=skipped,
                failed_recipient_count=len(pending_events) + 1,
                error_code="invalid_notification",
            )
    if not pending_events:
        return PackagingEmailDigestNotificationResult(
            enabled=True,
            skipped_recipient_count=skipped,
        )

    queued = 0
    duplicates = 0
    enqueue_clock = float(time.time() if now is None else now)
    try:
        _validate_config(selected_config)
        window_start, window_end = packaging_email_digest_hour_bounds(enqueue_clock)
        with _connect_database(selected_config.database_path) as connection:
            _ensure_schema(connection)
            try:
                connection.execute("BEGIN IMMEDIATE")
                for normalized_event in pending_events:
                    _event_id, duplicate, _actual_start, _actual_end = _insert_event_in_transaction(
                        connection,
                        event=normalized_event,
                        queued_at=enqueue_clock,
                        window_start=window_start,
                        window_end=window_end,
                    )
                    if duplicate:
                        duplicates += 1
                    else:
                        queued += 1
                connection.commit()
            except Exception:
                connection.rollback()
                raise
    except (PackagingEmailDigestConfigurationError, PackagingEmailDigestStateError, sqlite3.Error):
        return PackagingEmailDigestNotificationResult(
            enabled=True,
            skipped_recipient_count=skipped,
            failed_recipient_count=len(pending_events),
            error_code="digest_enqueue_failed",
        )
    except Exception:
        return PackagingEmailDigestNotificationResult(
            enabled=True,
            skipped_recipient_count=skipped,
            failed_recipient_count=len(pending_events),
            error_code="digest_enqueue_failed",
        )
    return PackagingEmailDigestNotificationResult(
        enabled=True,
        queued_recipient_count=queued,
        duplicate_recipient_count=duplicates,
        skipped_recipient_count=skipped,
    )


def packaging_email_digest_hour_bounds(timestamp: float) -> tuple[float, float]:
    """Return the enclosing natural Asia/Shanghai hour as epoch seconds."""

    try:
        value = float(timestamp)
    except (TypeError, ValueError) as exc:
        raise PackagingEmailDigestValidationError("邮件汇总时间无效") from exc
    if not (0 < value < 32_503_680_000):
        raise PackagingEmailDigestValidationError("邮件汇总时间超出支持范围")
    try:
        timezone = ZoneInfo(PACKAGING_EMAIL_DIGEST_TIMEZONE)
    except ZoneInfoNotFoundError as exc:  # pragma: no cover - host configuration
        raise PackagingEmailDigestConfigurationError("缺少 Asia/Shanghai 时区数据") from exc
    local = datetime.fromtimestamp(value, timezone)
    start = local.replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=1)
    return start.timestamp(), end.timestamp()


def enqueue_packaging_email_digest_event(
    event: PackagingEmailDigestEvent,
    *,
    config: PackagingEmailDigestConfig | None = None,
    now: float | None = None,
) -> PackagingEmailDigestEnqueueResult:
    """Durably enqueue one event without resolving mailboxes or sending SMTP."""

    if config is None:
        try:
            selected_config = default_packaging_email_digest_config()
        except PackagingEmailDigestConfigurationError:
            return PackagingEmailDigestEnqueueResult(
                enabled=False,
                error_code="invalid_enabled_flag",
            )
    else:
        selected_config = config
    if not selected_config.enabled:
        return PackagingEmailDigestEnqueueResult(enabled=False)

    try:
        _validate_config(selected_config)
        normalized = _normalize_event(event)
        queued_at = float(time.time() if now is None else now)
        window_start, window_end = packaging_email_digest_hour_bounds(queued_at)
        with _connect_database(selected_config.database_path) as connection:
            _ensure_schema(connection)
            event_id, duplicate, window_start, window_end = _insert_event(
                connection,
                event=normalized,
                queued_at=queued_at,
                window_start=window_start,
                window_end=window_end,
            )
        return PackagingEmailDigestEnqueueResult(
            enabled=True,
            accepted=not duplicate,
            duplicate=duplicate,
            event_id=event_id,
            window_start=window_start,
            window_end=window_end,
        )
    except PackagingEmailDigestValidationError:
        return PackagingEmailDigestEnqueueResult(enabled=True, error_code="invalid_event")
    except PackagingEmailDigestConfigurationError:
        return PackagingEmailDigestEnqueueResult(enabled=True, error_code="invalid_config")
    except PackagingEmailDigestStateError:
        return PackagingEmailDigestEnqueueResult(enabled=True, error_code="digest_store_failed")
    except Exception:
        return PackagingEmailDigestEnqueueResult(enabled=True, error_code="digest_enqueue_failed")


def run_packaging_email_digests(
    *,
    now: float | None = None,
    config: PackagingEmailDigestConfig | None = None,
    sender_factory: Callable[[OutboundMailboxConfig], _Sender] = BackgroundMailboxSender,
    recipient_directory_factory: Callable[
        [PackagingEmailRecipientDirectoryConfig], _RecipientDirectory
    ] = PackagingEmailRecipientDirectory,
    project_state_provider_factory: Callable[
        [Path], _ProjectStateProvider
    ] = PackagingProjectStateReader,
) -> PackagingEmailDigestRunResult:
    """Send closed hourly groups, one recipient and one message per window."""

    if config is None:
        try:
            selected_config = default_packaging_email_digest_config()
        except PackagingEmailDigestConfigurationError:
            return PackagingEmailDigestRunResult(
                enabled=False,
                failed=1,
                error_code="invalid_enabled_flag",
            )
    else:
        selected_config = config
    result = PackagingEmailDigestRunResult(enabled=selected_config.enabled)
    if not selected_config.enabled:
        return result

    try:
        _validate_config(selected_config)
        current_time = float(time.time() if now is None else now)
        packaging_email_digest_hour_bounds(current_time)
    except PackagingEmailDigestValidationError:
        result.failed = 1
        result.error_code = "invalid_run_time"
        return result
    except PackagingEmailDigestConfigurationError:
        result.failed = 1
        result.error_code = "invalid_config"
        return result

    try:
        recipient_directory = recipient_directory_factory(selected_config.recipients)
        recipient_directory.ensure_ready()
    except PackagingEmailRecipientDirectoryNotReady:
        result.failed = 1
        result.error_code = "recipient_directory_not_ready"
        return result
    except PackagingEmailRecipientDirectoryError:
        result.failed = 1
        result.error_code = "recipient_directory_failed"
        return result
    except Exception:
        result.failed = 1
        result.error_code = "recipient_directory_initialization_failed"
        return result

    project_state_provider: _ProjectStateProvider | None = None
    if selected_config.project_db_path is not None:
        try:
            project_state_provider = project_state_provider_factory(
                Path(selected_config.project_db_path)
            )
            project_state_provider.ensure_ready()
        except PackagingEmailDigestStateError:
            result.failed = 1
            result.error_code = "project_state_not_ready"
            return result
        except Exception:
            result.failed = 1
            result.error_code = "project_state_initialization_failed"
            return result

    try:
        sender = sender_factory(selected_config.outbound)
    except OutboundMailboxConfigurationError:
        result.failed = 1
        result.error_code = "sender_not_ready"
        return result
    except Exception:
        result.failed = 1
        result.error_code = "sender_initialization_failed"
        return result
    result.ready = True

    cutoff = current_time - float(selected_config.close_grace_seconds)
    try:
        with _digest_process_lock(selected_config.lock_path) as acquired:
            if not acquired:
                result.busy = 1
                return result
            with _connect_database(selected_config.database_path) as connection:
                _ensure_schema(connection)
                result.recovered_unknown = _recover_interrupted_digests(
                    connection,
                    recovered_at=current_time,
                )
                if result.recovered_unknown:
                    result.uncertain += result.recovered_unknown
                    result.error_code = "worker_interrupted"
                result.queued_events = _queued_event_count(connection)
                retry_ids = _retryable_digest_ids(
                    connection,
                    cutoff=cutoff,
                    max_attempts=selected_config.max_attempts,
                    limit=selected_config.max_digests_per_run,
                )
                remaining = max(selected_config.max_digests_per_run - len(retry_ids), 0)
                new_groups = _due_event_groups(
                    connection,
                    cutoff=cutoff,
                    limit=remaining,
                )
                result.due_groups = len(retry_ids) + len(new_groups)

                for digest_id in retry_ids:
                    _retry_digest(
                        connection=connection,
                        digest_id=digest_id,
                        current_time=current_time,
                        sender=sender,
                        recipient_directory=recipient_directory,
                        project_state_provider=project_state_provider,
                        result=result,
                    )
                for recipient_user_id, window_start in new_groups:
                    _create_and_send_digest(
                        connection=connection,
                        recipient_user_id=recipient_user_id,
                        window_start=window_start,
                        current_time=current_time,
                        sender=sender,
                        recipient_directory=recipient_directory,
                        project_state_provider=project_state_provider,
                        result=result,
                    )
                (
                    result.exhausted_failures,
                    result.unresolved_unknown,
                ) = _unresolved_digest_counts(
                    connection,
                    max_attempts=selected_config.max_attempts,
                )
                if result.exhausted_failures:
                    result.error_code = result.error_code or "digest_retries_exhausted"
                if result.unresolved_unknown:
                    result.error_code = result.error_code or "unresolved_send_unknown"
    except PackagingEmailDigestStateError:
        result.failed += 1
        result.error_code = result.error_code or "digest_store_failed"
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "digest_worker_failed"
    return result


def _check_background_mailbox_sender_readiness_strict(
    config: OutboundMailboxConfig,
) -> str:
    """Run the sender preflight without allowing SQLite journal side effects."""

    return check_background_mailbox_sender_readiness(config, strict_read_only=True)


def check_packaging_email_digest_readiness(
    *,
    config: PackagingEmailDigestConfig | None = None,
    sender_readiness_checker: Callable[
        [OutboundMailboxConfig], object
    ] = _check_background_mailbox_sender_readiness_strict,
    recipient_directory_factory: Callable[
        [PackagingEmailRecipientDirectoryConfig], _RecipientDirectory
    ] = PackagingEmailRecipientDirectory,
    project_state_provider_factory: Callable[
        [Path], _ProjectStateProvider
    ] = PackagingProjectStateReader,
) -> PackagingEmailDigestRunResult:
    """Validate the hourly channel without creating state or contacting SMTP.

    The check deliberately runs even while the delivery flag is off.  That
    lets a release verify the recipient directory, sender connection and
    future outbox location before the user explicitly enables delivery.
    """

    if config is None:
        try:
            selected_config = default_packaging_email_digest_config()
        except PackagingEmailDigestConfigurationError:
            return PackagingEmailDigestRunResult(
                enabled=False,
                failed=1,
                error_code="invalid_enabled_flag",
            )
    else:
        selected_config = config
    result = PackagingEmailDigestRunResult(enabled=selected_config.enabled)
    try:
        _validate_config(selected_config)
        _check_state_path_without_creation(selected_config.database_path)
        _check_state_path_without_creation(selected_config.lock_path)
        _check_existing_digest_schema_without_writes(selected_config.database_path)
    except PackagingEmailDigestConfigurationError:
        result.failed = 1
        result.error_code = "invalid_config"
        return result
    except PackagingEmailDigestStateError:
        result.failed = 1
        result.error_code = "digest_store_not_ready"
        return result

    try:
        recipient_directory = recipient_directory_factory(selected_config.recipients)
        recipient_directory.ensure_ready(strict_read_only=True)
    except PackagingEmailRecipientDirectoryNotReady:
        result.failed = 1
        result.error_code = "recipient_directory_not_ready"
        return result
    except PackagingEmailRecipientDirectoryError:
        result.failed = 1
        result.error_code = "recipient_directory_failed"
        return result
    except Exception:
        result.failed = 1
        result.error_code = "recipient_directory_initialization_failed"
        return result

    if selected_config.project_db_path is not None:
        try:
            project_state_provider = project_state_provider_factory(
                Path(selected_config.project_db_path)
            )
            project_state_provider.ensure_ready(strict_read_only=True)
        except PackagingEmailDigestStateError:
            result.failed = 1
            result.error_code = "project_state_not_ready"
            return result
        except Exception:
            result.failed = 1
            result.error_code = "project_state_initialization_failed"
            return result

    try:
        sender_readiness_checker(selected_config.outbound)
    except OutboundMailboxConfigurationError:
        result.failed = 1
        result.error_code = "sender_not_ready"
        return result
    except Exception:
        result.failed = 1
        result.error_code = "sender_initialization_failed"
        return result
    result.ready = True
    return result


def render_packaging_email_digest(
    *,
    recipient_user_id: int,
    window_start: float,
    window_end: float,
    events: Sequence[Mapping[str, object]],
    project_states: Mapping[int, Mapping[str, object]] | None = None,
) -> tuple[str, str]:
    """Render the approved A+B hybrid plaintext template."""

    _positive_int(recipient_user_id, label="收件人")
    ordered = sorted(
        (dict(event) for event in events),
        key=lambda event: (
            _safe_float(event.get("occurred_at")),
            int(event.get("id") or 0),
        ),
    )
    if not ordered:
        raise PackagingEmailDigestValidationError("邮件汇总不能没有事件")
    local_window = _window_label(window_start, window_end)
    projects: dict[int, list[dict[str, object]]] = {}
    for event in ordered:
        project_id = _positive_int(event.get("project_id"), label="稿件 ID")
        projects.setdefault(project_id, []).append(event)

    authoritative_states = project_states or {}
    action_projects = [
        items
        for project_id, items in projects.items()
        if _project_requires_action(items, authoritative_states.get(project_id))
    ]
    information_projects = [
        items
        for project_id, items in projects.items()
        if not _project_requires_action(items, authoritative_states.get(project_id))
    ]
    subject_suffix = (
        f"{len(action_projects)}项待处理"
        if action_projects
        else "当前无需处理"
    )
    subject = (
        f"{PACKAGING_EMAIL_DIGEST_SUBJECT_PREFIX}{len(projects)}个稿件有更新，"
        f"{subject_suffix}｜{local_window}"
    )
    recipient_name = next(
        (
            _plain(event.get("recipient_name"), limit=120)
            for event in reversed(ordered)
            if _plain(event.get("recipient_name"), limit=120)
        ),
        "",
    )
    greeting = f"{recipient_name}，您好：" if recipient_name else "您好："
    lines = [
        greeting,
        "",
        f"{local_window} 共收到 {len(ordered)} 条包装设计稿更新，",
        "已合并为 1 封邮件。",
        "",
    ]
    if action_projects:
        lines.extend([f"需要您处理（{len(action_projects)}）", ""])
        for index, project_events in enumerate(action_projects, start=1):
            project_id = int(project_events[0]["project_id"])
            lines.extend(
                _render_project(
                    index,
                    project_events,
                    requires_action=True,
                    project_state=authoritative_states.get(project_id),
                )
            )
    if information_projects:
        lines.extend(["【仅供知悉】", ""])
        for index, project_events in enumerate(information_projects, start=1):
            project_id = int(project_events[0]["project_id"])
            lines.extend(
                _render_project(
                    index,
                    project_events,
                    requires_action=False,
                    project_state=authoritative_states.get(project_id),
                )
            )
    lines.extend(
        [
            "请以邮件中的当前版本和当前状态为准。",
            "",
            "此邮件由阿拉秀工作台自动发送，请勿直接回复。",
            "",
        ]
    )
    return subject, "\n".join(lines)


def _render_project(
    index: int,
    events: list[dict[str, object]],
    *,
    requires_action: bool,
    project_state: Mapping[str, object] | None = None,
) -> list[str]:
    authoritative = project_state or {}
    title = (
        _plain(authoritative.get("project_title"), limit=240)
        or _latest_text(events, "project_title")
        or "包装设计稿"
    )
    version_label = (
        _plain(authoritative.get("version_label"), limit=80)
        or _latest_text(events, "version_label")
    )
    heading = f"{index}. {title}"
    if version_label:
        heading += f"｜{version_label}"
    lines = [heading]

    rendered_events = events[:_MAX_RENDERED_EVENTS]
    comment_events = [
        event
        for event in events
        if str(event.get("event_type") or "") in {"comment_added", "reply_added"}
    ]
    if len(comment_events) == len(events) and len(comment_events) > 1:
        lines.append(f"   更新：新增评论及回复 {len(comment_events)} 条")
        latest_message = _plain(comment_events[-1].get("summary"), limit=1000)
        if latest_message:
            lines.append(f"   最新留言：{latest_message}")
    elif len(events) == 1:
        event = events[0]
        lines.append(f"   更新：{_event_label(event)}")
        summary = _plain(event.get("summary"), limit=1000)
        if summary:
            lines.append(f"   说明：{summary}")
        actor_name = _plain(event.get("actor_name"), limit=120)
        if actor_name:
            lines.append(f"   操作人：{actor_name}")
    else:
        lines.append(f"   本小时更新：{len(events)} 条")
        for event in rendered_events:
            timestamp = _event_time_label(event.get("occurred_at"))
            summary = _plain(event.get("summary"), limit=1000)
            actor_name = _plain(event.get("actor_name"), limit=120)
            detail = _event_label(event)
            if actor_name:
                detail += f"（{actor_name}）"
            lines.append(f"   {timestamp}  {detail}")
            if summary:
                lines.append(f"          {summary}")
        if len(events) > len(rendered_events):
            lines.append(f"   另有 {len(events) - len(rendered_events)} 条更新未逐条展开。")

    current_state = (
        _plain(authoritative.get("current_state"), limit=1000)
        or _latest_text(events, "current_state")
    )
    if current_state:
        lines.append(f"   当前状态：{current_state}")
    if requires_action:
        action_texts = _project_action_texts(
            events,
            latest_version=version_label,
            project_state=authoritative,
        )
        lines.extend(["", "合并后的待办："])
        if action_texts:
            lines.extend(action_texts)
        elif version_label:
            lines.append(f"请直接查看并处理当前版本 {version_label}。")
        else:
            lines.append("请打开稿件查看并处理最新状态。")
    else:
        lines.extend(["", "当前无需您处理。"])

    detail_url = _latest_text(events, "detail_url")
    if detail_url:
        link_label = "打开当前版本" if version_label else "打开稿件"
        lines.extend(["", f"[{link_label}] {detail_url}"])
    lines.extend([""])
    return lines


def _create_and_send_digest(
    *,
    connection: sqlite3.Connection,
    recipient_user_id: int,
    window_start: float,
    current_time: float,
    sender: _Sender,
    recipient_directory: _RecipientDirectory,
    project_state_provider: _ProjectStateProvider | None,
    result: PackagingEmailDigestRunResult,
) -> None:
    try:
        recipient = recipient_directory.recipient_address(recipient_user_id)
    except PackagingEmailRecipientDirectoryError:
        result.failed += 1
        result.error_code = result.error_code or "recipient_directory_failed"
        return
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "recipient_resolution_failed"
        return

    idempotency_key = _digest_idempotency_key(
        sender_user_id=sender.sender_user_id,
        recipient_user_id=recipient_user_id,
        window_start=window_start,
    )
    message_id = ""
    if recipient:
        try:
            message_id = sender.message_id_for(idempotency_key)
        except Exception:
            result.failed += 1
            result.error_code = result.error_code or "message_id_failed"
            return

    try:
        # Hold the SQLite write transaction from the final event read through
        # the claim.  A concurrent enqueue therefore either commits first and
        # is included, or observes this digest after commit and rolls forward
        # into the next open hour.
        connection.execute("BEGIN IMMEDIATE")
        events = _group_events(connection, recipient_user_id, window_start)
        if not events:
            connection.commit()
            return
        window_end = float(events[0]["window_end"])
        project_states: Mapping[int, Mapping[str, object]] = {}
        if project_state_provider is not None:
            project_states = project_state_provider.project_states(
                recipient_user_id,
                [int(event["project_id"]) for event in events]
            )
        render_events = [
            event
            for event in events
            if project_states.get(int(event["project_id"]), {}).get("recipient_active")
            is not False
        ]
        if not render_events:
            _claim_skipped_digest_in_transaction(
                connection,
                events=events,
                recipient_user_id=recipient_user_id,
                window_start=window_start,
                window_end=window_end,
                subject=f"{PACKAGING_EMAIL_DIGEST_SUBJECT_PREFIX}收件范围已更新",
                body="收件人已不在这些稿件的当前接收范围内，本小时摘要未发送。",
                idempotency_key=idempotency_key,
                now=current_time,
                error_code="recipient_no_longer_active",
            )
            connection.commit()
            result.skipped += 1
            return
        subject, body = render_packaging_email_digest(
            recipient_user_id=recipient_user_id,
            window_start=window_start,
            window_end=window_end,
            events=render_events,
            project_states=project_states,
        )
        if not recipient:
            _claim_skipped_digest_in_transaction(
                connection,
                events=events,
                recipient_user_id=recipient_user_id,
                window_start=window_start,
                window_end=window_end,
                subject=subject,
                body=body,
                idempotency_key=idempotency_key,
                now=current_time,
                error_code="recipient_not_available",
            )
            connection.commit()
            result.skipped += 1
            return
        digest_id = _claim_new_digest_in_transaction(
            connection,
            events=events,
            recipient_user_id=recipient_user_id,
            window_start=window_start,
            window_end=window_end,
            recipient=recipient,
            subject=subject,
            body=body,
            idempotency_key=idempotency_key,
            message_id=message_id,
            now=current_time,
        )
        connection.commit()
    except PackagingEmailDigestStateError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailDigestStateError("邮件汇总发送前状态无法落盘") from exc
    except Exception:
        connection.rollback()
        raise
    _send_claimed_digest(
        connection=connection,
        digest_id=digest_id,
        recipient=recipient,
        subject=subject,
        body=body,
        idempotency_key=idempotency_key,
        message_id=message_id,
        current_time=current_time,
        sender=sender,
        result=result,
    )


def _retry_digest(
    *,
    connection: sqlite3.Connection,
    digest_id: int,
    current_time: float,
    sender: _Sender,
    recipient_directory: _RecipientDirectory,
    project_state_provider: _ProjectStateProvider | None,
    result: PackagingEmailDigestRunResult,
) -> None:
    row = connection.execute(
        """
        SELECT id, recipient_user_id, recipient_email, window_start, window_end,
               idempotency_key, message_id
        FROM packaging_email_digests
        WHERE id = ? AND status = 'failed'
        """,
        (digest_id,),
    ).fetchone()
    if row is None:
        return
    user_id = int(row["recipient_user_id"])
    try:
        current_recipient = recipient_directory.recipient_address(user_id)
    except PackagingEmailRecipientDirectoryError:
        result.failed += 1
        result.error_code = result.error_code or "recipient_directory_failed"
        return
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "recipient_resolution_failed"
        return
    if not current_recipient or current_recipient.casefold() != str(row["recipient_email"]).casefold():
        _mark_retry_skipped(
            connection,
            digest_id=digest_id,
            now=current_time,
            error_code="recipient_changed_before_retry",
        )
        result.skipped += 1
        return
    events = _digest_events(connection, digest_id)
    if not events:
        raise PackagingEmailDigestStateError("邮件汇总重试缺少原始事件")
    project_states: Mapping[int, Mapping[str, object]] = {}
    if project_state_provider is not None:
        project_states = project_state_provider.project_states(
            user_id,
            [int(event["project_id"]) for event in events],
        )
    render_events = [
        event
        for event in events
        if project_states.get(int(event["project_id"]), {}).get("recipient_active") is not False
    ]
    if not render_events:
        _mark_retry_skipped(
            connection,
            digest_id=digest_id,
            now=current_time,
            error_code="recipient_no_longer_active",
        )
        result.skipped += 1
        return
    subject, body = render_packaging_email_digest(
        recipient_user_id=user_id,
        window_start=float(row["window_start"]),
        window_end=float(row["window_end"]),
        events=render_events,
        project_states=project_states,
    )
    if not _claim_retry_digest(
        connection,
        digest_id=digest_id,
        now=current_time,
        subject=subject,
        body=body,
    ):
        return
    result.retried += 1
    _send_claimed_digest(
        connection=connection,
        digest_id=digest_id,
        recipient=str(row["recipient_email"]),
        subject=subject,
        body=body,
        idempotency_key=str(row["idempotency_key"]),
        message_id=str(row["message_id"]),
        current_time=current_time,
        sender=sender,
        result=result,
    )


def _send_claimed_digest(
    *,
    connection: sqlite3.Connection,
    digest_id: int,
    recipient: str,
    subject: str,
    body: str,
    idempotency_key: str,
    message_id: str,
    current_time: float,
    sender: _Sender,
    result: PackagingEmailDigestRunResult,
) -> None:
    final_status = "sent"
    error_code = ""
    sent_at: float | None = current_time
    try:
        sender.send_plaintext(
            recipient=recipient,
            subject=subject,
            body=body,
            idempotency_key=idempotency_key,
            message_id=message_id,
            bcc=_packaging_digest_backup_bcc(recipient),
        )
    except MailboxPartialSendError as exc:
        final_status = "send_unknown"
        error_code = _smtp_partial_delivery_error_code(
            exc,
            primary_recipient=recipient,
        )
        sent_at = None
        result.uncertain += 1
        result.error_code = result.error_code or error_code
    except MailboxSendUnknownError:
        final_status = "send_unknown"
        error_code = "smtp_result_unknown"
        sent_at = None
        result.uncertain += 1
        result.error_code = result.error_code or error_code
    except (
        MailboxValidationError,
        MailboxConnectionError,
        MailboxSendError,
        Mailbox263Error,
    ) as exc:
        final_status = "failed"
        error_code = _bounded_error_code(exc)
        sent_at = None
        result.failed += 1
        result.error_code = result.error_code or error_code
    except Exception:
        # An unexpected exception may happen after SMTP accepted DATA.  Treat
        # the result as unknown and never retry this digest automatically.
        final_status = "send_unknown"
        error_code = "unexpected_send_result"
        sent_at = None
        result.uncertain += 1
        result.error_code = result.error_code or error_code

    try:
        _finish_digest(
            connection,
            digest_id=digest_id,
            status=final_status,
            finished_at=current_time,
            sent_at=sent_at,
            error_code=error_code,
        )
    except PackagingEmailDigestStateError:
        if final_status == "sent":
            result.uncertain += 1
        result.error_code = result.error_code or "digest_finalize_failed"
        return
    if final_status == "sent":
        result.sent += 1


def _normalize_event(event: PackagingEmailDigestEvent) -> dict[str, object]:
    event_type = _plain(event.event_type, limit=80)
    if event_type not in PACKAGING_EMAIL_DIGEST_EVENT_LABELS:
        raise PackagingEmailDigestValidationError("事件类型不属于邮件汇总渠道")
    source_event_key = _plain(event.source_event_key, limit=200)
    if not source_event_key:
        raise PackagingEmailDigestValidationError("缺少来源事件键")
    recipient_user_id = _positive_int(event.recipient_user_id, label="收件人")
    project_id = _positive_int(event.project_id, label="稿件")
    project_title = _plain(event.project_title, limit=240)
    if not project_title:
        raise PackagingEmailDigestValidationError("缺少稿件名称")
    occurred_at = _safe_float(event.occurred_at)
    packaging_email_digest_hour_bounds(occurred_at)
    version_id = None
    if event.version_id is not None:
        version_id = _positive_int(event.version_id, label="版本")
    detail_url = _safe_detail_url(event.detail_url)
    action_text = _plain(event.action_text, limit=1000)
    requires_action = bool(event.requires_action)
    return {
        "source_event_key": source_event_key,
        "recipient_user_id": recipient_user_id,
        "recipient_name": _plain(event.recipient_name, limit=120),
        "project_id": project_id,
        "project_title": project_title,
        "version_id": version_id,
        "version_label": _plain(event.version_label, limit=80),
        "event_type": event_type,
        "actor_name": _plain(event.actor_name, limit=120),
        "summary": _plain(event.summary, limit=1000),
        "detail_url": detail_url,
        "requires_action": 1 if requires_action else 0,
        "action_text": action_text,
        "current_state": _plain(event.current_state, limit=240),
        "occurred_at": occurred_at,
    }


def _notification_event_type(event_key: object, notification_variant: object) -> str:
    key = _plain(event_key, limit=80)
    variant = _plain(notification_variant, limit=80)
    if key == "decision_updated":
        return "changes_requested" if variant == "changes_requested" else ""
    if key == "comment_added" and variant == "reply_added":
        return "reply_added"
    if key == "reply_added":
        return "reply_added"
    return key if key in PACKAGING_EMAIL_DIGEST_EVENT_LABELS else ""


def _normalize_extra_fields(
    fields: Sequence[tuple[str, object]] | Mapping[str, object] | None,
) -> list[tuple[str, str]]:
    raw_items = fields.items() if isinstance(fields, Mapping) else fields or []
    normalized: list[tuple[str, str]] = []
    for raw_label, raw_value in raw_items:
        label = _plain(raw_label, limit=80)
        value = _plain(raw_value, limit=500)
        if label and value:
            normalized.append((label, value))
    return normalized[:20]


def _notification_summary(note: object, fields: Sequence[tuple[str, str]]) -> str:
    parts: list[str] = []
    normalized_note = _plain(note, limit=1000)
    if normalized_note:
        parts.append(normalized_note)
    parts.extend(f"{label}：{value}" for label, value in fields)
    return "；".join(parts)


def _notification_current_state(fields: Sequence[tuple[str, str]]) -> str:
    state_labels = {"当前状态", "审核状态", "确认结果", "状态"}
    for label, value in reversed(fields):
        if label == "当前状态":
            return value
    for label, value in reversed(fields):
        if label in state_labels:
            return value
    return ""


def _notification_actor_name(actor: Mapping[str, object] | str) -> str:
    if isinstance(actor, Mapping):
        value = actor.get("display_name") or actor.get("username") or actor.get("name")
    else:
        value = actor
    return _plain(value, limit=120) or "系统"


def _notification_action(event_type: str, version_label: str) -> tuple[bool, str]:
    latest = f"当前版本 {version_label}" if version_label else "当前稿件"
    actions = {
        "project_created": f"请审核{latest}。",
        "version_uploaded": f"请直接审核{latest}。",
        "changes_requested": "请查看修改要求并安排更新稿件。",
        "comment_added": "请查看最新留言并按需处理。",
        "reply_added": "请查看最新评论回复并按需处理。",
    }
    action = actions.get(event_type, "")
    return bool(action), action


def _strict_env_flag(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise PackagingEmailDigestConfigurationError(f"{name} 必须为 true 或 false")


def _packaging_digest_backup_bcc(recipient: str) -> tuple[str, ...]:
    """Return the fixed hidden archive recipient without duplicating Jack."""

    if (
        str(recipient or "").strip().casefold()
        == PACKAGING_EMAIL_DIGEST_BACKUP_ADDRESS.casefold()
    ):
        return ()
    return (PACKAGING_EMAIL_DIGEST_BACKUP_ADDRESS,)


def _smtp_partial_delivery_error_code(
    error: MailboxPartialSendError,
    *,
    primary_recipient: str,
) -> str:
    """Classify partial SMTP delivery without persisting mailbox addresses."""

    refused = {
        str(address or "").strip().casefold()
        for address in error.refused_recipients
        if str(address or "").strip()
    }
    if str(primary_recipient or "").strip().casefold() in refused:
        return "smtp_partial_primary_refused"
    if PACKAGING_EMAIL_DIGEST_BACKUP_ADDRESS.casefold() in refused:
        return "smtp_partial_backup_refused"
    return "smtp_partial_delivery"


def _validate_config(config: PackagingEmailDigestConfig) -> None:
    if float(config.close_grace_seconds) < 0 or float(config.close_grace_seconds) > 3600:
        raise PackagingEmailDigestConfigurationError("邮件汇总缓冲时间无效")
    if int(config.max_attempts) < 1 or int(config.max_attempts) > 10:
        raise PackagingEmailDigestConfigurationError("邮件汇总重试次数无效")
    if int(config.max_digests_per_run) < 1 or int(config.max_digests_per_run) > 1000:
        raise PackagingEmailDigestConfigurationError("邮件汇总单次处理上限无效")
    if not Path(config.database_path).is_absolute() or not Path(config.lock_path).is_absolute():
        raise PackagingEmailDigestConfigurationError("邮件汇总状态路径必须是绝对路径")
    if Path(config.database_path) == Path(config.lock_path):
        raise PackagingEmailDigestConfigurationError("邮件汇总数据库与锁文件不能相同")
    if config.project_db_path is not None and not Path(config.project_db_path).is_absolute():
        raise PackagingEmailDigestConfigurationError("包装设计稿主库路径必须是绝对路径")


def _insert_event(
    connection: sqlite3.Connection,
    *,
    event: Mapping[str, object],
    queued_at: float,
    window_start: float,
    window_end: float,
) -> tuple[int, bool, float, float]:
    try:
        connection.execute("BEGIN IMMEDIATE")
        outcome = _insert_event_in_transaction(
            connection,
            event=event,
            queued_at=queued_at,
            window_start=window_start,
            window_end=window_end,
        )
        connection.commit()
        return outcome
    except PackagingEmailDigestStateError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailDigestStateError("邮件汇总事件无法落盘") from exc


def _insert_event_in_transaction(
    connection: sqlite3.Connection,
    *,
    event: Mapping[str, object],
    queued_at: float,
    window_start: float,
    window_end: float,
) -> tuple[int, bool, float, float]:
    existing = connection.execute(
        """
        SELECT id, window_start, window_end
        FROM packaging_email_digest_events
        WHERE source_event_key = ? AND recipient_user_id = ?
        LIMIT 1
        """,
        (event["source_event_key"], event["recipient_user_id"]),
    ).fetchone()
    if existing is not None:
        return (
            int(existing["id"]),
            True,
            float(existing["window_start"]),
            float(existing["window_end"]),
        )

    selected_window_start = float(window_start)
    selected_window_end = float(window_end)
    # A worker may have claimed this recipient/hour immediately before a
    # delayed enqueue acquired the write lock.  Never strand that event behind
    # the digest UNIQUE constraint: atomically roll it into the next open hour.
    for _ in range(168):
        claimed = connection.execute(
            """
            SELECT 1 FROM packaging_email_digests
            WHERE recipient_user_id = ? AND window_start = ?
            LIMIT 1
            """,
            (event["recipient_user_id"], selected_window_start),
        ).fetchone()
        if claimed is None:
            break
        selected_window_start = selected_window_end
        selected_window_end = selected_window_start + 3600.0
    else:
        raise PackagingEmailDigestStateError("邮件汇总事件无法找到开放小时窗口")
    cursor = connection.execute(
        """
        INSERT INTO packaging_email_digest_events (
            source_event_key, recipient_user_id, recipient_name,
            project_id, project_title, version_id, version_label,
            event_type, actor_name, summary, detail_url, requires_action,
            action_text, current_state, occurred_at, queued_at,
            window_start, window_end
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event["source_event_key"],
            event["recipient_user_id"],
            event["recipient_name"],
            event["project_id"],
            event["project_title"],
            event["version_id"],
            event["version_label"],
            event["event_type"],
            event["actor_name"],
            event["summary"],
            event["detail_url"],
            event["requires_action"],
            event["action_text"],
            event["current_state"],
            event["occurred_at"],
            queued_at,
            selected_window_start,
            selected_window_end,
        ),
    )
    return int(cursor.lastrowid), False, selected_window_start, selected_window_end


def _claim_new_digest_in_transaction(
    connection: sqlite3.Connection,
    *,
    events: Sequence[Mapping[str, object]],
    recipient_user_id: int,
    window_start: float,
    window_end: float,
    recipient: str,
    subject: str,
    body: str,
    idempotency_key: str,
    message_id: str,
    now: float,
) -> int:
    event_ids = [int(event["id"]) for event in events]
    placeholders = ",".join("?" for _ in event_ids)
    claim_token = uuid.uuid4().hex
    try:
        cursor = connection.execute(
            """
            INSERT INTO packaging_email_digests (
                recipient_user_id, window_start, window_end, status,
                attempt_count, claim_token, recipient_email, subject, body,
                idempotency_key, message_id, body_sha256, created_at,
                attempted_at, error_code
            ) VALUES (?, ?, ?, 'sending', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
            """,
            (
                recipient_user_id,
                window_start,
                window_end,
                claim_token,
                recipient,
                subject,
                body,
                idempotency_key,
                message_id,
                hashlib.sha256(body.encode("utf-8")).hexdigest(),
                now,
                now,
            ),
        )
        digest_id = int(cursor.lastrowid)
        updated = connection.execute(
            f"""
            UPDATE packaging_email_digest_events
            SET digest_id = ?
            WHERE id IN ({placeholders}) AND digest_id IS NULL
            """,
            (digest_id, *event_ids),
        )
        if int(updated.rowcount) != len(event_ids):
            raise PackagingEmailDigestStateError("邮件汇总事件已被其他任务认领")
        return digest_id
    except PackagingEmailDigestStateError:
        raise
    except sqlite3.IntegrityError as exc:
        raise PackagingEmailDigestStateError("同一小时邮件汇总已被认领") from exc
    except sqlite3.Error as exc:
        raise PackagingEmailDigestStateError("邮件汇总发送前状态无法落盘") from exc


def _claim_skipped_digest_in_transaction(
    connection: sqlite3.Connection,
    *,
    events: Sequence[Mapping[str, object]],
    recipient_user_id: int,
    window_start: float,
    window_end: float,
    subject: str,
    body: str,
    idempotency_key: str,
    now: float,
    error_code: str,
) -> None:
    event_ids = [int(event["id"]) for event in events]
    placeholders = ",".join("?" for _ in event_ids)
    try:
        cursor = connection.execute(
            """
            INSERT INTO packaging_email_digests (
                recipient_user_id, window_start, window_end, status,
                attempt_count, claim_token, recipient_email, subject, body,
                idempotency_key, message_id, body_sha256, created_at,
                finished_at, error_code
            ) VALUES (?, ?, ?, 'skipped', 0, '', '', ?, ?, ?, '', ?, ?, ?, ?)
            """,
            (
                recipient_user_id,
                window_start,
                window_end,
                subject,
                body,
                idempotency_key,
                hashlib.sha256(body.encode("utf-8")).hexdigest(),
                now,
                now,
                error_code[:80],
            ),
        )
        digest_id = int(cursor.lastrowid)
        updated = connection.execute(
            f"""
            UPDATE packaging_email_digest_events
            SET digest_id = ?
            WHERE id IN ({placeholders}) AND digest_id IS NULL
            """,
            (digest_id, *event_ids),
        )
        if int(updated.rowcount) != len(event_ids):
            raise PackagingEmailDigestStateError("缺少收件人的邮件事件认领失败")
    except PackagingEmailDigestStateError:
        raise
    except sqlite3.Error as exc:
        raise PackagingEmailDigestStateError("跳过邮件汇总的状态无法落盘") from exc


def _claim_retry_digest(
    connection: sqlite3.Connection,
    *,
    digest_id: int,
    now: float,
    subject: str,
    body: str,
) -> bool:
    try:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            """
            UPDATE packaging_email_digests
            SET status = 'sending', attempt_count = attempt_count + 1,
                claim_token = ?, attempted_at = ?, finished_at = NULL,
                sent_at = NULL, error_code = '', subject = ?, body = ?,
                body_sha256 = ?
            WHERE id = ? AND status = 'failed'
            """,
            (
                uuid.uuid4().hex,
                now,
                subject,
                body,
                hashlib.sha256(body.encode("utf-8")).hexdigest(),
                digest_id,
            ),
        )
        connection.commit()
        return int(cursor.rowcount) == 1
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailDigestStateError("邮件汇总重试状态无法落盘") from exc


def _mark_retry_skipped(
    connection: sqlite3.Connection,
    *,
    digest_id: int,
    now: float,
    error_code: str,
) -> None:
    try:
        cursor = connection.execute(
            """
            UPDATE packaging_email_digests
            SET status = 'skipped', finished_at = ?, error_code = ?
            WHERE id = ? AND status = 'failed'
            """,
            (now, error_code[:80], digest_id),
        )
        if int(cursor.rowcount) != 1:
            raise PackagingEmailDigestStateError("邮件汇总跳过状态已被改写")
        connection.commit()
    except PackagingEmailDigestStateError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailDigestStateError("邮件汇总跳过状态无法落盘") from exc


def _finish_digest(
    connection: sqlite3.Connection,
    *,
    digest_id: int,
    status: str,
    finished_at: float,
    sent_at: float | None,
    error_code: str,
) -> None:
    if status not in {"sent", "failed", "send_unknown"}:
        raise PackagingEmailDigestStateError("邮件汇总发送结果无效")
    try:
        cursor = connection.execute(
            """
            UPDATE packaging_email_digests
            SET status = ?, finished_at = ?, sent_at = ?, error_code = ?
            WHERE id = ? AND status = 'sending'
            """,
            (status, finished_at, sent_at, error_code[:80], digest_id),
        )
        if int(cursor.rowcount) != 1:
            raise PackagingEmailDigestStateError("邮件汇总发送状态已被改写")
        connection.commit()
    except PackagingEmailDigestStateError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailDigestStateError("邮件汇总发送结果无法落盘") from exc


def _group_events(
    connection: sqlite3.Connection,
    recipient_user_id: int,
    window_start: float,
) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT id, source_event_key, recipient_user_id, recipient_name,
               project_id, project_title, version_id, version_label,
               event_type, actor_name, summary, detail_url, requires_action,
               action_text, current_state, occurred_at, queued_at,
               window_start, window_end
        FROM packaging_email_digest_events
        WHERE recipient_user_id = ? AND window_start = ? AND digest_id IS NULL
        ORDER BY occurred_at, id
        """,
        (recipient_user_id, window_start),
    ).fetchall()


def _digest_events(
    connection: sqlite3.Connection,
    digest_id: int,
) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT id, source_event_key, recipient_user_id, recipient_name,
               project_id, project_title, version_id, version_label,
               event_type, actor_name, summary, detail_url, requires_action,
               action_text, current_state, occurred_at, queued_at,
               window_start, window_end
        FROM packaging_email_digest_events
        WHERE digest_id = ?
        ORDER BY occurred_at, id
        """,
        (digest_id,),
    ).fetchall()


def _queued_event_count(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT COUNT(*) AS event_count FROM packaging_email_digest_events WHERE digest_id IS NULL"
    ).fetchone()
    return int(row["event_count"] if row is not None else 0)


def _due_event_groups(
    connection: sqlite3.Connection,
    *,
    cutoff: float,
    limit: int,
) -> list[tuple[int, float]]:
    if limit <= 0:
        return []
    rows = connection.execute(
        """
        SELECT recipient_user_id, window_start
        FROM packaging_email_digest_events
        WHERE digest_id IS NULL AND window_end <= ?
        GROUP BY recipient_user_id, window_start
        ORDER BY window_start, recipient_user_id
        LIMIT ?
        """,
        (cutoff, limit),
    ).fetchall()
    return [(int(row["recipient_user_id"]), float(row["window_start"])) for row in rows]


def _retryable_digest_ids(
    connection: sqlite3.Connection,
    *,
    cutoff: float,
    max_attempts: int,
    limit: int,
) -> list[int]:
    rows = connection.execute(
        """
        SELECT id
        FROM packaging_email_digests
        WHERE status = 'failed' AND attempt_count < ? AND window_end <= ?
        ORDER BY window_start, recipient_user_id
        LIMIT ?
        """,
        (max_attempts, cutoff, limit),
    ).fetchall()
    return [int(row["id"]) for row in rows]


def _unresolved_digest_counts(
    connection: sqlite3.Connection,
    *,
    max_attempts: int,
) -> tuple[int, int]:
    row = connection.execute(
        """
        SELECT
            SUM(CASE WHEN status = 'failed' AND attempt_count >= ? THEN 1 ELSE 0 END)
                AS exhausted_failures,
            SUM(CASE WHEN status = 'send_unknown' THEN 1 ELSE 0 END)
                AS unresolved_unknown
        FROM packaging_email_digests
        """,
        (max_attempts,),
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row["exhausted_failures"] or 0), int(row["unresolved_unknown"] or 0)


def _recover_interrupted_digests(
    connection: sqlite3.Connection,
    *,
    recovered_at: float,
) -> int:
    try:
        cursor = connection.execute(
            """
            UPDATE packaging_email_digests
            SET status = 'send_unknown', finished_at = ?,
                error_code = 'worker_interrupted'
            WHERE status = 'sending'
            """,
            (recovered_at,),
        )
        connection.commit()
        return max(int(cursor.rowcount), 0)
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailDigestStateError("中断的邮件汇总状态无法恢复") from exc


def _ensure_schema(connection: sqlite3.Connection) -> None:
    try:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS packaging_email_digest_meta (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                schema_version INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS packaging_email_digests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient_user_id INTEGER NOT NULL CHECK (recipient_user_id > 0),
                window_start REAL NOT NULL,
                window_end REAL NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('sending', 'sent', 'failed', 'send_unknown', 'skipped')
                ),
                attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                claim_token TEXT NOT NULL DEFAULT '',
                recipient_email TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                message_id TEXT NOT NULL DEFAULT '',
                body_sha256 TEXT NOT NULL,
                created_at REAL NOT NULL,
                attempted_at REAL,
                finished_at REAL,
                sent_at REAL,
                error_code TEXT NOT NULL DEFAULT '',
                UNIQUE(recipient_user_id, window_start)
            );
            CREATE TABLE IF NOT EXISTS packaging_email_digest_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_event_key TEXT NOT NULL,
                recipient_user_id INTEGER NOT NULL CHECK (recipient_user_id > 0),
                recipient_name TEXT NOT NULL DEFAULT '',
                project_id INTEGER NOT NULL CHECK (project_id > 0),
                project_title TEXT NOT NULL,
                version_id INTEGER,
                version_label TEXT NOT NULL DEFAULT '',
                event_type TEXT NOT NULL,
                actor_name TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                detail_url TEXT NOT NULL DEFAULT '',
                requires_action INTEGER NOT NULL DEFAULT 0 CHECK (requires_action IN (0, 1)),
                action_text TEXT NOT NULL DEFAULT '',
                current_state TEXT NOT NULL DEFAULT '',
                occurred_at REAL NOT NULL,
                queued_at REAL NOT NULL,
                window_start REAL NOT NULL,
                window_end REAL NOT NULL,
                digest_id INTEGER REFERENCES packaging_email_digests(id) ON DELETE RESTRICT,
                UNIQUE(source_event_key, recipient_user_id)
            );
            CREATE INDEX IF NOT EXISTS packaging_email_digest_event_queue_idx
            ON packaging_email_digest_events (digest_id, window_end, recipient_user_id, window_start);
            CREATE INDEX IF NOT EXISTS packaging_email_digest_status_idx
            ON packaging_email_digests (status, window_end, attempt_count);
            INSERT INTO packaging_email_digest_meta (singleton, schema_version)
            VALUES (1, 1)
            ON CONFLICT(singleton) DO NOTHING;
            """
        )
        row = connection.execute(
            "SELECT schema_version FROM packaging_email_digest_meta WHERE singleton = 1"
        ).fetchone()
        if row is None or int(row["schema_version"]) != PACKAGING_EMAIL_DIGEST_SCHEMA_VERSION:
            raise PackagingEmailDigestStateError("邮件汇总状态库版本不受支持")
        connection.commit()
    except PackagingEmailDigestStateError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailDigestStateError("邮件汇总状态库初始化失败") from exc


def _digest_idempotency_key(
    *,
    sender_user_id: int,
    recipient_user_id: int,
    window_start: float,
) -> str:
    payload = "\n".join(
        [
            "packaging-email-digest-v1",
            str(int(sender_user_id)),
            str(int(recipient_user_id)),
            str(int(window_start)),
        ]
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"packaging-email-digest-v1:{digest}"


def _project_requires_action(
    events: Sequence[Mapping[str, object]],
    project_state: Mapping[str, object] | None = None,
) -> bool:
    if not events:
        return False
    authoritative = project_state or {}
    if authoritative.get("deleted_at") is not None or authoritative.get("archived_at") is not None:
        return False
    if str(authoritative.get("status") or "").strip() in {
        "approved_internal",
        "sent_to_customer",
    }:
        return False
    latest = events[-1]
    if str(latest.get("event_type") or "") in {"completed", "archived", "deleted"}:
        return False
    latest_state = _plain(latest.get("current_state"), limit=1000)
    if any(
        terminal_state in latest_state
        for terminal_state in ("已存档", "已删除", "内部完成", "内部已定稿", "全部通过")
    ):
        return False
    return bool(_active_action_events(events, authoritative))


def _active_action_events(
    events: Sequence[Mapping[str, object]],
    project_state: Mapping[str, object] | None = None,
) -> list[Mapping[str, object]]:
    """Return only actions that remain valid at digest send time."""

    authoritative = project_state or {}
    version_events = [
        event
        for event in events
        if str(event.get("event_type") or "") in {"project_created", "version_uploaded"}
        and bool(int(event.get("requires_action") or 0))
    ]
    if "recipient_pending_review" in authoritative:
        version_active = bool(authoritative.get("recipient_pending_review"))
    else:
        version_active = bool(version_events)

    latest_change_event: Mapping[str, object] | None = None
    for event in events:
        if str(event.get("event_type") or "") in {"changes_requested", "decision_withdrawn"}:
            latest_change_event = event
    change_active = bool(
        latest_change_event
        and str(latest_change_event.get("event_type") or "") == "changes_requested"
        and bool(int(latest_change_event.get("requires_action") or 0))
    )
    if "recipient_is_design_owner" in authoritative:
        change_active = bool(
            change_active
            and authoritative.get("recipient_is_design_owner")
            and str(authoritative.get("status") or "").strip() == "needs_revision"
        )

    active: list[Mapping[str, object]] = []
    if version_active:
        active.extend(version_events)
    if change_active and latest_change_event is not None:
        active.append(latest_change_event)
    active.extend(
        event
        for event in events
        if str(event.get("event_type") or "") in {"comment_added", "reply_added"}
        and bool(int(event.get("requires_action") or 0))
    )
    active.extend(
        event
        for event in events
        if str(event.get("event_type") or "")
        not in {
            "project_created",
            "version_uploaded",
            "changes_requested",
            "decision_withdrawn",
            "comment_added",
            "reply_added",
        }
        and bool(int(event.get("requires_action") or 0))
    )
    return active


def _event_label(event: Mapping[str, object]) -> str:
    event_type = str(event.get("event_type") or "")
    return PACKAGING_EMAIL_DIGEST_EVENT_LABELS.get(event_type, "流程更新")


def _latest_text(events: Sequence[Mapping[str, object]], key: str) -> str:
    for event in reversed(events):
        value = _plain(event.get(key), limit=1000)
        if value:
            return value
    return ""


def _unique_latest_texts(events: Sequence[Mapping[str, object]], key: str) -> list[str]:
    reversed_unique: list[str] = []
    seen: set[str] = set()
    for event in reversed(events):
        text = _plain(event.get(key), limit=1000)
        if not text or text in seen:
            continue
        seen.add(text)
        reversed_unique.append(text)
    return list(reversed(reversed_unique))


def _project_action_texts(
    events: Sequence[Mapping[str, object]],
    *,
    latest_version: str,
    project_state: Mapping[str, object] | None = None,
) -> list[str]:
    events = _active_action_events(events, project_state)
    version_event_types = {"project_created", "version_uploaded"}
    version_labels: list[str] = []
    latest_version_action = ""
    other_actions: list[str] = []
    seen_other: set[str] = set()
    for event in events:
        if not bool(int(event.get("requires_action") or 0)):
            continue
        event_type = str(event.get("event_type") or "")
        action = _plain(event.get("action_text"), limit=1000)
        if event_type in version_event_types:
            label = _plain(event.get("version_label"), limit=80)
            if label and label not in version_labels:
                version_labels.append(label)
            if action:
                latest_version_action = action
            continue
        if action and action not in seen_other:
            seen_other.add(action)
            other_actions.append(action)

    actions: list[str] = []
    if (
        version_labels
        and latest_version
        and (len(version_labels) > 1 or version_labels[-1] != latest_version)
    ):
        actions.append(
            f"{version_labels[0]} 已被 {latest_version} 替代，请直接审核当前版本 {latest_version}。"
        )
    elif latest_version_action:
        actions.append(latest_version_action)
    actions.extend(other_actions)
    return actions


def _window_label(window_start: float, window_end: float) -> str:
    timezone = ZoneInfo(PACKAGING_EMAIL_DIGEST_TIMEZONE)
    start = datetime.fromtimestamp(float(window_start), timezone)
    inclusive_end = datetime.fromtimestamp(float(window_end) - 1, timezone)
    return f"{start:%H:%M}–{inclusive_end:%H:%M}"


def _event_time_label(timestamp: object) -> str:
    timezone = ZoneInfo(PACKAGING_EMAIL_DIGEST_TIMEZONE)
    return datetime.fromtimestamp(_safe_float(timestamp), timezone).strftime("%H:%M")


def _plain(value: object, *, limit: int) -> str:
    text = "".join(
        " " if ord(character) < 32 or ord(character) == 127 else character
        for character in str(value or "")
        if character not in _BIDI_CONTROL_CHARACTERS
    )
    return " ".join(text.split()).strip()[:limit]


def _safe_detail_url(value: object) -> str:
    url = _plain(value, limit=2000)
    if not url:
        return ""
    parsed = urlsplit(url)
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise PackagingEmailDigestValidationError("稿件链接必须使用无凭据的 HTTPS 地址")
    return url


def _safe_float(value: object) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise PackagingEmailDigestValidationError("邮件汇总时间无效") from exc
    if result != result or result in {float("inf"), float("-inf")}:
        raise PackagingEmailDigestValidationError("邮件汇总时间无效")
    return result


def _positive_int(value: object, *, label: str) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise PackagingEmailDigestValidationError(f"{label}无效") from exc
    if normalized <= 0:
        raise PackagingEmailDigestValidationError(f"{label}无效")
    return normalized


def _bounded_error_code(exc: BaseException) -> str:
    name = exc.__class__.__name__
    normalized = "".join(character.lower() if character.isalnum() else "_" for character in name)
    return normalized[:80] or "mailbox_send_failed"


def _authoritative_project_state_label(row: Mapping[str, object]) -> str:
    if row["deleted_at"] is not None:
        return "已删除"
    if row["archived_at"] is not None:
        return "已存档"
    return {
        "reviewing": "内部审核中",
        "needs_revision": "需修改",
        "approved_internal": "内部已定稿",
        "sent_to_customer": "内部完成",
    }.get(str(row["status"] or "").strip(), "")


@contextmanager
def _connect_project_state_read_only(
    path: Path,
    *,
    strict_read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    selected = Path(path)
    if strict_read_only:
        try:
            with connect_immutable_read_only(selected, timeout=5) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA busy_timeout = 5000")
                yield connection
        except ImmutableSQLiteReadOnlyError as exc:
            raise PackagingEmailDigestStateError("包装设计稿主库无法严格只读校验") from exc
        except PackagingEmailDigestStateError:
            raise
        except sqlite3.Error as exc:
            raise PackagingEmailDigestStateError("包装设计稿主库读取失败") from exc
        return
    try:
        linked = os.lstat(selected)
    except OSError as exc:
        raise PackagingEmailDigestStateError("包装设计稿主库不可用") from exc
    if (
        not selected.is_absolute()
        or stat.S_ISLNK(linked.st_mode)
        or not stat.S_ISREG(linked.st_mode)
        or linked.st_nlink != 1
    ):
        raise PackagingEmailDigestStateError("包装设计稿主库文件不安全")
    identity = (linked.st_dev, linked.st_ino)
    uri_path = quote(str(selected), safe="/")
    try:
        connection = sqlite3.connect(
            f"file:{uri_path}?mode=ro",
            uri=True,
            timeout=5,
        )
    except sqlite3.Error as exc:
        raise PackagingEmailDigestStateError("包装设计稿主库无法只读连接") from exc
    try:
        linked_after = os.lstat(selected)
        if (
            stat.S_ISLNK(linked_after.st_mode)
            or not stat.S_ISREG(linked_after.st_mode)
            or linked_after.st_nlink != 1
            or (linked_after.st_dev, linked_after.st_ino) != identity
        ):
            raise PackagingEmailDigestStateError("包装设计稿主库在连接期间被替换")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        yield connection
    except PackagingEmailDigestStateError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise PackagingEmailDigestStateError("包装设计稿主库读取失败") from exc
    finally:
        connection.close()


def _check_state_path_without_creation(path: Path) -> None:
    """Check a future state file path without creating the directory or file."""

    selected = Path(path)
    if not selected.is_absolute():
        raise PackagingEmailDigestStateError("邮件汇总状态路径必须是绝对路径")
    parent = selected.parent
    try:
        linked_parent = os.lstat(parent)
    except OSError as exc:
        raise PackagingEmailDigestStateError("邮件汇总状态目录不可用") from exc
    if stat.S_ISLNK(linked_parent.st_mode) or not stat.S_ISDIR(linked_parent.st_mode):
        raise PackagingEmailDigestStateError("邮件汇总状态目录不能是符号链接")
    if not os.access(parent, os.W_OK | os.X_OK):
        raise PackagingEmailDigestStateError("邮件汇总状态目录不可写")
    try:
        linked = os.lstat(selected)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PackagingEmailDigestStateError("邮件汇总状态文件不可用") from exc
    if not stat.S_ISREG(linked.st_mode) or linked.st_nlink != 1:
        raise PackagingEmailDigestStateError("邮件汇总状态文件不是安全的普通文件")
    if not os.access(selected, os.R_OK | os.W_OK):
        raise PackagingEmailDigestStateError("邮件汇总状态文件不可读写")


def _check_existing_digest_schema_without_writes(path: Path) -> None:
    selected = Path(path)
    if not selected.exists():
        return
    try:
        with connect_immutable_read_only(selected, timeout=5) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            row = connection.execute(
                "SELECT schema_version FROM packaging_email_digest_meta WHERE singleton = 1"
            ).fetchone()
    except (ImmutableSQLiteReadOnlyError, sqlite3.Error) as exc:
        raise PackagingEmailDigestStateError("邮件汇总状态库无法只读校验") from exc
    if row is None or int(row["schema_version"]) != PACKAGING_EMAIL_DIGEST_SCHEMA_VERSION:
        raise PackagingEmailDigestStateError("邮件汇总状态库版本不受支持")


def _ensure_secure_parent(path: Path) -> None:
    if not path.is_absolute():
        raise PackagingEmailDigestStateError("邮件汇总状态路径必须是绝对路径")
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        linked = os.lstat(path.parent)
    except OSError as exc:
        raise PackagingEmailDigestStateError("邮件汇总状态目录不可用") from exc
    if stat.S_ISLNK(linked.st_mode) or not stat.S_ISDIR(linked.st_mode):
        raise PackagingEmailDigestStateError("邮件汇总状态目录不能是符号链接")


def _secure_file(path: Path) -> tuple[int, int]:
    _ensure_secure_parent(path)
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:  # pragma: no cover - supported deployment platforms
        raise PackagingEmailDigestStateError("当前平台不支持安全状态文件")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | nofollow
    try:
        descriptor = os.open(path, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            opened = os.fstat(descriptor)
            linked = os.lstat(path)
            if not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(linked.st_mode):
                raise PackagingEmailDigestStateError("邮件汇总状态文件不是普通文件")
            if opened.st_nlink != 1 or linked.st_nlink != 1:
                raise PackagingEmailDigestStateError("邮件汇总状态文件不能使用硬链接")
            if (opened.st_dev, opened.st_ino) != (linked.st_dev, linked.st_ino):
                raise PackagingEmailDigestStateError("邮件汇总状态文件在打开期间被替换")
            return opened.st_dev, opened.st_ino
        finally:
            os.close(descriptor)
    except PackagingEmailDigestStateError:
        raise
    except OSError as exc:
        raise PackagingEmailDigestStateError("邮件汇总状态文件不可安全打开") from exc


@contextmanager
def _connect_database(path: Path) -> Iterator[sqlite3.Connection]:
    expected = _secure_file(path)
    try:
        connection = sqlite3.connect(str(path), timeout=15)
    except sqlite3.Error as exc:
        raise PackagingEmailDigestStateError("邮件汇总状态库无法连接") from exc
    try:
        linked = os.lstat(path)
        if (
            not stat.S_ISREG(linked.st_mode)
            or linked.st_nlink != 1
            or (linked.st_dev, linked.st_ino) != expected
        ):
            raise PackagingEmailDigestStateError("邮件汇总状态库在连接期间被替换")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 15000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        yield connection
    except PackagingEmailDigestStateError:
        raise
    except sqlite3.Error as exc:
        raise PackagingEmailDigestStateError("邮件汇总状态库操作失败") from exc
    finally:
        connection.close()


@contextmanager
def _digest_process_lock(lock_path: Path) -> Iterator[bool]:
    if not _PROCESS_THREAD_LOCK.acquire(blocking=False):
        yield False
        return
    descriptor: int | None = None
    locked = False
    try:
        expected = _secure_file(lock_path)
        descriptor = os.open(
            lock_path,
            os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != expected:
            raise PackagingEmailDigestStateError("邮件汇总锁在打开期间被替换")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            yield False
            return
        linked = os.lstat(lock_path)
        if (linked.st_dev, linked.st_ino) != expected or linked.st_nlink != 1:
            raise PackagingEmailDigestStateError("邮件汇总锁在获取期间被替换")
        yield True
        linked_after = os.lstat(lock_path)
        opened_after = os.fstat(descriptor)
        if (
            (linked_after.st_dev, linked_after.st_ino) != expected
            or (opened_after.st_dev, opened_after.st_ino) != expected
            or linked_after.st_nlink != 1
        ):
            raise PackagingEmailDigestStateError("邮件汇总锁在执行期间被替换")
    finally:
        if descriptor is not None:
            if locked:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
        _PROCESS_THREAD_LOCK.release()


__all__ = [
    "PACKAGING_EMAIL_DIGEST_EVENT_LABELS",
    "PACKAGING_EMAIL_DIGEST_SCHEMA_VERSION",
    "PACKAGING_EMAIL_DIGEST_SUBJECT_PREFIX",
    "PACKAGING_EMAIL_DIGEST_TIMEZONE",
    "PackagingEmailDigestConfig",
    "PackagingEmailDigestConfigurationError",
    "PackagingEmailDigestEnqueueResult",
    "PackagingEmailDigestError",
    "PackagingEmailDigestEvent",
    "PackagingEmailDigestNotificationResult",
    "PackagingEmailDigestRunResult",
    "PackagingEmailDigestStateError",
    "PackagingEmailDigestValidationError",
    "check_packaging_email_digest_readiness",
    "default_packaging_email_digest_config",
    "enqueue_packaging_email_digest_event",
    "enqueue_packaging_email_digest_notification",
    "packaging_email_digest_hour_bounds",
    "render_packaging_email_digest",
    "run_packaging_email_digests",
]
