"""Typed persistence models for a user's connected mailbox.

Message bodies deliberately have no persistence model here.  The only stored
mail content is header-level summary data plus reply drafts that the user has
explicitly asked the portal to create.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class ConnectionStatus(str, Enum):
    """Durable connection state shown by the workbench."""

    DISCONNECTED = "disconnected"
    CHECKING = "checking"
    CONNECTED = "connected"
    SYNCING = "syncing"
    ERROR = "error"
    AUTH_FAILED = "auth_failed"


class SendState(str, Enum):
    """Fail-closed draft send states.

    ``sending`` and ``send_unknown`` are intentionally not retryable states.
    A draft in either state can never be claimed by ``begin_send`` again.
    ``send_unknown`` requires a separate, explicitly named manual reset.
    """

    DRAFT = "draft"
    SENDING = "sending"
    SENT = "sent"
    SEND_UNKNOWN = "send_unknown"


@dataclass(frozen=True, slots=True)
class MailboxCredentials:
    """The minimum 263 credential payload kept inside the encrypted blob."""

    account_email: str
    authorization_code: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class MailboxConnection:
    owner_user_id: int
    provider: str
    account_email: str
    display_name: str
    status: ConnectionStatus
    unread_count: int
    status_changed_at: datetime
    last_sync_started_at: datetime | None
    last_sync_completed_at: datetime | None
    last_successful_sync_at: datetime | None
    last_error_code: str
    created_at: datetime
    updated_at: datetime
    has_credentials: bool = False


@dataclass(frozen=True, slots=True)
class MessageSummary:
    """Cached header data only; there is intentionally no body/snippet field."""

    owner_user_id: int
    folder: str
    uid_validity: int
    remote_uid: int
    message_id: str
    subject: str
    sender_name: str
    sender_address: str
    received_at: datetime | None
    is_unread: bool
    has_attachments: bool
    size_bytes: int
    cached_at: datetime


@dataclass(frozen=True, slots=True)
class MailboxPage:
    """One owner-scoped, header-only INBOX page fetched on demand.

    ``messages`` deliberately contains only ``MessageSummary`` instances.  The
    cursor is persisted so the UI can move through older IMAP messages without
    refetching the whole mailbox or retaining message bodies.
    """

    owner_user_id: int
    folder: str
    page_number: int
    uid_validity: int
    requested_before_uid: int | None
    next_before_uid: int | None
    cached_at: datetime
    messages: tuple[MessageSummary, ...]


@dataclass(frozen=True, slots=True)
class ReplyDraft:
    draft_id: str
    owner_user_id: int
    source_folder: str
    source_uid_validity: int
    source_uid: int
    source_message_id: str
    subject: str
    to_addresses: tuple[str, ...]
    cc_addresses: tuple[str, ...]
    body_text: str = field(repr=False)
    ai_provider: str
    ai_model: str
    send_state: SendState
    idempotency_key: str
    revision: int
    sending_started_at: datetime | None
    sent_at: datetime | None
    send_unknown_at: datetime | None
    remote_message_id: str
    last_send_error_code: str
    created_at: datetime
    updated_at: datetime


__all__ = [
    "ConnectionStatus",
    "MailboxConnection",
    "MailboxCredentials",
    "MailboxPage",
    "MessageSummary",
    "ReplyDraft",
    "SendState",
]
