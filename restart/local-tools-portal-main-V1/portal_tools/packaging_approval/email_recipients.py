"""Read-only recipient directory for packaging-approval email reminders.

The directory is independent from personal mailbox connections.  A reminder
recipient is usable only when the directory and its matching entry are both
explicitly enabled and the referenced portal account is an active internal
user.  This module never creates or migrates either production database.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from portal_tools.sqlite_readonly import (
    ImmutableSQLiteReadOnlyError,
    connect_immutable_read_only,
)


RECIPIENT_DIRECTORY_SCHEMA_VERSION = 1
PACKAGING_RECIPIENT_DOMAIN = "orientgrow.com"


class PackagingEmailRecipientDirectoryError(RuntimeError):
    """The packaging email recipient directory cannot be trusted or read."""


class PackagingEmailRecipientDirectoryNotReady(PackagingEmailRecipientDirectoryError):
    """The recipient directory is present but has not been explicitly enabled."""


@dataclass(frozen=True, slots=True)
class PackagingEmailRecipientDirectoryConfig:
    directory_path: Path
    auth_db_path: Path
    required_domain: str = PACKAGING_RECIPIENT_DOMAIN


class PackagingEmailRecipientDirectory:
    """Resolve enabled recipients by portal user ID without mailbox fallback."""

    def __init__(self, config: PackagingEmailRecipientDirectoryConfig) -> None:
        required_domain = str(config.required_domain or "").strip().rstrip(".").casefold()
        if required_domain != PACKAGING_RECIPIENT_DOMAIN:
            raise PackagingEmailRecipientDirectoryError(
                "包装审批收件人目录只允许 orientgrow.com 公司邮箱"
            )
        self._config = config

    def ensure_ready(self, *, strict_read_only: bool = False) -> None:
        """Fail closed unless the whole directory is explicitly enabled.

        ``strict_read_only`` is reserved for the deployment ``--check`` path.
        It refuses live journal sidecars and uses SQLite immutable mode so the
        check cannot create WAL/SHM files.  Normal delivery lookups keep their
        ordinary read-only connection and can therefore observe live WAL data.
        """

        with _connect_read_only(
            self._config.directory_path,
            label="收件人目录",
            strict_read_only=strict_read_only,
        ) as connection:
            if not _directory_enabled(connection):
                raise PackagingEmailRecipientDirectoryNotReady("包装审批收件人目录尚未启用")

    def recipient_address(self, owner_user_id: int) -> str | None:
        """Return the enabled directory address for one active internal user."""

        try:
            user_id = int(owner_user_id)
        except (TypeError, ValueError):
            return None
        if user_id <= 0:
            return None

        with _connect_read_only(self._config.directory_path, label="收件人目录") as connection:
            # Recheck on every lookup so disabling the directory while a worker
            # is running fails closed before the next recipient is claimed.
            if not _directory_enabled(connection):
                return None
            try:
                row = connection.execute(
                    """
                    SELECT email_address
                    FROM packaging_email_recipients
                    WHERE portal_user_id = ?
                      AND resolution_status = 'matched'
                      AND delivery_enabled = 1
                    LIMIT 1
                    """,
                    (user_id,),
                ).fetchone()
            except sqlite3.Error as exc:
                raise PackagingEmailRecipientDirectoryError(
                    "包装审批收件人目录条目无法读取"
                ) from exc
        if row is None:
            return None

        address = _company_email(row["email_address"], self._config.required_domain)
        if not address:
            return None

        with _connect_read_only(self._config.auth_db_path, label="用户库") as connection:
            try:
                user = connection.execute(
                    """
                    SELECT is_active, account_type
                    FROM users
                    WHERE id = ?
                    LIMIT 1
                    """,
                    (user_id,),
                ).fetchone()
            except sqlite3.Error as exc:
                raise PackagingEmailRecipientDirectoryError(
                    "包装审批收件人的工具站账号无法读取"
                ) from exc
        if user is None:
            return None
        if int(user["is_active"] or 0) != 1:
            return None
        if str(user["account_type"] or "").strip().casefold() != "internal":
            return None
        return address


def _directory_enabled(connection: sqlite3.Connection) -> bool:
    try:
        row = connection.execute(
            """
            SELECT schema_version, directory_state, delivery_enabled
            FROM packaging_email_recipient_directory_meta
            WHERE singleton = 1
            LIMIT 1
            """
        ).fetchone()
    except sqlite3.Error as exc:
        raise PackagingEmailRecipientDirectoryError(
            "包装审批收件人目录元数据无法读取"
        ) from exc
    if row is None:
        raise PackagingEmailRecipientDirectoryError("包装审批收件人目录缺少元数据")
    try:
        schema_version = int(row["schema_version"])
        delivery_enabled = int(row["delivery_enabled"])
    except (TypeError, ValueError) as exc:
        raise PackagingEmailRecipientDirectoryError(
            "包装审批收件人目录元数据无效"
        ) from exc
    if schema_version != RECIPIENT_DIRECTORY_SCHEMA_VERSION:
        raise PackagingEmailRecipientDirectoryError("包装审批收件人目录版本不受支持")
    return (
        str(row["directory_state"] or "").strip().casefold() == "enabled"
        and delivery_enabled == 1
    )


def _company_email(value: object, required_domain: str) -> str:
    address = str(value or "").strip()
    if address.count("@") != 1 or any(character.isspace() for character in address):
        return ""
    local_part, domain = address.rsplit("@", 1)
    if not local_part or not domain:
        return ""
    expected = str(required_domain or "").strip().rstrip(".").casefold()
    if domain.rstrip(".").casefold() != expected:
        return ""
    return address


@contextmanager
def _connect_read_only(
    path: Path,
    *,
    label: str,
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
            raise PackagingEmailRecipientDirectoryError(
                f"包装审批{label}无法严格只读校验"
            ) from exc
        except PackagingEmailRecipientDirectoryError:
            raise
        except sqlite3.Error as exc:
            raise PackagingEmailRecipientDirectoryError(f"包装审批{label}读取失败") from exc
        return
    if not selected.is_absolute() or not selected.is_file() or selected.is_symlink():
        raise PackagingEmailRecipientDirectoryError(f"包装审批{label}文件不可用")
    uri_path = quote(str(selected), safe="/")
    try:
        connection = sqlite3.connect(
            f"file:{uri_path}?mode=ro",
            uri=True,
            timeout=5,
        )
    except sqlite3.Error as exc:
        raise PackagingEmailRecipientDirectoryError(f"包装审批{label}无法连接") from exc
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        yield connection
    except PackagingEmailRecipientDirectoryError:
        raise
    except sqlite3.Error as exc:
        raise PackagingEmailRecipientDirectoryError(f"包装审批{label}读取失败") from exc
    finally:
        connection.close()


__all__ = [
    "PACKAGING_RECIPIENT_DOMAIN",
    "RECIPIENT_DIRECTORY_SCHEMA_VERSION",
    "PackagingEmailRecipientDirectory",
    "PackagingEmailRecipientDirectoryConfig",
    "PackagingEmailRecipientDirectoryError",
    "PackagingEmailRecipientDirectoryNotReady",
]
