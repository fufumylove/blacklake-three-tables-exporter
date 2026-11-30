"""Small background-only outbound adapter for a configured personal mailbox.

The interactive mailbox routes own drafts, CSRF and user confirmation.  A
systemd reminder job cannot use that HTTP boundary, so this module exposes only
the minimum transport needed by trusted background features:

* one explicitly configured sender owner;
* recipient addresses read from mailbox connections without their credentials;
* deterministic Message-IDs supplied by the caller's idempotency key.

It deliberately owns no retry policy or delivery ledger.  Callers must claim a
durable outbox record before invoking ``send_plaintext``.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import quote

from portal_tools.sqlite_readonly import (
    ImmutableSQLiteReadOnlyError,
    connect_immutable_read_only,
)

from .crypto import CredentialCipher
from .provider_263 import Mailbox263Config, Mailbox263Gateway, SendReplyResult
from .store import SCHEMA_VERSION, MailboxStore


class OutboundMailboxConfigurationError(RuntimeError):
    """The configured background sender is unavailable or unsafe to use."""


@dataclass(frozen=True, slots=True)
class OutboundMailboxConfig:
    db_path: Path
    mailbox_enabled: bool
    credential_key: str = field(repr=False)
    allowed_domains: tuple[str, ...]
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    timeout_seconds: float
    max_message_bytes: int
    sender_user_id: int


@dataclass(frozen=True, slots=True)
class OutboundSendReceipt:
    message_id: str
    accepted_recipients: tuple[str, ...]


class BackgroundMailboxSender:
    """Resolve one sender credential and send bounded plaintext messages."""

    def __init__(
        self,
        config: OutboundMailboxConfig,
        *,
        store_factory: Callable[[Path, CredentialCipher], MailboxStore] = MailboxStore,
        gateway_factory: Callable[[Mailbox263Config], Mailbox263Gateway] = Mailbox263Gateway,
    ) -> None:
        if not config.mailbox_enabled:
            raise OutboundMailboxConfigurationError("个人邮箱功能尚未启用。")
        if int(config.sender_user_id or 0) <= 0:
            raise OutboundMailboxConfigurationError("未配置包装提醒发件人用户 ID。")

        allowed_domains = tuple(
            dict.fromkeys(
                str(domain or "").strip().rstrip(".").lower()
                for domain in config.allowed_domains
                if str(domain or "").strip()
            )
        )
        if not allowed_domains:
            raise OutboundMailboxConfigurationError("未配置允许使用的公司邮箱域名。")

        try:
            cipher = CredentialCipher.from_key(config.credential_key)
            store = store_factory(Path(config.db_path), cipher)
            connection = store.get_connection(config.sender_user_id)
            credentials = store.load_credentials(config.sender_user_id)
        except Exception as exc:
            raise OutboundMailboxConfigurationError("包装提醒发件邮箱配置无法读取。") from exc
        if connection is None or credentials is None:
            raise OutboundMailboxConfigurationError("包装提醒发件人尚未连接个人邮箱。")
        if credentials.account_email.casefold() != connection.account_email.casefold():
            raise OutboundMailboxConfigurationError("包装提醒发件邮箱凭据与连接不一致。")

        sender_domain = _address_domain(connection.account_email)
        if sender_domain not in allowed_domains:
            raise OutboundMailboxConfigurationError("包装提醒发件邮箱不属于允许的公司域名。")

        try:
            gateway = gateway_factory(
                Mailbox263Config(
                    imap_host=config.imap_host,
                    imap_port=int(config.imap_port),
                    smtp_host=config.smtp_host,
                    smtp_port=int(config.smtp_port),
                    allowed_domain=sender_domain,
                    timeout_seconds=float(config.timeout_seconds),
                    max_message_bytes=int(config.max_message_bytes),
                )
            )
        except Exception as exc:
            raise OutboundMailboxConfigurationError("包装提醒发件服务器配置无效。") from exc

        self._store = store
        self._gateway = gateway
        self._allowed_domains = allowed_domains
        self._sender_user_id = int(config.sender_user_id)
        self._sender_email = connection.account_email
        self._authorization_code = credentials.authorization_code

    @property
    def sender_user_id(self) -> int:
        return self._sender_user_id

    @property
    def sender_email(self) -> str:
        return self._sender_email

    def recipient_address(self, owner_user_id: int) -> str | None:
        """Return a user's connected address without loading that user's secret."""

        try:
            owner = int(owner_user_id)
        except (TypeError, ValueError):
            return None
        if owner <= 0:
            return None
        connection = self._store.get_connection(owner)
        if connection is None:
            return None
        address = str(connection.account_email or "").strip()
        if not address or _address_domain(address) not in self._allowed_domains:
            return None
        return address

    def message_id_for(self, idempotency_key: str) -> str:
        return self._gateway.generate_message_id(
            self._sender_email,
            idempotency_key=idempotency_key,
        )

    def send_plaintext(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        idempotency_key: str,
        message_id: str | None = None,
        bcc: Sequence[str] = (),
    ) -> OutboundSendReceipt:
        fixed_message_id = message_id or self.message_id_for(idempotency_key)
        result: SendReplyResult = self._gateway.send_reply(
            self._sender_email,
            self._authorization_code,
            to=recipient,
            subject=subject,
            body_text=body,
            message_id=fixed_message_id,
            bcc=bcc,
        )
        return OutboundSendReceipt(
            message_id=result.message_id,
            accepted_recipients=tuple(result.accepted_recipients),
        )


def check_background_mailbox_sender_readiness(
    config: OutboundMailboxConfig,
    *,
    strict_read_only: bool = False,
) -> str:
    """Validate the configured sender through SQLite read-only mode.

    This preflight intentionally does not construct ``MailboxStore`` because
    that store owns schema creation and migration.  It also does not construct
    an SMTP gateway or open any network connection.
    """

    if not config.mailbox_enabled:
        raise OutboundMailboxConfigurationError("个人邮箱功能尚未启用。")
    try:
        sender_user_id = int(config.sender_user_id or 0)
    except (TypeError, ValueError) as exc:
        raise OutboundMailboxConfigurationError("包装提醒发件人用户 ID 无效。") from exc
    if sender_user_id <= 0:
        raise OutboundMailboxConfigurationError("未配置包装提醒发件人用户 ID。")
    allowed_domains = tuple(
        dict.fromkeys(
            str(domain or "").strip().rstrip(".").lower()
            for domain in config.allowed_domains
            if str(domain or "").strip()
        )
    )
    if not allowed_domains:
        raise OutboundMailboxConfigurationError("未配置允许使用的公司邮箱域名。")
    try:
        cipher = CredentialCipher.from_key(config.credential_key)
        # Constructing only the immutable config validates every endpoint and
        # limit without opening IMAP or SMTP.
        Mailbox263Config(
            imap_host=config.imap_host,
            imap_port=int(config.imap_port),
            smtp_host=config.smtp_host,
            smtp_port=int(config.smtp_port),
            allowed_domain=allowed_domains[0],
            timeout_seconds=float(config.timeout_seconds),
            max_message_bytes=int(config.max_message_bytes),
        )
    except Exception as exc:
        raise OutboundMailboxConfigurationError("包装提醒发件服务器配置无效。") from exc

    db_path = Path(config.db_path)
    try:
        linked = os.lstat(db_path)
    except OSError as exc:
        raise OutboundMailboxConfigurationError("包装提醒发件邮箱配置无法读取。") from exc
    if (
        not db_path.is_absolute()
        or stat.S_ISLNK(linked.st_mode)
        or not stat.S_ISREG(linked.st_mode)
        or linked.st_nlink != 1
    ):
        raise OutboundMailboxConfigurationError("包装提醒发件邮箱数据库不安全。")

    if strict_read_only:
        try:
            with connect_immutable_read_only(db_path, timeout=5) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA busy_timeout = 5000")
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version != SCHEMA_VERSION:
                    raise OutboundMailboxConfigurationError("包装提醒发件邮箱数据库版本不受支持。")
                row = connection.execute(
                    """
                    SELECT c.account_email, v.payload_version, v.encrypted_blob
                    FROM mailbox_connections c
                    JOIN mailbox_credentials v ON v.owner_user_id = c.owner_user_id
                    WHERE c.owner_user_id = ?
                    LIMIT 1
                    """,
                    (sender_user_id,),
                ).fetchone()
        except OutboundMailboxConfigurationError:
            raise
        except (ImmutableSQLiteReadOnlyError, sqlite3.Error, OSError, TypeError, ValueError) as exc:
            raise OutboundMailboxConfigurationError("包装提醒发件邮箱配置无法严格只读校验。") from exc
    else:
        uri_path = quote(str(db_path), safe="/")
        try:
            connection = sqlite3.connect(
                f"file:{uri_path}?mode=ro",
                uri=True,
                timeout=5,
            )
            try:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA busy_timeout = 5000")
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version != SCHEMA_VERSION:
                    raise OutboundMailboxConfigurationError("包装提醒发件邮箱数据库版本不受支持。")
                row = connection.execute(
                    """
                    SELECT c.account_email, v.payload_version, v.encrypted_blob
                    FROM mailbox_connections c
                    JOIN mailbox_credentials v ON v.owner_user_id = c.owner_user_id
                    WHERE c.owner_user_id = ?
                    LIMIT 1
                    """,
                    (sender_user_id,),
                ).fetchone()
            finally:
                connection.close()
        except OutboundMailboxConfigurationError:
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            raise OutboundMailboxConfigurationError("包装提醒发件邮箱配置无法读取。") from exc
    if row is None or int(row["payload_version"]) != 1:
        raise OutboundMailboxConfigurationError("包装提醒发件人尚未连接个人邮箱。")
    try:
        credentials = cipher.decrypt(bytes(row["encrypted_blob"]))
    except Exception as exc:
        raise OutboundMailboxConfigurationError("包装提醒发件邮箱凭据无法校验。") from exc
    sender_email = str(row["account_email"] or "").strip()
    if credentials.account_email.casefold() != sender_email.casefold():
        raise OutboundMailboxConfigurationError("包装提醒发件邮箱凭据与连接不一致。")
    if _address_domain(sender_email) not in allowed_domains:
        raise OutboundMailboxConfigurationError("包装提醒发件邮箱不属于允许的公司域名。")
    return sender_email


def _address_domain(address: object) -> str:
    raw = str(address or "").strip()
    if raw.count("@") != 1:
        return ""
    return raw.rsplit("@", 1)[1].rstrip(".").lower()


__all__ = [
    "BackgroundMailboxSender",
    "OutboundMailboxConfig",
    "OutboundMailboxConfigurationError",
    "OutboundSendReceipt",
    "check_background_mailbox_sender_readiness",
]
