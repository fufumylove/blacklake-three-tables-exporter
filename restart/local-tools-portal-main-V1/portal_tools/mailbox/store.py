"""SQLite persistence for personal mailbox connections and reply drafts."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path

from .crypto import CredentialCipher, CredentialIntegrityError
from .models import (
    ConnectionStatus,
    MailboxConnection,
    MailboxCredentials,
    MailboxPage,
    MessageSummary,
    ReplyDraft,
    SendState,
)


SCHEMA_VERSION = 2
DEFAULT_PROVIDER = "263"
DEFAULT_FOLDER = "INBOX"


class MailboxStoreError(RuntimeError):
    """Base class for mailbox persistence errors."""


class MailboxRecordNotFoundError(MailboxStoreError):
    """The requested owner, message, or draft does not exist."""


class DraftTransitionError(MailboxStoreError):
    """A draft state transition was rejected by the durable state machine."""

    def __init__(self, current: SendState, target: SendState) -> None:
        self.current = current
        self.target = target
        super().__init__(f"草稿不能从 {current.value} 转换为 {target.value}。")


class DraftRevisionConflictError(MailboxStoreError):
    """The caller attempted to overwrite a newer draft revision."""


class MailboxConnectionChangedError(MailboxStoreError):
    """A stale request tried to write state for a replaced mailbox account."""


class MailboxUnresolvedSendError(MailboxStoreError):
    """A destructive account operation was blocked by an uncertain send."""


class MailboxSchemaVersionError(MailboxStoreError):
    """The database was created by a newer, unsupported application version."""


def mailbox_db_path(runtime_dir: Path) -> Path:
    """Return the feature-owned database path below ``PORTAL_RUNTIME_DIR``."""

    return Path(runtime_dir) / "mailbox" / "mailbox.db"


def _secure_store_parent(db_path: Path) -> None:
    """Create and lock down the feature-owned directory without following a link."""

    if not db_path.is_absolute():
        raise MailboxStoreError("邮箱数据库必须使用绝对路径。")
    parent = db_path.parent
    try:
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        linked_before_open = os.lstat(parent)
        normalized_parent = Path(os.path.abspath(parent))
        if normalized_parent == Path(normalized_parent.anchor):
            raise MailboxStoreError("邮箱数据库不能直接使用文件系统根目录。")
        if stat.S_ISLNK(linked_before_open.st_mode):
            raise MailboxStoreError("邮箱数据库目录不能是符号链接。")
        if linked_before_open.st_mode & stat.S_ISVTX:
            raise MailboxStoreError("邮箱数据库不能直接使用共享临时目录。")
        flags = os.O_RDONLY
        flags |= getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(parent, flags)
    except (FileExistsError, NotADirectoryError, OSError) as exc:
        raise MailboxStoreError("邮箱数据库目录不安全或无法访问。") from exc
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISDIR(details.st_mode):
            raise MailboxStoreError("邮箱数据库目录必须是普通目录。")
        os.fchmod(descriptor, 0o700)
        linked = os.lstat(parent)
        if stat.S_ISLNK(linked.st_mode) or not stat.S_ISDIR(linked.st_mode):
            raise MailboxStoreError("邮箱数据库目录不能是符号链接。")
        if (linked.st_dev, linked.st_ino) != (details.st_dev, details.st_ino):
            raise MailboxStoreError("邮箱数据库目录在打开期间发生变化。")
    except OSError as exc:
        raise MailboxStoreError("邮箱数据库目录安全检查失败。") from exc
    finally:
        os.close(descriptor)


def _secure_store_file(db_path: Path) -> tuple[int, int]:
    """Create/check the SQLite file with no-follow, inode and hard-link guards."""

    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(db_path, flags, 0o600)
    except (NotADirectoryError, OSError) as exc:
        raise MailboxStoreError("邮箱数据库文件不安全或无法访问。") from exc
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise MailboxStoreError("邮箱数据库必须是单链接普通文件。")
        os.fchmod(descriptor, 0o600)
        linked = os.lstat(db_path)
        if stat.S_ISLNK(linked.st_mode) or not stat.S_ISREG(linked.st_mode):
            raise MailboxStoreError("邮箱数据库不能是符号链接。")
        if linked.st_nlink != 1:
            raise MailboxStoreError("邮箱数据库不能使用硬链接。")
        if (linked.st_dev, linked.st_ino) != (details.st_dev, details.st_ino):
            raise MailboxStoreError("邮箱数据库文件在打开期间发生变化。")
        return details.st_dev, details.st_ino
    except OSError as exc:
        raise MailboxStoreError("邮箱数据库文件安全检查失败。") from exc
    finally:
        os.close(descriptor)


def _connect(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    _secure_store_parent(path)
    expected_identity = _secure_store_file(path)
    connection = sqlite3.connect(str(path), timeout=15)
    try:
        linked = os.lstat(path)
        if stat.S_ISLNK(linked.st_mode) or not stat.S_ISREG(linked.st_mode):
            raise MailboxStoreError("邮箱数据库在连接期间发生变化。")
        if linked.st_nlink != 1:
            raise MailboxStoreError("邮箱数据库不能使用硬链接。")
        if (linked.st_dev, linked.st_ino) != expected_identity:
            raise MailboxStoreError("邮箱数据库在连接期间被替换。")
    except MailboxStoreError:
        connection.close()
        raise
    except OSError as exc:
        connection.close()
        raise MailboxStoreError("邮箱数据库连接安全检查失败。") from exc
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 15000")
    connection.execute("PRAGMA secure_delete = ON")
    return connection


def _migrate_to_v1(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS mailbox_connections (
            owner_user_id INTEGER PRIMARY KEY,
            provider TEXT NOT NULL,
            account_email TEXT NOT NULL COLLATE NOCASE,
            display_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'disconnected'
                CHECK (status IN ('disconnected', 'checking', 'connected', 'syncing', 'error', 'auth_failed')),
            unread_count INTEGER NOT NULL DEFAULT 0 CHECK (unread_count >= 0),
            status_changed_at REAL NOT NULL,
            last_sync_started_at REAL,
            last_sync_completed_at REAL,
            last_successful_sync_at REAL,
            last_error_code TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mailbox_credentials (
            owner_user_id INTEGER PRIMARY KEY
                REFERENCES mailbox_connections(owner_user_id) ON DELETE CASCADE,
            payload_version INTEGER NOT NULL,
            encrypted_blob BLOB NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mailbox_message_summaries (
            owner_user_id INTEGER NOT NULL
                REFERENCES mailbox_connections(owner_user_id) ON DELETE CASCADE,
            folder TEXT NOT NULL,
            uid_validity INTEGER NOT NULL CHECK (uid_validity > 0),
            remote_uid INTEGER NOT NULL CHECK (remote_uid > 0),
            message_id TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            sender_address TEXT NOT NULL DEFAULT '',
            received_at REAL,
            is_unread INTEGER NOT NULL DEFAULT 0 CHECK (is_unread IN (0, 1)),
            has_attachments INTEGER NOT NULL DEFAULT 0 CHECK (has_attachments IN (0, 1)),
            size_bytes INTEGER NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
            cached_at REAL NOT NULL,
            PRIMARY KEY (owner_user_id, folder, uid_validity, remote_uid)
        );

        CREATE INDEX IF NOT EXISTS idx_mailbox_summaries_recent
            ON mailbox_message_summaries(owner_user_id, folder, received_at DESC, remote_uid DESC);
        CREATE INDEX IF NOT EXISTS idx_mailbox_summaries_unread
            ON mailbox_message_summaries(owner_user_id, folder, is_unread, received_at DESC);

        CREATE TABLE IF NOT EXISTS mailbox_reply_drafts (
            draft_id TEXT PRIMARY KEY,
            owner_user_id INTEGER NOT NULL
                REFERENCES mailbox_connections(owner_user_id) ON DELETE CASCADE,
            source_folder TEXT NOT NULL,
            source_uid_validity INTEGER NOT NULL CHECK (source_uid_validity > 0),
            source_uid INTEGER NOT NULL CHECK (source_uid > 0),
            source_message_id TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            to_addresses_json TEXT NOT NULL,
            cc_addresses_json TEXT NOT NULL DEFAULT '[]',
            body_text TEXT NOT NULL,
            ai_provider TEXT NOT NULL DEFAULT '',
            ai_model TEXT NOT NULL DEFAULT '',
            send_state TEXT NOT NULL DEFAULT 'draft'
                CHECK (send_state IN ('draft', 'sending', 'sent', 'send_unknown')),
            idempotency_key TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
            sending_started_at REAL,
            sent_at REAL,
            send_unknown_at REAL,
            remote_message_id TEXT NOT NULL DEFAULT '',
            last_send_error_code TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE (owner_user_id, idempotency_key)
        );

        CREATE INDEX IF NOT EXISTS idx_mailbox_drafts_owner_state
            ON mailbox_reply_drafts(owner_user_id, send_state, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_mailbox_drafts_source
            ON mailbox_reply_drafts(owner_user_id, source_folder, source_uid_validity, source_uid);
        """
    )


def _migrate_to_v2(connection: sqlite3.Connection) -> None:
    """Persist only the cursor chain and header membership of fetched pages."""

    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS mailbox_cached_pages (
            owner_user_id INTEGER NOT NULL
                REFERENCES mailbox_connections(owner_user_id) ON DELETE CASCADE,
            folder TEXT NOT NULL,
            page_number INTEGER NOT NULL CHECK (page_number > 0),
            uid_validity INTEGER NOT NULL CHECK (uid_validity > 0),
            requested_before_uid INTEGER,
            next_before_uid INTEGER,
            cached_at REAL NOT NULL,
            PRIMARY KEY (owner_user_id, folder, page_number)
        );

        CREATE TABLE IF NOT EXISTS mailbox_cached_page_items (
            owner_user_id INTEGER NOT NULL,
            folder TEXT NOT NULL,
            page_number INTEGER NOT NULL,
            remote_uid INTEGER NOT NULL CHECK (remote_uid > 0),
            position INTEGER NOT NULL CHECK (position >= 0),
            PRIMARY KEY (owner_user_id, folder, page_number, remote_uid),
            FOREIGN KEY (owner_user_id, folder, page_number)
                REFERENCES mailbox_cached_pages(owner_user_id, folder, page_number)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_mailbox_cached_page_items_position
            ON mailbox_cached_page_items(owner_user_id, folder, page_number, position);
        """
    )


def ensure_store(db_path: Path) -> Path:
    """Create or migrate the mailbox database to the supported schema."""

    path = Path(db_path)
    with _connect(path) as connection:
        current = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if current > SCHEMA_VERSION:
            raise MailboxSchemaVersionError(
                f"邮箱数据库版本 {current} 高于当前支持版本 {SCHEMA_VERSION}。"
            )
        if current < 1:
            _migrate_to_v1(connection)
            connection.execute("PRAGMA user_version = 1")
            current = 1
        if current < 2:
            _migrate_to_v2(connection)
            connection.execute("PRAGMA user_version = 2")
    return path


def _owner_id(value: int) -> int:
    if isinstance(value, bool):
        raise ValueError("owner_user_id 无效。")
    owner_user_id = int(value)
    if owner_user_id <= 0:
        raise ValueError("owner_user_id 必须为正整数。")
    return owner_user_id


def _bounded_text(
    value: object,
    *,
    label: str,
    limit: int,
    required: bool = False,
    strip: bool = True,
) -> str:
    text = str(value or "")
    if strip:
        text = text.strip()
    if required and not text:
        raise ValueError(f"{label}不能为空。")
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符。")
    return text


def _email(value: object, *, label: str = "邮箱地址") -> str:
    address = _bounded_text(value, label=label, limit=320, required=True)
    if address.count("@") != 1 or any(char.isspace() for char in address):
        raise ValueError(f"{label}格式无效。")
    return address


def _positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label}无效。")
    number = int(value)
    if number <= 0:
        raise ValueError(f"{label}必须为正整数。")
    return number


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _epoch(value: datetime | None) -> float | None:
    return None if value is None else _utc(value).timestamp()


def _from_epoch(value: object) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(float(value), tz=timezone.utc)


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _json_addresses(value: Iterable[str], *, label: str, required: bool = False) -> str:
    addresses: list[str] = []
    seen: set[str] = set()
    for item in value:
        address = _email(item, label=label)
        folded = address.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        addresses.append(address)
    if required and not addresses:
        raise ValueError(f"{label}不能为空。")
    if len(addresses) > 100:
        raise ValueError(f"{label}数量不能超过 100。")
    return json.dumps(addresses, ensure_ascii=False, separators=(",", ":"))


def _addresses_from_json(value: object) -> tuple[str, ...]:
    try:
        payload = json.loads(str(value or "[]"))
    except json.JSONDecodeError as exc:
        raise MailboxStoreError("草稿收件人数据已损坏。") from exc
    if not isinstance(payload, list) or not all(isinstance(item, str) for item in payload):
        raise MailboxStoreError("草稿收件人数据已损坏。")
    return tuple(payload)


def _connection_from_row(row: sqlite3.Row | None) -> MailboxConnection | None:
    if row is None:
        return None
    return MailboxConnection(
        owner_user_id=int(row["owner_user_id"]),
        provider=str(row["provider"]),
        account_email=str(row["account_email"]),
        display_name=str(row["display_name"]),
        status=ConnectionStatus(str(row["status"])),
        unread_count=int(row["unread_count"]),
        status_changed_at=_from_epoch(row["status_changed_at"]),  # type: ignore[arg-type]
        last_sync_started_at=_from_epoch(row["last_sync_started_at"]),
        last_sync_completed_at=_from_epoch(row["last_sync_completed_at"]),
        last_successful_sync_at=_from_epoch(row["last_successful_sync_at"]),
        last_error_code=str(row["last_error_code"]),
        created_at=_from_epoch(row["created_at"]),  # type: ignore[arg-type]
        updated_at=_from_epoch(row["updated_at"]),  # type: ignore[arg-type]
        has_credentials=bool(row["has_credentials"]),
    )


def _summary_from_row(row: sqlite3.Row | None) -> MessageSummary | None:
    if row is None:
        return None
    return MessageSummary(
        owner_user_id=int(row["owner_user_id"]),
        folder=str(row["folder"]),
        uid_validity=int(row["uid_validity"]),
        remote_uid=int(row["remote_uid"]),
        message_id=str(row["message_id"]),
        subject=str(row["subject"]),
        sender_name=str(row["sender_name"]),
        sender_address=str(row["sender_address"]),
        received_at=_from_epoch(row["received_at"]),
        is_unread=bool(row["is_unread"]),
        has_attachments=bool(row["has_attachments"]),
        size_bytes=int(row["size_bytes"]),
        cached_at=_from_epoch(row["cached_at"]),  # type: ignore[arg-type]
    )


def _page_from_row(
    row: sqlite3.Row | None,
    messages: Sequence[MessageSummary],
) -> MailboxPage | None:
    if row is None:
        return None
    return MailboxPage(
        owner_user_id=int(row["owner_user_id"]),
        folder=str(row["folder"]),
        page_number=int(row["page_number"]),
        uid_validity=int(row["uid_validity"]),
        requested_before_uid=(
            int(row["requested_before_uid"])
            if row["requested_before_uid"] is not None
            else None
        ),
        next_before_uid=(
            int(row["next_before_uid"])
            if row["next_before_uid"] is not None
            else None
        ),
        cached_at=_from_epoch(row["cached_at"]),  # type: ignore[arg-type]
        messages=tuple(messages),
    )


def _draft_from_row(row: sqlite3.Row | None) -> ReplyDraft | None:
    if row is None:
        return None
    return ReplyDraft(
        draft_id=str(row["draft_id"]),
        owner_user_id=int(row["owner_user_id"]),
        source_folder=str(row["source_folder"]),
        source_uid_validity=int(row["source_uid_validity"]),
        source_uid=int(row["source_uid"]),
        source_message_id=str(row["source_message_id"]),
        subject=str(row["subject"]),
        to_addresses=_addresses_from_json(row["to_addresses_json"]),
        cc_addresses=_addresses_from_json(row["cc_addresses_json"]),
        body_text=str(row["body_text"]),
        ai_provider=str(row["ai_provider"]),
        ai_model=str(row["ai_model"]),
        send_state=SendState(str(row["send_state"])),
        idempotency_key=str(row["idempotency_key"]),
        revision=int(row["revision"]),
        sending_started_at=_from_epoch(row["sending_started_at"]),
        sent_at=_from_epoch(row["sent_at"]),
        send_unknown_at=_from_epoch(row["send_unknown_at"]),
        remote_message_id=str(row["remote_message_id"]),
        last_send_error_code=str(row["last_send_error_code"]),
        created_at=_from_epoch(row["created_at"]),  # type: ignore[arg-type]
        updated_at=_from_epoch(row["updated_at"]),  # type: ignore[arg-type]
    )


class MailboxStore:
    """Owner-scoped mailbox persistence with an explicitly supplied cipher."""

    def __init__(self, db_path: Path, credential_cipher: CredentialCipher) -> None:
        if not isinstance(credential_cipher, CredentialCipher):
            raise TypeError("credential_cipher 必须是 CredentialCipher。")
        self.db_path = ensure_store(Path(db_path))
        self._credential_cipher = credential_cipher

    def configure_connection(
        self,
        *,
        owner_user_id: int,
        account_email: str,
        display_name: str = "",
        provider: str = DEFAULT_PROVIDER,
    ) -> MailboxConnection:
        owner = _owner_id(owner_user_id)
        account = _email(account_email)
        name = _bounded_text(display_name, label="邮箱显示名称", limit=120)
        provider_name = _bounded_text(provider, label="邮箱服务商", limit=32, required=True)
        now = _now().timestamp()
        with _connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT provider, account_email FROM mailbox_connections WHERE owner_user_id = ?",
                (owner,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO mailbox_connections (
                        owner_user_id, provider, account_email, display_name, status,
                        unread_count, status_changed_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        owner,
                        provider_name,
                        account,
                        name,
                        ConnectionStatus.DISCONNECTED.value,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                identity_changed = (
                    str(existing["provider"]).casefold() != provider_name.casefold()
                    or str(existing["account_email"]).casefold() != account.casefold()
                )
                if identity_changed:
                    unresolved = connection.execute(
                        """
                        SELECT EXISTS(
                            SELECT 1 FROM mailbox_reply_drafts
                            WHERE owner_user_id = ? AND send_state IN (?, ?)
                        )
                        """,
                        (
                            owner,
                            SendState.SENDING.value,
                            SendState.SEND_UNKNOWN.value,
                        ),
                    ).fetchone()[0]
                    if unresolved:
                        raise MailboxUnresolvedSendError(
                            "存在发送中或发送结果不确定的邮件，"
                            "不能切换邮箱账号。"
                        )
                    connection.execute(
                        "DELETE FROM mailbox_credentials WHERE owner_user_id = ?", (owner,)
                    )
                    connection.execute(
                        "DELETE FROM mailbox_message_summaries WHERE owner_user_id = ?", (owner,)
                    )
                    connection.execute(
                        "DELETE FROM mailbox_reply_drafts WHERE owner_user_id = ?", (owner,)
                    )
                    connection.execute(
                        """
                        UPDATE mailbox_connections
                        SET provider = ?, account_email = ?, display_name = ?,
                            status = ?, unread_count = 0, status_changed_at = ?,
                            last_sync_started_at = NULL, last_sync_completed_at = NULL,
                            last_successful_sync_at = NULL, last_error_code = '', updated_at = ?
                        WHERE owner_user_id = ?
                        """,
                        (
                            provider_name,
                            account,
                            name,
                            ConnectionStatus.DISCONNECTED.value,
                            now,
                            now,
                            owner,
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE mailbox_connections
                        SET display_name = ?, updated_at = ?
                        WHERE owner_user_id = ?
                        """,
                        (name, now, owner),
                    )
        return self._require_connection(owner)

    def get_connection(self, owner_user_id: int) -> MailboxConnection | None:
        owner = _owner_id(owner_user_id)
        with _connect(self.db_path) as connection:
            row = connection.execute(
                """
                SELECT c.*,
                       EXISTS(
                           SELECT 1 FROM mailbox_credentials v
                           WHERE v.owner_user_id = c.owner_user_id
                       ) AS has_credentials
                FROM mailbox_connections c
                WHERE c.owner_user_id = ?
                """,
                (owner,),
            ).fetchone()
        return _connection_from_row(row)

    def _require_connection(self, owner_user_id: int) -> MailboxConnection:
        item = self.get_connection(owner_user_id)
        if item is None:
            raise MailboxRecordNotFoundError("当前用户尚未配置邮箱连接。")
        return item

    def _raise_connection_write_failure(
        self,
        owner_user_id: int,
        expected_account_email: str | None,
    ) -> None:
        current = self.get_connection(owner_user_id)
        if current is None:
            raise MailboxRecordNotFoundError("当前用户尚未配置邮箱连接。")
        if (
            expected_account_email is not None
            and current.account_email.casefold() != expected_account_email.casefold()
        ):
            raise MailboxConnectionChangedError(
                "邮箱连接已切换，已丢弃旧账号请求的写入结果。"
            )
        raise MailboxStoreError("邮箱连接状态写入未生效。")

    def delete_connection(
        self,
        owner_user_id: int,
        *,
        expected_account_email: str | None = None,
    ) -> bool:
        owner = _owner_id(owner_user_id)
        expected_account = (
            _email(expected_account_email, label="预期邮箱账号")
            if expected_account_email is not None
            else None
        )
        account_clause = "AND account_email = ? COLLATE NOCASE" if expected_account else ""
        parameters: list[object] = [owner]
        if expected_account is not None:
            parameters.append(expected_account)
        parameters.extend(
            (SendState.SENDING.value, SendState.SEND_UNKNOWN.value)
        )
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                f"""
                DELETE FROM mailbox_connections
                WHERE owner_user_id = ? {account_clause}
                  AND NOT EXISTS(
                      SELECT 1 FROM mailbox_reply_drafts d
                      WHERE d.owner_user_id = mailbox_connections.owner_user_id
                        AND d.send_state IN (?, ?)
                  )
                """,
                parameters,
            )
            if cursor.rowcount != 1:
                existing = connection.execute(
                    """
                    SELECT account_email,
                           EXISTS(
                               SELECT 1 FROM mailbox_reply_drafts d
                               WHERE d.owner_user_id = mailbox_connections.owner_user_id
                                 AND d.send_state IN (?, ?)
                           ) AS has_unresolved
                    FROM mailbox_connections
                    WHERE owner_user_id = ?
                    """,
                    (
                        SendState.SENDING.value,
                        SendState.SEND_UNKNOWN.value,
                        owner,
                    ),
                ).fetchone()
                if existing is None:
                    return False
                if (
                    expected_account is not None
                    and str(existing["account_email"]).casefold()
                    != expected_account.casefold()
                ):
                    return False
                if bool(existing["has_unresolved"]):
                    raise MailboxUnresolvedSendError(
                        "存在发送中或发送结果不确定的邮件，不能断开邮箱。"
                    )
                raise MailboxStoreError("邮箱连接删除未生效。")
        return cursor.rowcount == 1

    def set_connection_status(
        self,
        owner_user_id: int,
        status: ConnectionStatus,
        *,
        error_code: str = "",
    ) -> MailboxConnection:
        owner = _owner_id(owner_user_id)
        next_status = ConnectionStatus(status)
        error = _bounded_text(error_code, label="邮箱错误代码", limit=80)
        now = _now().timestamp()
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                """
                UPDATE mailbox_connections
                SET status = ?, status_changed_at = ?, last_error_code = ?, updated_at = ?
                WHERE owner_user_id = ?
                """,
                (next_status.value, now, error, now, owner),
            )
        if cursor.rowcount != 1:
            raise MailboxRecordNotFoundError("当前用户尚未配置邮箱连接。")
        return self._require_connection(owner)

    def record_sync_started(
        self,
        owner_user_id: int,
        *,
        expected_account_email: str | None = None,
    ) -> MailboxConnection:
        owner = _owner_id(owner_user_id)
        expected_account = (
            _email(expected_account_email, label="预期邮箱账号")
            if expected_account_email is not None
            else None
        )
        account_clause = "AND account_email = ? COLLATE NOCASE" if expected_account else ""
        now = _now().timestamp()
        parameters: list[object] = [
            ConnectionStatus.SYNCING.value,
            now,
            now,
            now,
            owner,
        ]
        if expected_account is not None:
            parameters.append(expected_account)
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                f"""
                UPDATE mailbox_connections
                SET status = ?, status_changed_at = ?, last_sync_started_at = ?,
                    last_error_code = '', updated_at = ?
                WHERE owner_user_id = ? {account_clause}
                """,
                parameters,
            )
        if cursor.rowcount != 1:
            self._raise_connection_write_failure(owner, expected_account)
        return self._require_connection(owner)

    def record_sync_success(
        self,
        owner_user_id: int,
        *,
        unread_count: int,
        expected_account_email: str | None = None,
    ) -> MailboxConnection:
        owner = _owner_id(owner_user_id)
        expected_account = (
            _email(expected_account_email, label="预期邮箱账号")
            if expected_account_email is not None
            else None
        )
        account_clause = "AND account_email = ? COLLATE NOCASE" if expected_account else ""
        unread = int(unread_count)
        if unread < 0:
            raise ValueError("未读邮件数不能为负数。")
        now = _now().timestamp()
        parameters: list[object] = [
            ConnectionStatus.CONNECTED.value,
            unread,
            now,
            now,
            now,
            now,
            owner,
        ]
        if expected_account is not None:
            parameters.append(expected_account)
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                f"""
                UPDATE mailbox_connections
                SET status = ?, unread_count = ?, status_changed_at = ?,
                    last_sync_completed_at = ?, last_successful_sync_at = ?,
                    last_error_code = '', updated_at = ?
                WHERE owner_user_id = ? {account_clause}
                """,
                parameters,
            )
        if cursor.rowcount != 1:
            self._raise_connection_write_failure(owner, expected_account)
        return self._require_connection(owner)

    def record_sync_failure(
        self,
        owner_user_id: int,
        *,
        error_code: str,
        auth_failed: bool = False,
        expected_account_email: str | None = None,
    ) -> MailboxConnection:
        owner = _owner_id(owner_user_id)
        expected_account = (
            _email(expected_account_email, label="预期邮箱账号")
            if expected_account_email is not None
            else None
        )
        account_clause = "AND account_email = ? COLLATE NOCASE" if expected_account else ""
        error = _bounded_text(
            error_code, label="邮箱错误代码", limit=80, required=True
        )
        status = ConnectionStatus.AUTH_FAILED if auth_failed else ConnectionStatus.ERROR
        now = _now().timestamp()
        parameters: list[object] = [status.value, now, now, error, now, owner]
        if expected_account is not None:
            parameters.append(expected_account)
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                f"""
                UPDATE mailbox_connections
                SET status = ?, status_changed_at = ?, last_sync_completed_at = ?,
                    last_error_code = ?, updated_at = ?
                WHERE owner_user_id = ? {account_clause}
                """,
                parameters,
            )
        if cursor.rowcount != 1:
            self._raise_connection_write_failure(owner, expected_account)
        return self._require_connection(owner)

    def store_credentials(
        self,
        owner_user_id: int,
        credentials: MailboxCredentials,
    ) -> None:
        owner = _owner_id(owner_user_id)
        credential_email = _email(credentials.account_email)
        encrypted_blob = self._credential_cipher.encrypt(
            MailboxCredentials(
                account_email=credential_email,
                authorization_code=credentials.authorization_code,
            )
        )
        now = _now().timestamp()
        with _connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection_row = connection.execute(
                "SELECT account_email FROM mailbox_connections WHERE owner_user_id = ?",
                (owner,),
            ).fetchone()
            if connection_row is None:
                raise MailboxRecordNotFoundError("当前用户尚未配置邮箱连接。")
            if (
                str(connection_row["account_email"]).casefold()
                != credential_email.casefold()
            ):
                raise MailboxConnectionChangedError(
                    "邮箱连接已切换，已丢弃旧账号的凭据写入。"
                )
            connection.execute(
                """
                INSERT INTO mailbox_credentials (
                    owner_user_id, payload_version, encrypted_blob, updated_at
                ) VALUES (?, 1, ?, ?)
                ON CONFLICT(owner_user_id) DO UPDATE SET
                    payload_version = excluded.payload_version,
                    encrypted_blob = excluded.encrypted_blob,
                    updated_at = excluded.updated_at
                """,
                (owner, sqlite3.Binary(encrypted_blob), now),
            )

    def load_credentials(self, owner_user_id: int) -> MailboxCredentials | None:
        owner = _owner_id(owner_user_id)
        with _connect(self.db_path) as connection:
            row = connection.execute(
                """
                SELECT c.account_email, v.payload_version, v.encrypted_blob
                FROM mailbox_credentials v
                JOIN mailbox_connections c ON c.owner_user_id = v.owner_user_id
                WHERE v.owner_user_id = ?
                """,
                (owner,),
            ).fetchone()
        if row is None:
            return None
        if int(row["payload_version"]) != 1:
            raise CredentialIntegrityError("邮箱凭据版本不受支持。")
        credentials = self._credential_cipher.decrypt(bytes(row["encrypted_blob"]))
        if credentials.account_email.casefold() != str(row["account_email"]).casefold():
            raise CredentialIntegrityError("邮箱凭据与当前连接不匹配。")
        return credentials

    def clear_credentials(self, owner_user_id: int) -> bool:
        owner = _owner_id(owner_user_id)
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                "DELETE FROM mailbox_credentials WHERE owner_user_id = ?", (owner,)
            )
        return cursor.rowcount == 1

    def replace_message_summaries(
        self,
        owner_user_id: int,
        *,
        folder: str,
        uid_validity: int,
        summaries: Iterable[MessageSummary],
        expected_account_email: str | None = None,
    ) -> int:
        owner = _owner_id(owner_user_id)
        expected_account = (
            _email(expected_account_email, label="预期邮箱账号")
            if expected_account_email is not None
            else None
        )
        folder_name = _bounded_text(folder, label="邮箱文件夹", limit=255, required=True)
        validity = _positive_int(uid_validity, label="UIDVALIDITY")
        items = tuple(summaries)
        for item in items:
            if _owner_id(item.owner_user_id) != owner:
                raise ValueError("邮件摘要 owner_user_id 与目标用户不一致。")
            if item.folder != folder_name or int(item.uid_validity) != validity:
                raise ValueError("邮件摘要文件夹或 UIDVALIDITY 与目标缓存不一致。")
        with _connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection_row = connection.execute(
                "SELECT account_email FROM mailbox_connections WHERE owner_user_id = ?",
                (owner,),
            ).fetchone()
            if connection_row is None:
                raise MailboxRecordNotFoundError("当前用户尚未配置邮箱连接。")
            current_account = str(connection_row["account_email"])
            if (
                expected_account is not None
                and current_account.casefold() != expected_account.casefold()
            ):
                raise MailboxConnectionChangedError(
                    "邮箱连接已切换，已丢弃旧账号请求的邮件摘要。"
                )
            connection.execute(
                "DELETE FROM mailbox_message_summaries WHERE owner_user_id = ? AND folder = ?",
                (owner, folder_name),
            )
            connection.execute(
                "DELETE FROM mailbox_cached_pages WHERE owner_user_id = ? AND folder = ?",
                (owner, folder_name),
            )
            connection.executemany(
                """
                INSERT INTO mailbox_message_summaries (
                    owner_user_id, folder, uid_validity, remote_uid, message_id, subject,
                    sender_name, sender_address, received_at, is_unread,
                    has_attachments, size_bytes, cached_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [self._summary_values(item) for item in items],
            )
        return len(items)

    def replace_message_page(
        self,
        owner_user_id: int,
        *,
        folder: str,
        page_number: int,
        uid_validity: int,
        requested_before_uid: int | None,
        next_before_uid: int | None,
        summaries: Iterable[MessageSummary],
        expected_account_email: str | None = None,
        reset_history: bool = False,
    ) -> MailboxPage:
        """Atomically cache one header-only IMAP page and its continuation.

        The first-page refresh resets the cursor chain.  Loading an older page
        only replaces that page and pages after it, so a stale continuation can
        never be used to silently blend two remote inbox generations.
        """

        owner = _owner_id(owner_user_id)
        folder_name = _bounded_text(folder, label="邮箱文件夹", limit=255, required=True)
        page = _positive_int(page_number, label="邮件页码")
        if page > 10_000:
            raise ValueError("邮件页码超出安全范围。")
        validity = _positive_int(uid_validity, label="UIDVALIDITY")
        requested_cursor = (
            _positive_int(requested_before_uid, label="邮件翻页游标")
            if requested_before_uid is not None
            else None
        )
        next_cursor = (
            _positive_int(next_before_uid, label="邮件翻页游标")
            if next_before_uid is not None
            else None
        )
        if page == 1 and requested_cursor is not None:
            raise ValueError("第一页不能携带历史邮件游标。")
        if page > 1 and requested_cursor is None:
            raise ValueError("历史邮件页必须携带翻页游标。")
        expected_account = (
            _email(expected_account_email, label="预期邮箱账号")
            if expected_account_email is not None
            else None
        )
        items = tuple(summaries)
        for item in items:
            if _owner_id(item.owner_user_id) != owner:
                raise ValueError("邮件摘要 owner_user_id 与目标用户不一致。")
            if item.folder != folder_name or int(item.uid_validity) != validity:
                raise ValueError("邮件摘要文件夹或 UIDVALIDITY 与目标缓存不一致。")
        now = _now()
        with _connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection_row = connection.execute(
                "SELECT account_email FROM mailbox_connections WHERE owner_user_id = ?",
                (owner,),
            ).fetchone()
            if connection_row is None:
                raise MailboxRecordNotFoundError("当前用户尚未配置邮箱连接。")
            current_account = str(connection_row["account_email"])
            if (
                expected_account is not None
                and current_account.casefold() != expected_account.casefold()
            ):
                raise MailboxConnectionChangedError(
                    "邮箱连接已切换，已丢弃旧账号请求的邮件摘要。"
                )
            existing_validity = connection.execute(
                """
                SELECT uid_validity FROM mailbox_cached_pages
                WHERE owner_user_id = ? AND folder = ? LIMIT 1
                """,
                (owner, folder_name),
            ).fetchone()
            if existing_validity is not None and int(existing_validity["uid_validity"]) != validity:
                reset_history = True
            if reset_history:
                connection.execute(
                    "DELETE FROM mailbox_cached_pages WHERE owner_user_id = ? AND folder = ?",
                    (owner, folder_name),
                )
                connection.execute(
                    "DELETE FROM mailbox_message_summaries WHERE owner_user_id = ? AND folder = ?",
                    (owner, folder_name),
                )
            else:
                connection.execute(
                    """
                    DELETE FROM mailbox_cached_pages
                    WHERE owner_user_id = ? AND folder = ? AND page_number >= ?
                    """,
                    (owner, folder_name, page),
                )
            connection.executemany(
                """
                INSERT INTO mailbox_message_summaries (
                    owner_user_id, folder, uid_validity, remote_uid, message_id, subject,
                    sender_name, sender_address, received_at, is_unread,
                    has_attachments, size_bytes, cached_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_user_id, folder, uid_validity, remote_uid) DO UPDATE SET
                    message_id = excluded.message_id,
                    subject = excluded.subject,
                    sender_name = excluded.sender_name,
                    sender_address = excluded.sender_address,
                    received_at = excluded.received_at,
                    is_unread = excluded.is_unread,
                    has_attachments = excluded.has_attachments,
                    size_bytes = excluded.size_bytes,
                    cached_at = excluded.cached_at
                """,
                [self._summary_values(item) for item in items],
            )
            connection.execute(
                """
                INSERT INTO mailbox_cached_pages (
                    owner_user_id, folder, page_number, uid_validity,
                    requested_before_uid, next_before_uid, cached_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    owner,
                    folder_name,
                    page,
                    validity,
                    requested_cursor,
                    next_cursor,
                    _epoch(now),
                ),
            )
            connection.executemany(
                """
                INSERT INTO mailbox_cached_page_items (
                    owner_user_id, folder, page_number, remote_uid, position
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (owner, folder_name, page, int(item.remote_uid), position)
                    for position, item in enumerate(items)
                ],
            )
            connection.execute(
                """
                DELETE FROM mailbox_message_summaries AS summary
                WHERE summary.owner_user_id = ? AND summary.folder = ?
                  AND NOT EXISTS (
                    SELECT 1
                    FROM mailbox_cached_page_items AS item
                    JOIN mailbox_cached_pages AS cached_page
                      ON cached_page.owner_user_id = item.owner_user_id
                     AND cached_page.folder = item.folder
                     AND cached_page.page_number = item.page_number
                    WHERE item.owner_user_id = summary.owner_user_id
                      AND item.folder = summary.folder
                      AND cached_page.uid_validity = summary.uid_validity
                      AND item.remote_uid = summary.remote_uid
                  )
                """,
                (owner, folder_name),
            )
        return MailboxPage(
            owner_user_id=owner,
            folder=folder_name,
            page_number=page,
            uid_validity=validity,
            requested_before_uid=requested_cursor,
            next_before_uid=next_cursor,
            cached_at=now,
            messages=items,
        )

    def get_message_page(
        self,
        owner_user_id: int,
        *,
        folder: str = DEFAULT_FOLDER,
        page_number: int = 1,
    ) -> MailboxPage | None:
        """Return one already fetched page without any remote mailbox access."""

        owner = _owner_id(owner_user_id)
        folder_name = _bounded_text(folder, label="邮箱文件夹", limit=255, required=True)
        page = _positive_int(page_number, label="邮件页码")
        with _connect(self.db_path) as connection:
            page_row = connection.execute(
                """
                SELECT * FROM mailbox_cached_pages
                WHERE owner_user_id = ? AND folder = ? AND page_number = ?
                """,
                (owner, folder_name, page),
            ).fetchone()
            if page_row is None:
                return None
            rows = connection.execute(
                """
                SELECT summary.*
                FROM mailbox_cached_page_items AS item
                JOIN mailbox_message_summaries AS summary
                  ON summary.owner_user_id = item.owner_user_id
                 AND summary.folder = item.folder
                 AND summary.remote_uid = item.remote_uid
                WHERE item.owner_user_id = ? AND item.folder = ?
                  AND item.page_number = ? AND summary.uid_validity = ?
                ORDER BY item.position ASC
                """,
                (owner, folder_name, page, int(page_row["uid_validity"])),
            ).fetchall()
        messages = [item for row in rows if (item := _summary_from_row(row)) is not None]
        return _page_from_row(page_row, messages)

    @staticmethod
    def _summary_values(item: MessageSummary) -> tuple[object, ...]:
        return (
            _owner_id(item.owner_user_id),
            _bounded_text(item.folder, label="邮箱文件夹", limit=255, required=True),
            _positive_int(item.uid_validity, label="UIDVALIDITY"),
            _positive_int(item.remote_uid, label="邮件 UID"),
            _bounded_text(item.message_id, label="Message-ID", limit=998),
            _bounded_text(item.subject, label="邮件主题", limit=998),
            _bounded_text(item.sender_name, label="发件人名称", limit=320),
            _bounded_text(item.sender_address, label="发件人地址", limit=320),
            _epoch(item.received_at),
            1 if item.is_unread else 0,
            1 if item.has_attachments else 0,
            max(int(item.size_bytes), 0),
            _epoch(item.cached_at),
        )

    def list_message_summaries(
        self,
        owner_user_id: int,
        *,
        folder: str = DEFAULT_FOLDER,
        limit: int = 50,
        unread_only: bool = False,
    ) -> list[MessageSummary]:
        owner = _owner_id(owner_user_id)
        folder_name = _bounded_text(folder, label="邮箱文件夹", limit=255, required=True)
        row_limit = max(1, min(int(limit), 200))
        unread_clause = "AND is_unread = 1" if unread_only else ""
        with _connect(self.db_path) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM mailbox_message_summaries
                WHERE owner_user_id = ? AND folder = ? {unread_clause}
                ORDER BY received_at IS NULL ASC, received_at DESC, remote_uid DESC
                LIMIT ?
                """,
                (owner, folder_name, row_limit),
            ).fetchall()
        return [item for row in rows if (item := _summary_from_row(row)) is not None]

    def get_message_summary(
        self,
        owner_user_id: int,
        *,
        folder: str,
        uid_validity: int,
        remote_uid: int,
    ) -> MessageSummary | None:
        owner = _owner_id(owner_user_id)
        folder_name = _bounded_text(folder, label="邮箱文件夹", limit=255, required=True)
        validity = _positive_int(uid_validity, label="UIDVALIDITY")
        uid = _positive_int(remote_uid, label="邮件 UID")
        with _connect(self.db_path) as connection:
            row = connection.execute(
                """
                SELECT * FROM mailbox_message_summaries
                WHERE owner_user_id = ? AND folder = ?
                  AND uid_validity = ? AND remote_uid = ?
                """,
                (owner, folder_name, validity, uid),
            ).fetchone()
        return _summary_from_row(row)

    def clear_message_summaries(self, owner_user_id: int) -> int:
        owner = _owner_id(owner_user_id)
        with _connect(self.db_path) as connection:
            connection.execute(
                "DELETE FROM mailbox_cached_pages WHERE owner_user_id = ?", (owner,)
            )
            cursor = connection.execute(
                "DELETE FROM mailbox_message_summaries WHERE owner_user_id = ?", (owner,)
            )
        return max(cursor.rowcount, 0)

    def create_reply_draft(
        self,
        *,
        owner_user_id: int,
        expected_account_email: str,
        source_folder: str,
        source_uid_validity: int,
        source_uid: int,
        source_message_id: str,
        subject: str,
        to_addresses: Sequence[str],
        body_text: str,
        cc_addresses: Sequence[str] = (),
        ai_provider: str = "",
        ai_model: str = "",
        draft_id: str | None = None,
    ) -> ReplyDraft:
        owner = _owner_id(owner_user_id)
        expected_account = _email(
            expected_account_email,
            label="预期邮箱账号",
        )
        identifier = _bounded_text(
            draft_id or str(uuid.uuid4()), label="草稿 ID", limit=80, required=True
        )
        folder = _bounded_text(source_folder, label="邮箱文件夹", limit=255, required=True)
        validity = _positive_int(source_uid_validity, label="UIDVALIDITY")
        uid = _positive_int(source_uid, label="邮件 UID")
        message_id = _bounded_text(source_message_id, label="Message-ID", limit=998)
        normalized_subject = _bounded_text(subject, label="邮件主题", limit=998)
        recipients_json = _json_addresses(to_addresses, label="收件人", required=True)
        copies_json = _json_addresses(cc_addresses, label="抄送人")
        body = _bounded_text(body_text, label="邮件正文", limit=1_000_000, strip=False)
        provider_name = _bounded_text(ai_provider, label="AI 服务商", limit=80)
        model_name = _bounded_text(ai_model, label="AI 模型", limit=120)
        now = _now().timestamp()
        try:
            with _connect(self.db_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection_row = connection.execute(
                    "SELECT account_email FROM mailbox_connections WHERE owner_user_id = ?",
                    (owner,),
                ).fetchone()
                if connection_row is None:
                    raise MailboxRecordNotFoundError("当前用户尚未配置邮箱连接。")
                if (
                    str(connection_row["account_email"]).casefold()
                    != expected_account.casefold()
                ):
                    raise MailboxConnectionChangedError(
                        "邮箱连接已切换，已丢弃旧账号生成的回复草稿。"
                    )
                connection.execute(
                    """
                    INSERT INTO mailbox_reply_drafts (
                        draft_id, owner_user_id, source_folder, source_uid_validity,
                        source_uid, source_message_id, subject, to_addresses_json,
                        cc_addresses_json, body_text, ai_provider, ai_model,
                        send_state, idempotency_key, revision, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        identifier,
                        owner,
                        folder,
                        validity,
                        uid,
                        message_id,
                        normalized_subject,
                        recipients_json,
                        copies_json,
                        body,
                        provider_name,
                        model_name,
                        SendState.DRAFT.value,
                        identifier,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise MailboxStoreError("草稿 ID 已存在或草稿数据无效。") from exc
        return self._require_draft(owner, identifier)

    def get_reply_draft(self, owner_user_id: int, draft_id: str) -> ReplyDraft | None:
        owner = _owner_id(owner_user_id)
        identifier = _bounded_text(draft_id, label="草稿 ID", limit=80, required=True)
        with _connect(self.db_path) as connection:
            row = connection.execute(
                """
                SELECT * FROM mailbox_reply_drafts
                WHERE owner_user_id = ? AND draft_id = ?
                """,
                (owner, identifier),
            ).fetchone()
        return _draft_from_row(row)

    def _require_draft(self, owner_user_id: int, draft_id: str) -> ReplyDraft:
        draft = self.get_reply_draft(owner_user_id, draft_id)
        if draft is None:
            raise MailboxRecordNotFoundError("邮箱回复草稿不存在。")
        return draft

    def list_reply_drafts(
        self,
        owner_user_id: int,
        *,
        states: Iterable[SendState] | None = None,
        limit: int = 50,
    ) -> list[ReplyDraft]:
        owner = _owner_id(owner_user_id)
        row_limit = max(1, min(int(limit), 200))
        normalized_states = tuple(SendState(item).value for item in (states or ()))
        parameters: list[object] = [owner]
        state_clause = ""
        if normalized_states:
            placeholders = ",".join("?" for _ in normalized_states)
            state_clause = f"AND send_state IN ({placeholders})"
            parameters.extend(normalized_states)
        parameters.append(row_limit)
        with _connect(self.db_path) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM mailbox_reply_drafts
                WHERE owner_user_id = ? {state_clause}
                ORDER BY updated_at DESC, draft_id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [item for row in rows if (item := _draft_from_row(row)) is not None]

    def update_reply_draft(
        self,
        owner_user_id: int,
        draft_id: str,
        *,
        subject: str,
        to_addresses: Sequence[str],
        body_text: str,
        cc_addresses: Sequence[str] = (),
        expected_revision: int | None = None,
    ) -> ReplyDraft:
        owner = _owner_id(owner_user_id)
        identifier = _bounded_text(draft_id, label="草稿 ID", limit=80, required=True)
        normalized_subject = _bounded_text(subject, label="邮件主题", limit=998)
        recipients_json = _json_addresses(to_addresses, label="收件人", required=True)
        copies_json = _json_addresses(cc_addresses, label="抄送人")
        body = _bounded_text(body_text, label="邮件正文", limit=1_000_000, strip=False)
        now = _now().timestamp()
        revision_clause = ""
        parameters: list[object] = [
            normalized_subject,
            recipients_json,
            copies_json,
            body,
            now,
            owner,
            identifier,
            SendState.DRAFT.value,
        ]
        if expected_revision is not None:
            revision_clause = "AND revision = ?"
            parameters.append(_positive_int(expected_revision, label="草稿版本"))
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                f"""
                UPDATE mailbox_reply_drafts
                SET subject = ?, to_addresses_json = ?, cc_addresses_json = ?,
                    body_text = ?, revision = revision + 1, updated_at = ?
                WHERE owner_user_id = ? AND draft_id = ? AND send_state = ?
                {revision_clause}
                """,
                parameters,
            )
        if cursor.rowcount != 1:
            current = self._require_draft(owner, identifier)
            if current.send_state is not SendState.DRAFT:
                raise DraftTransitionError(current.send_state, SendState.DRAFT)
            raise DraftRevisionConflictError(
                "草稿已被其他操作更新，请刷新后重试。"
            )
        return self._require_draft(owner, identifier)

    def begin_send(
        self,
        owner_user_id: int,
        draft_id: str,
        *,
        expected_revision: int,
    ) -> ReplyDraft:
        """Atomically claim a draft exactly once for one outbound send call."""

        owner = _owner_id(owner_user_id)
        identifier = _bounded_text(draft_id, label="草稿 ID", limit=80, required=True)
        revision = _positive_int(expected_revision, label="草稿版本")
        now = _now().timestamp()
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                """
                UPDATE mailbox_reply_drafts
                SET send_state = ?, sending_started_at = ?, sent_at = NULL,
                    send_unknown_at = NULL, remote_message_id = '',
                    last_send_error_code = '', revision = revision + 1, updated_at = ?
                WHERE owner_user_id = ? AND draft_id = ? AND send_state = ?
                  AND revision = ?
                """,
                (
                    SendState.SENDING.value,
                    now,
                    now,
                    owner,
                    identifier,
                    SendState.DRAFT.value,
                    revision,
                ),
            )
        if cursor.rowcount != 1:
            current = self._require_draft(owner, identifier)
            if current.send_state is not SendState.DRAFT:
                raise DraftTransitionError(current.send_state, SendState.SENDING)
            raise DraftRevisionConflictError(
                "草稿已被其他操作更新，请刷新后重试。"
            )
        return self._require_draft(owner, identifier)

    def has_unresolved_sends(self, owner_user_id: int) -> bool:
        """Return whether disconnect must remain blocked for an uncertain send."""

        owner = _owner_id(owner_user_id)
        with _connect(self.db_path) as connection:
            row = connection.execute(
                """
                SELECT EXISTS(
                    SELECT 1 FROM mailbox_reply_drafts
                    WHERE owner_user_id = ? AND send_state IN (?, ?)
                )
                """,
                (
                    owner,
                    SendState.SENDING.value,
                    SendState.SEND_UNKNOWN.value,
                ),
            ).fetchone()
        return bool(row[0])

    def mark_sent(
        self,
        owner_user_id: int,
        draft_id: str,
        *,
        remote_message_id: str = "",
    ) -> ReplyDraft:
        owner = _owner_id(owner_user_id)
        identifier = _bounded_text(draft_id, label="草稿 ID", limit=80, required=True)
        message_id = _bounded_text(remote_message_id, label="Message-ID", limit=998)
        now = _now().timestamp()
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                """
                UPDATE mailbox_reply_drafts
                SET send_state = ?, sent_at = ?, send_unknown_at = NULL,
                    remote_message_id = ?, last_send_error_code = '',
                    revision = revision + 1, updated_at = ?
                WHERE owner_user_id = ? AND draft_id = ? AND send_state = ?
                """,
                (
                    SendState.SENT.value,
                    now,
                    message_id,
                    now,
                    owner,
                    identifier,
                    SendState.SENDING.value,
                ),
            )
        if cursor.rowcount != 1:
            current = self._require_draft(owner, identifier)
            if current.send_state is SendState.SENT:
                return current
            raise DraftTransitionError(current.send_state, SendState.SENT)
        return self._require_draft(owner, identifier)

    def mark_send_unknown(
        self,
        owner_user_id: int,
        draft_id: str,
        *,
        error_code: str = "send_result_unknown",
    ) -> ReplyDraft:
        owner = _owner_id(owner_user_id)
        identifier = _bounded_text(draft_id, label="草稿 ID", limit=80, required=True)
        error = _bounded_text(
            error_code, label="发送错误代码", limit=80, required=True
        )
        now = _now().timestamp()
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                """
                UPDATE mailbox_reply_drafts
                SET send_state = ?, send_unknown_at = ?, last_send_error_code = ?,
                    revision = revision + 1, updated_at = ?
                WHERE owner_user_id = ? AND draft_id = ? AND send_state = ?
                """,
                (
                    SendState.SEND_UNKNOWN.value,
                    now,
                    error,
                    now,
                    owner,
                    identifier,
                    SendState.SENDING.value,
                ),
            )
        if cursor.rowcount != 1:
            current = self._require_draft(owner, identifier)
            if current.send_state is SendState.SEND_UNKNOWN:
                return current
            raise DraftTransitionError(current.send_state, SendState.SEND_UNKNOWN)
        return self._require_draft(owner, identifier)

    def reopen_send_unknown_for_manual_retry(
        self,
        owner_user_id: int,
        draft_id: str,
    ) -> ReplyDraft:
        """Explicitly return an uncertain send to draft state after human review."""

        owner = _owner_id(owner_user_id)
        identifier = _bounded_text(draft_id, label="草稿 ID", limit=80, required=True)
        now = _now().timestamp()
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                """
                UPDATE mailbox_reply_drafts
                SET send_state = ?, sending_started_at = NULL, sent_at = NULL,
                    send_unknown_at = NULL, remote_message_id = '',
                    last_send_error_code = '', revision = revision + 1, updated_at = ?
                WHERE owner_user_id = ? AND draft_id = ? AND send_state = ?
                """,
                (
                    SendState.DRAFT.value,
                    now,
                    owner,
                    identifier,
                    SendState.SEND_UNKNOWN.value,
                ),
            )
        if cursor.rowcount != 1:
            current = self._require_draft(owner, identifier)
            raise DraftTransitionError(current.send_state, SendState.DRAFT)
        return self._require_draft(owner, identifier)

    def recover_incomplete_sends_as_unknown(
        self,
        *,
        owner_user_id: int | None = None,
        started_before: datetime | None = None,
        error_code: str = "send_interrupted",
    ) -> int:
        """Quarantine interrupted ``sending`` rows; never put them back in draft."""

        error = _bounded_text(
            error_code, label="发送错误代码", limit=80, required=True
        )
        where = ["send_state = ?"]
        parameters: list[object] = [SendState.SENDING.value]
        if owner_user_id is not None:
            where.append("owner_user_id = ?")
            parameters.append(_owner_id(owner_user_id))
        if started_before is not None:
            where.append("sending_started_at <= ?")
            parameters.append(_epoch(started_before))
        now = _now().timestamp()
        update_parameters: list[object] = [
            SendState.SEND_UNKNOWN.value,
            now,
            error,
            now,
            *parameters,
        ]
        with _connect(self.db_path) as connection:
            cursor = connection.execute(
                f"""
                UPDATE mailbox_reply_drafts
                SET send_state = ?, send_unknown_at = ?, last_send_error_code = ?,
                    revision = revision + 1, updated_at = ?
                WHERE {' AND '.join(where)}
                """,
                update_parameters,
            )
        return max(cursor.rowcount, 0)


__all__ = [
    "DEFAULT_FOLDER",
    "DEFAULT_PROVIDER",
    "DraftRevisionConflictError",
    "DraftTransitionError",
    "MailboxConnectionChangedError",
    "MailboxRecordNotFoundError",
    "MailboxPage",
    "MailboxSchemaVersionError",
    "MailboxStore",
    "MailboxStoreError",
    "MailboxUnresolvedSendError",
    "SCHEMA_VERSION",
    "ensure_store",
    "mailbox_db_path",
]
