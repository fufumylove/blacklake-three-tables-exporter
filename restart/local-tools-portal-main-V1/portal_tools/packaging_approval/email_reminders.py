"""Independent email channel for overdue packaging-review reminders.

This module reuses the existing packaging reminder candidate and work-hour
rules, but it never reads or writes the DingTalk reminder state.  Email owns a
separate SQLite claim ledger and a separate process lock so either channel can
be enabled, fail, or recover without consuming the other channel's slot.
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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Protocol

from portal_tools.mailbox.outbound import (
    BackgroundMailboxSender,
    OutboundMailboxConfig,
    OutboundMailboxConfigurationError,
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


EMAIL_REMINDER_LEDGER_SCHEMA_VERSION = 1
EMAIL_REMINDER_SUBJECT_PREFIX = "【包装设计稿待办】"
_PROCESS_THREAD_LOCK = threading.Lock()


class PackagingEmailReminderStateError(RuntimeError):
    """The independent email claim ledger cannot be used safely."""


class PackagingEmailReminderConfigurationError(RuntimeError):
    """The email-only environment contract is invalid."""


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
    ) -> object: ...


class _RecipientDirectory(Protocol):
    def ensure_ready(self) -> None: ...

    def recipient_address(self, owner_user_id: int) -> str | None: ...


@dataclass(frozen=True, slots=True)
class PackagingEmailReminderConfig:
    enabled: bool
    ledger_path: Path
    lock_path: Path
    recipients: PackagingEmailRecipientDirectoryConfig
    outbound: OutboundMailboxConfig


@dataclass(slots=True)
class PackagingEmailReminderRunResult:
    enabled: bool
    ready: bool = False
    pending: int = 0
    due_before_send: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    uncertain: int = 0
    busy: int = 0
    recovered_unknown: int = 0
    error_code: str = ""

    def as_payload(self) -> dict[str, object]:
        return {
            "email_enabled": self.enabled,
            "email_ready": self.ready,
            "email_pending": self.pending,
            "email_due_before_send": self.due_before_send,
            "email_sent": self.sent,
            "email_skipped": self.skipped,
            "email_failed": self.failed,
            "email_uncertain": self.uncertain,
            "email_busy": self.busy,
            "email_recovered_unknown": self.recovered_unknown,
            "email_error_code": self.error_code,
        }


def default_packaging_email_reminder_config() -> PackagingEmailReminderConfig:
    """Build the channel config without importing the Flask application."""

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
        PACKAGING_EMAIL_REMINDERS_ENABLED,
        PACKAGING_EMAIL_SENDER_USER_ID,
        PORTAL_RUNTIME_DIR,
    )

    raw_enabled = os.getenv("PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED")
    if raw_enabled is not None and raw_enabled.strip().lower() not in {
        "",
        "0",
        "1",
        "false",
        "true",
        "no",
        "yes",
        "off",
        "on",
    }:
        raise PackagingEmailReminderConfigurationError(
            "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED 必须为 true 或 false"
        )

    project_root = Path(__file__).resolve().parents[2]
    runtime_dir = (
        Path(PORTAL_RUNTIME_DIR).expanduser()
        if PORTAL_RUNTIME_DIR
        else project_root / ".runtime"
    )
    ledger_path = runtime_dir / "packaging_approval" / "email_reviewer_reminders.db"
    return PackagingEmailReminderConfig(
        enabled=bool(PACKAGING_EMAIL_REMINDERS_ENABLED),
        ledger_path=ledger_path,
        lock_path=ledger_path.with_suffix(".lock"),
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
    )


def run_packaging_email_reminders(
    *,
    now: float | None = None,
    config: PackagingEmailReminderConfig | None = None,
    notifications_module: object | None = None,
    sender_factory: Callable[[OutboundMailboxConfig], _Sender] = BackgroundMailboxSender,
    recipient_directory_factory: Callable[
        [PackagingEmailRecipientDirectoryConfig], _RecipientDirectory
    ] = PackagingEmailRecipientDirectory,
) -> PackagingEmailReminderRunResult:
    """Scan, claim, and send one bundled reminder per due reviewer."""

    if config is None:
        try:
            selected_config = default_packaging_email_reminder_config()
        except PackagingEmailReminderConfigurationError:
            return PackagingEmailReminderRunResult(
                enabled=False,
                failed=1,
                error_code="invalid_enabled_flag",
            )
    else:
        selected_config = config
    result = PackagingEmailReminderRunResult(enabled=selected_config.enabled)
    if not selected_config.enabled:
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

    if notifications_module is None:
        from portal_tools.packaging_approval import notifications as notifications_module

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

    current_time = float(time.time() if now is None else now)
    try:
        is_weekend = notifications_module._portal_is_weekend(  # type: ignore[attr-defined]
            notifications_module._portal_datetime_from_timestamp(current_time)  # type: ignore[attr-defined]
        )
    except Exception:
        result.failed = 1
        result.error_code = "reminder_clock_failed"
        return result
    if is_weekend:
        return result

    try:
        with _email_reminder_process_lock(selected_config.lock_path) as acquired:
            if not acquired:
                result.busy = 1
                return result
            with _connect_ledger(selected_config.ledger_path) as connection:
                _ensure_ledger_schema(connection)
                result.recovered_unknown = _recover_interrupted_claims(
                    connection,
                    recovered_at=current_time,
                )
                if result.recovered_unknown:
                    result.uncertain += result.recovered_unknown
                    result.error_code = "worker_interrupted"
                state_items = _latest_state_items(connection)
                pending_loader = getattr(
                    notifications_module,
                    "_packaging_approval_pending_reviewer_reminder_items",
                )
                pending_items = pending_loader(current_time)
                result.pending = len(pending_items)
                due_items = _coalesce_due_items([
                    item
                    for item in pending_items
                    if notifications_module._packaging_approval_reminder_item_due(  # type: ignore[attr-defined]
                        item,
                        state_items,
                        now=current_time,
                    )
                ])
                result.due_before_send = len(due_items)
                grouped = _group_due_items(due_items)
                for user_id in sorted(grouped):
                    _send_reviewer_group(
                        connection=connection,
                        sender=sender,
                        recipient_directory=recipient_directory,
                        notifications_module=notifications_module,
                        current_time=current_time,
                        user_id=user_id,
                        items=grouped[user_id],
                        result=result,
                    )
    except PackagingEmailReminderStateError:
        result.failed += 1
        result.error_code = result.error_code or "email_ledger_failed"
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "email_reminder_scan_failed"
    return result


def _group_due_items(items: list[dict[str, object]]) -> dict[int, list[dict[str, object]]]:
    grouped: dict[int, list[dict[str, object]]] = {}
    for item in items:
        try:
            user_id = int(item.get("user_id") or 0)
        except (TypeError, ValueError):
            continue
        if user_id > 0:
            grouped.setdefault(user_id, []).append(item)
    for user_items in grouped.values():
        user_items.sort(key=_item_sort_key)
    return grouped


def _coalesce_due_items(items: list[dict[str, object]]) -> list[dict[str, object]]:
    """Merge duplicate project/version/reviewer rows before claiming a slot.

    A reviewer may hold more than one pending role on the same version.  The
    shared candidate key intentionally omits the role, so email must combine
    those role labels instead of attempting the same ledger primary key twice.
    """

    merged_by_key: dict[str, dict[str, object]] = {}
    for item in items:
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        existing = merged_by_key.get(key)
        if existing is None:
            merged_by_key[key] = dict(item)
            continue
        preferred = min((existing, item), key=_item_sort_key)
        merged = dict(preferred)
        role_labels = sorted(
            {
                label.strip()
                for source in (existing, item)
                for label in str(source.get("role_label") or "").split("、")
                if label.strip()
            }
        )
        if role_labels:
            merged["role_label"] = "、".join(role_labels)
        merged_by_key[key] = merged
    return sorted(merged_by_key.values(), key=lambda item: (str(item.get("key") or "")))


def _item_sort_key(item: dict[str, object]) -> tuple[float, str, str]:
    deadline = item.get("deadline")
    raw_due = deadline.get("due_at") if isinstance(deadline, dict) else 0
    try:
        due_at = float(raw_due or 0)
    except (TypeError, ValueError):
        due_at = 0.0
    return (
        due_at,
        str(item.get("project_title") or ""),
        str(item.get("key") or ""),
    )


def _send_reviewer_group(
    *,
    connection: sqlite3.Connection,
    sender: _Sender,
    recipient_directory: _RecipientDirectory,
    notifications_module: object,
    current_time: float,
    user_id: int,
    items: list[dict[str, object]],
    result: PackagingEmailReminderRunResult,
) -> None:
    try:
        recipient = recipient_directory.recipient_address(user_id)
    except PackagingEmailRecipientDirectoryError:
        result.failed += 1
        result.error_code = result.error_code or "recipient_directory_failed"
        return
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "recipient_resolution_failed"
        return
    if not recipient:
        result.skipped += 1
        return

    slots = [
        int(
            notifications_module._packaging_approval_reminder_slot_index(  # type: ignore[attr-defined]
                item,
                current_time,
            )
        )
        for item in items
    ]
    if any(slot <= 0 for slot in slots):
        result.failed += 1
        result.error_code = result.error_code or "invalid_reminder_slot"
        return

    idempotency_key = _idempotency_key(
        sender_user_id=sender.sender_user_id,
        recipient_user_id=user_id,
        items=items,
        slots=slots,
    )
    subject, body = _build_email(user_id=user_id, items=items)
    try:
        message_id = sender.message_id_for(idempotency_key)
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "message_id_failed"
        return

    claim_id = uuid.uuid4().hex
    body_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
    try:
        _claim_items(
            connection,
            claim_id=claim_id,
            attempted_at=current_time,
            user_id=user_id,
            recipient=recipient,
            message_id=message_id,
            body_sha256=body_sha256,
            items=items,
            slots=slots,
        )
    except PackagingEmailReminderStateError:
        raise
    except Exception:
        result.failed += 1
        result.error_code = result.error_code or "claim_persist_failed"
        return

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
        )
    except (MailboxSendUnknownError, MailboxPartialSendError):
        final_status = "send_unknown"
        error_code = "smtp_result_unknown"
        sent_at = None
        result.uncertain += 1
        result.error_code = result.error_code or error_code
    except (MailboxValidationError, MailboxConnectionError, MailboxSendError, Mailbox263Error) as exc:
        final_status = "failed"
        error_code = _bounded_error_code(exc)
        sent_at = None
        result.failed += 1
        result.error_code = result.error_code or error_code
    except Exception:
        # Once the durable claim exists, an unexpected transport exception may
        # have happened after SMTP accepted DATA.  Never retry this slot.
        final_status = "send_unknown"
        error_code = "unexpected_send_result"
        sent_at = None
        result.uncertain += 1
        result.error_code = result.error_code or error_code

    try:
        _finish_claim(
            connection,
            claim_id=claim_id,
            status=final_status,
            finished_at=current_time,
            sent_at=sent_at,
            error_code=error_code,
        )
    except Exception:
        # The pre-send rows remain ``sending`` and will be recovered to
        # ``send_unknown`` by the next run.  Report uncertainty now as well.
        if final_status == "sent":
            result.uncertain += 1
        result.error_code = result.error_code or "claim_finalize_failed"
        return
    if final_status == "sent":
        result.sent += 1


def _build_email(*, user_id: int, items: list[dict[str, object]]) -> tuple[str, str]:
    first = items[0]
    user_name = _plain(first.get("user_name"), fallback=f"用户{user_id}")
    subject = f"{EMAIL_REMINDER_SUBJECT_PREFIX}{len(items)} 个事项等待您审核"
    lines = [
        f"{user_name}，您好：",
        "",
        "您有包装设计稿待办已累计超过 24 个工作小时，请及时处理。",
        "提醒周期：每累计 24 个工作小时一次（周末不计）。",
        f"待办数量：{len(items)}",
        "",
    ]
    for index, item in enumerate(items[:8], start=1):
        deadline = item.get("deadline") if isinstance(item.get("deadline"), dict) else {}
        due_label = _plain(item.get("due_label") or deadline.get("due_label"), fallback="未记录")
        remaining = _plain(
            item.get("deadline_label") or deadline.get("label"),
            fallback="待处理",
        )
        lines.extend(
            [
                f"{index}. {_plain(item.get('project_title'), fallback='包装设计稿')}",
                f"   当前版本：{_plain(item.get('version_label'), fallback='当前版本')}",
                f"   审核角色：{_plain(item.get('role_label'), fallback='审核人')}",
                f"   截止时间：{due_label}",
                f"   剩余时间：{remaining}",
                f"   打开确认页面：{_plain(item.get('detail_url'), fallback='未配置')}",
                "",
            ]
        )
    if len(items) > 8:
        lines.extend([f"还有 {len(items) - 8} 个待办，请打开包装设计稿确认页查看。", ""])
    lines.extend(["此邮件由阿拉秀工具站自动发送，请勿直接回复。", ""])
    return subject, "\n".join(lines)


def _plain(value: object, *, fallback: str) -> str:
    text = str(value or "").replace("\x00", " ").replace("\r", " ").replace("\n", " ")
    normalized = " ".join(text.split()).strip()
    return normalized[:1000] or fallback


def _idempotency_key(
    *,
    sender_user_id: int,
    recipient_user_id: int,
    items: list[dict[str, object]],
    slots: list[int],
) -> str:
    item_slots = sorted(
        f"{str(item.get('key') or '')}:{int(slot)}"
        for item, slot in zip(items, slots, strict=True)
    )
    payload = "\n".join(
        [
            "packaging-email-reminder-v1",
            str(int(sender_user_id)),
            str(int(recipient_user_id)),
            *item_slots,
        ]
    )
    return "packaging-email-reminder-v1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _bounded_error_code(exc: BaseException) -> str:
    name = exc.__class__.__name__
    normalized = "".join(character.lower() if character.isalnum() else "_" for character in name)
    return normalized[:80] or "mailbox_send_failed"


def _ensure_secure_parent(path: Path) -> None:
    if not path.is_absolute():
        raise PackagingEmailReminderStateError("邮件提醒状态路径必须是绝对路径")
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        linked = os.lstat(path.parent)
    except OSError as exc:
        raise PackagingEmailReminderStateError("邮件提醒状态目录不可用") from exc
    if stat.S_ISLNK(linked.st_mode) or not stat.S_ISDIR(linked.st_mode):
        raise PackagingEmailReminderStateError("邮件提醒状态目录不能是符号链接")


def _secure_file(path: Path) -> tuple[int, int]:
    _ensure_secure_parent(path)
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise PackagingEmailReminderStateError("当前平台不支持安全状态文件")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | nofollow
    try:
        descriptor = os.open(path, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            opened = os.fstat(descriptor)
            linked = os.lstat(path)
            if not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(linked.st_mode):
                raise PackagingEmailReminderStateError("邮件提醒状态文件不是普通文件")
            if opened.st_nlink != 1 or linked.st_nlink != 1:
                raise PackagingEmailReminderStateError("邮件提醒状态文件不能使用硬链接")
            if (opened.st_dev, opened.st_ino) != (linked.st_dev, linked.st_ino):
                raise PackagingEmailReminderStateError("邮件提醒状态文件在打开期间被替换")
            return opened.st_dev, opened.st_ino
        finally:
            os.close(descriptor)
    except PackagingEmailReminderStateError:
        raise
    except OSError as exc:
        raise PackagingEmailReminderStateError("邮件提醒状态文件不可安全打开") from exc


@contextmanager
def _email_reminder_process_lock(lock_path: Path) -> Iterator[bool]:
    if not _PROCESS_THREAD_LOCK.acquire(blocking=False):
        yield False
        return
    descriptor: int | None = None
    locked = False
    try:
        expected = _secure_file(lock_path)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(
            lock_path,
            os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | nofollow,
        )
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != expected:
            raise PackagingEmailReminderStateError("邮件提醒锁在打开期间被替换")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            yield False
            return
        linked = os.lstat(lock_path)
        if (linked.st_dev, linked.st_ino) != expected or linked.st_nlink != 1:
            raise PackagingEmailReminderStateError("邮件提醒锁在获取期间被替换")
        yield True
        linked_after = os.lstat(lock_path)
        opened_after = os.fstat(descriptor)
        if (
            (linked_after.st_dev, linked_after.st_ino) != expected
            or (opened_after.st_dev, opened_after.st_ino) != expected
            or linked_after.st_nlink != 1
        ):
            raise PackagingEmailReminderStateError("邮件提醒锁在执行期间被替换")
    finally:
        if descriptor is not None:
            if locked:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
        _PROCESS_THREAD_LOCK.release()


@contextmanager
def _connect_ledger(path: Path) -> Iterator[sqlite3.Connection]:
    expected = _secure_file(path)
    try:
        connection = sqlite3.connect(str(path), timeout=15)
    except sqlite3.Error as exc:
        raise PackagingEmailReminderStateError("邮件提醒状态库无法连接") from exc
    try:
        linked = os.lstat(path)
        if (
            not stat.S_ISREG(linked.st_mode)
            or linked.st_nlink != 1
            or (linked.st_dev, linked.st_ino) != expected
        ):
            raise PackagingEmailReminderStateError("邮件提醒状态库在连接期间被替换")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 15000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        yield connection
    except PackagingEmailReminderStateError:
        raise
    except sqlite3.Error as exc:
        raise PackagingEmailReminderStateError("邮件提醒状态库操作失败") from exc
    finally:
        connection.close()


def _ensure_ledger_schema(connection: sqlite3.Connection) -> None:
    try:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS packaging_email_reminder_meta (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                schema_version INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS packaging_email_reminder_attempts (
                item_key TEXT NOT NULL,
                slot_index INTEGER NOT NULL CHECK (slot_index > 0),
                claim_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('sending', 'sent', 'failed', 'send_unknown')
                ),
                attempted_at REAL NOT NULL,
                finished_at REAL,
                sent_at REAL,
                project_id INTEGER NOT NULL,
                version_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                recipient_email TEXT NOT NULL,
                message_id TEXT NOT NULL,
                body_sha256 TEXT NOT NULL,
                error_code TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (item_key, slot_index)
            );
            CREATE INDEX IF NOT EXISTS packaging_email_reminder_claim_idx
            ON packaging_email_reminder_attempts (claim_id);
            INSERT INTO packaging_email_reminder_meta (singleton, schema_version)
            VALUES (1, 1)
            ON CONFLICT(singleton) DO NOTHING;
            """
        )
        row = connection.execute(
            "SELECT schema_version FROM packaging_email_reminder_meta WHERE singleton = 1"
        ).fetchone()
        if row is None or int(row["schema_version"]) != EMAIL_REMINDER_LEDGER_SCHEMA_VERSION:
            raise PackagingEmailReminderStateError("邮件提醒状态库版本不受支持")
        connection.commit()
    except PackagingEmailReminderStateError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailReminderStateError("邮件提醒状态库初始化失败") from exc


def _recover_interrupted_claims(connection: sqlite3.Connection, *, recovered_at: float) -> int:
    try:
        cursor = connection.execute(
            """
            UPDATE packaging_email_reminder_attempts
            SET status = 'send_unknown', finished_at = ?, error_code = 'worker_interrupted'
            WHERE status = 'sending'
            """,
            (recovered_at,),
        )
        connection.commit()
        return max(int(cursor.rowcount), 0)
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailReminderStateError("中断的邮件提醒状态无法恢复") from exc


def _latest_state_items(connection: sqlite3.Connection) -> dict[str, object]:
    rows = connection.execute(
        """
        SELECT item_key, slot_index, attempted_at, sent_at, status, error_code,
               project_id, version_id, user_id
        FROM packaging_email_reminder_attempts
        ORDER BY item_key, slot_index
        """
    ).fetchall()
    state: dict[str, object] = {}
    for row in rows:
        record: dict[str, object] = {
            "last_slot_index": int(row["slot_index"]),
            "last_attempted_at": float(row["attempted_at"]),
            "last_status": str(row["status"]),
            "last_message": str(row["error_code"]),
            "project_id": int(row["project_id"]),
            "version_id": int(row["version_id"]),
            "user_id": int(row["user_id"]),
        }
        if row["sent_at"] is not None:
            record["last_reminded_at"] = float(row["sent_at"])
        state[str(row["item_key"])] = record
    return state


def _claim_items(
    connection: sqlite3.Connection,
    *,
    claim_id: str,
    attempted_at: float,
    user_id: int,
    recipient: str,
    message_id: str,
    body_sha256: str,
    items: list[dict[str, object]],
    slots: list[int],
) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for item, slot in zip(items, slots, strict=True):
            connection.execute(
                """
                INSERT INTO packaging_email_reminder_attempts (
                    item_key, slot_index, claim_id, status, attempted_at,
                    project_id, version_id, user_id, recipient_email,
                    message_id, body_sha256, error_code
                ) VALUES (?, ?, ?, 'sending', ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    str(item.get("key") or ""),
                    int(slot),
                    claim_id,
                    attempted_at,
                    int(item.get("project_id") or 0),
                    int(item.get("version_id") or 0),
                    user_id,
                    recipient,
                    message_id,
                    body_sha256,
                ),
            )
        connection.commit()
    except sqlite3.IntegrityError as exc:
        connection.rollback()
        raise PackagingEmailReminderStateError("邮件提醒档位已被其他任务占用") from exc
    except (sqlite3.Error, TypeError, ValueError) as exc:
        connection.rollback()
        raise PackagingEmailReminderStateError("邮件提醒发送前状态无法落盘") from exc


def _finish_claim(
    connection: sqlite3.Connection,
    *,
    claim_id: str,
    status: str,
    finished_at: float,
    sent_at: float | None,
    error_code: str,
) -> None:
    try:
        expected = connection.execute(
            """
            SELECT COUNT(*) AS item_count
            FROM packaging_email_reminder_attempts
            WHERE claim_id = ? AND status = 'sending'
            """,
            (claim_id,),
        ).fetchone()
        expected_count = int(expected["item_count"] if expected is not None else 0)
        if expected_count <= 0:
            raise PackagingEmailReminderStateError("邮件提醒发送状态已被改写")
        cursor = connection.execute(
            """
            UPDATE packaging_email_reminder_attempts
            SET status = ?, finished_at = ?, sent_at = ?, error_code = ?
            WHERE claim_id = ? AND status = 'sending'
            """,
            (status, finished_at, sent_at, error_code[:80], claim_id),
        )
        if int(cursor.rowcount) != expected_count:
            connection.rollback()
            raise PackagingEmailReminderStateError("邮件提醒发送结果未完整落盘")
        connection.commit()
    except PackagingEmailReminderStateError:
        connection.rollback()
        raise
    except sqlite3.Error as exc:
        connection.rollback()
        raise PackagingEmailReminderStateError("邮件提醒发送结果无法落盘") from exc


__all__ = [
    "EMAIL_REMINDER_LEDGER_SCHEMA_VERSION",
    "PackagingEmailReminderConfigurationError",
    "PackagingEmailReminderConfig",
    "PackagingEmailReminderRunResult",
    "PackagingEmailReminderStateError",
    "default_packaging_email_reminder_config",
    "run_packaging_email_reminders",
]
