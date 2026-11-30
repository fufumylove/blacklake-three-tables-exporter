from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from werkzeug.security import check_password_hash, generate_password_hash


ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLE_VALUES = {ROLE_ADMIN, ROLE_USER}
ACCOUNT_TYPE_INTERNAL = "internal"
ACCOUNT_TYPE_GUEST = "guest"
ACCOUNT_TYPE_VALUES = {ACCOUNT_TYPE_INTERNAL, ACCOUNT_TYPE_GUEST}


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_column(connection: sqlite3.Connection, table_name: str, column_name: str, ddl: str) -> None:
    columns = {
        row["name"]
        for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if column_name in columns:
        return
    connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {ddl}")


def _row_to_user(
    row: sqlite3.Row | None,
    *,
    allowed_tool_keys: Iterable[str] = (),
) -> dict[str, Any] | None:
    if row is None:
        return None
    user = dict(row)
    user["id"] = int(user["id"])
    user["is_active"] = bool(user["is_active"])
    user["role"] = str(user.get("role") or "").strip().lower()
    raw_account_type = user.get("account_type")
    user["account_type"] = (
        str(raw_account_type).strip().lower() if raw_account_type is not None else ""
    )
    try:
        user["expires_at"] = (
            float(user["expires_at"]) if user.get("expires_at") is not None else None
        )
    except (TypeError, ValueError):
        user["expires_at"] = None
    user["allowed_tool_keys"] = sorted(
        {
            str(value or "").strip()
            for value in allowed_tool_keys
            if str(value or "").strip()
        }
    )
    return user


def is_guest_account(user: dict[str, Any] | None) -> bool:
    return bool(user) and str(user.get("account_type") or "").strip().lower() == ACCOUNT_TYPE_GUEST


def is_user_expired(user: dict[str, Any] | None, *, now: float | None = None) -> bool:
    if not user:
        return False
    account_type = str(user.get("account_type") or "").strip().lower()
    if account_type not in ACCOUNT_TYPE_VALUES:
        return True
    if account_type != ACCOUNT_TYPE_GUEST:
        return False
    try:
        expires_at = float(user.get("expires_at") or 0)
    except (TypeError, ValueError):
        return True
    try:
        current = time.time() if now is None else float(now)
    except (TypeError, ValueError):
        return True
    return (
        not math.isfinite(expires_at)
        or not math.isfinite(current)
        or expires_at <= 0
        or current >= expires_at
    )


def _normalize_account_access(
    *,
    role: str,
    account_type: str,
    expires_at: float | None,
    allowed_tool_keys: Iterable[str],
) -> tuple[str, str, float | None, tuple[str, ...]]:
    normalized_role = str(role or "").strip().lower()
    if normalized_role not in ROLE_VALUES:
        raise ValueError("用户角色无效。")

    normalized_account_type = str(account_type or "").strip().lower()
    if normalized_account_type not in ACCOUNT_TYPE_VALUES:
        raise ValueError("账号类型无效。")

    normalized_tool_keys = tuple(
        sorted(
            {
                str(value or "").strip()
                for value in allowed_tool_keys
                if str(value or "").strip()
            }
        )
    )
    if len(normalized_tool_keys) > 256:
        raise ValueError("游客账号最多只能开放 256 个工具。")
    if any(len(value) > 192 for value in normalized_tool_keys):
        raise ValueError("游客工具标识无效。")

    if normalized_account_type == ACCOUNT_TYPE_GUEST:
        if normalized_role != ROLE_USER:
            raise ValueError("游客账号只能使用普通用户角色。")
        try:
            normalized_expires_at = float(expires_at or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("游客账号必须设置有效期。") from exc
        if not math.isfinite(normalized_expires_at) or normalized_expires_at <= time.time():
            raise ValueError("游客账号到期时间必须晚于当前时间。")
        if not normalized_tool_keys:
            raise ValueError("游客账号至少需要开放一个工具。")
        return normalized_role, normalized_account_type, normalized_expires_at, normalized_tool_keys

    return normalized_role, ACCOUNT_TYPE_INTERNAL, None, ()


def _guest_tool_keys(connection: sqlite3.Connection, user_id: int) -> list[str]:
    rows = connection.execute(
        """
        SELECT catalog_key
        FROM guest_tool_permissions
        WHERE user_id = ?
        ORDER BY catalog_key COLLATE NOCASE ASC
        """,
        (int(user_id),),
    ).fetchall()
    return [str(row["catalog_key"]) for row in rows]


def _replace_guest_tool_keys(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    catalog_keys: Iterable[str],
    now: float,
) -> None:
    connection.execute(
        "DELETE FROM guest_tool_permissions WHERE user_id = ?",
        (int(user_id),),
    )
    connection.executemany(
        """
        INSERT INTO guest_tool_permissions (user_id, catalog_key, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        """,
        [
            (int(user_id), str(catalog_key), float(now), float(now))
            for catalog_key in catalog_keys
        ],
    )


def normalize_username(value: str) -> str:
    return str(value or "").strip()


def validate_username(value: str) -> str:
    username = normalize_username(value)
    if not username:
        raise ValueError("用户名不能为空。")
    if len(username) < 2:
        raise ValueError("用户名至少需要 2 个字符。")
    if len(username) > 64:
        raise ValueError("用户名不能超过 64 个字符。")
    return username


def validate_password(value: str) -> str:
    password = str(value or "")
    if len(password) < 8:
        raise ValueError("密码至少需要 8 个字符。")
    if len(password) > 128:
        raise ValueError("密码不能超过 128 个字符。")
    return password


def ensure_store(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                display_name TEXT NOT NULL DEFAULT '',
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_login_at REAL
            )
            """
        )
        _ensure_column(connection, "users", "department_id", "department_id TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "users", "job_title", "job_title TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "users", "dingtalk_mobile", "dingtalk_mobile TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "users", "dingtalk_userid", "dingtalk_userid TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "users", "dingtalk_unionid", "dingtalk_unionid TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "users", "dingtalk_mention_name", "dingtalk_mention_name TEXT NOT NULL DEFAULT ''")
        _ensure_column(
            connection,
            "users",
            "account_type",
            "account_type TEXT NOT NULL DEFAULT 'internal'",
        )
        _ensure_column(connection, "users", "expires_at", "expires_at REAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS guest_tool_permissions (
                user_id INTEGER NOT NULL,
                catalog_key TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, catalog_key),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_role_active ON users(role, is_active)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_account_type_expiry ON users(account_type, expires_at)"
        )
    return db_path


def count_users(db_path: Path, *, initialize: bool = True) -> int:
    if initialize:
        ensure_store(db_path)
    elif not db_path.is_file():
        return 0
    with _connect(db_path) as connection:
        try:
            row = connection.execute("SELECT COUNT(*) AS total FROM users").fetchone()
        except sqlite3.OperationalError as exc:
            if not initialize and "no such table" in str(exc).lower():
                return 0
            raise
    return int(row["total"] if row else 0)


def active_admin_count(db_path: Path) -> int:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT COUNT(*) AS total
            FROM users
            WHERE LOWER(TRIM(role)) = ?
              AND LOWER(TRIM(account_type)) = ?
              AND is_active = 1
            """,
            (ROLE_ADMIN, ACCOUNT_TYPE_INTERNAL),
        ).fetchone()
    return int(row["total"] if row else 0)


def list_users(db_path: Path) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, username, display_name, role, department_id, job_title,
                   dingtalk_mobile, dingtalk_userid, dingtalk_unionid, dingtalk_mention_name,
                   account_type, expires_at, is_active, created_at, updated_at, last_login_at
            FROM users
            ORDER BY role DESC, username COLLATE NOCASE ASC
            """
        ).fetchall()
        permission_rows = connection.execute(
            """
            SELECT user_id, catalog_key
            FROM guest_tool_permissions
            ORDER BY user_id ASC, catalog_key COLLATE NOCASE ASC
            """
        ).fetchall()
    permissions: dict[int, list[str]] = {}
    for permission in permission_rows:
        permissions.setdefault(int(permission["user_id"]), []).append(str(permission["catalog_key"]))
    return [
        _row_to_user(row, allowed_tool_keys=permissions.get(int(row["id"]), ()))
        for row in rows
        if row is not None
    ]


def get_user_by_id(db_path: Path, user_id: int, *, initialize: bool = True) -> dict[str, Any] | None:
    if initialize:
        ensure_store(db_path)
    elif not db_path.is_file():
        return None
    with _connect(db_path) as connection:
        try:
            row = connection.execute(
                """
                SELECT id, username, display_name, password_hash, role, department_id, job_title,
                       dingtalk_mobile, dingtalk_userid, dingtalk_unionid, dingtalk_mention_name,
                       account_type, expires_at, is_active, created_at, updated_at, last_login_at
                FROM users
                WHERE id = ?
                """,
                (int(user_id),),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if not initialize and "no such table" in str(exc).lower():
                return None
            raise
        allowed_tool_keys = _guest_tool_keys(connection, int(user_id)) if row is not None else []
    return _row_to_user(row, allowed_tool_keys=allowed_tool_keys)


def get_user_by_username(db_path: Path, username: str) -> dict[str, Any] | None:
    ensure_store(db_path)
    normalized = validate_username(username)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, username, display_name, password_hash, role, department_id, job_title,
                   dingtalk_mobile, dingtalk_userid, dingtalk_unionid, dingtalk_mention_name,
                   account_type, expires_at, is_active, created_at, updated_at, last_login_at
            FROM users
            WHERE username = ?
            """,
            (normalized,),
        ).fetchone()
        allowed_tool_keys = _guest_tool_keys(connection, int(row["id"])) if row is not None else []
    return _row_to_user(row, allowed_tool_keys=allowed_tool_keys)


def create_user(
    db_path: Path,
    *,
    username: str,
    password: str,
    role: str = ROLE_USER,
    display_name: str = "",
    department_id: str = "",
    job_title: str = "",
    dingtalk_mobile: str = "",
    dingtalk_userid: str = "",
    dingtalk_unionid: str = "",
    dingtalk_mention_name: str = "",
    account_type: str = ACCOUNT_TYPE_INTERNAL,
    expires_at: float | None = None,
    allowed_tool_keys: Iterable[str] = (),
) -> dict[str, Any]:
    ensure_store(db_path)
    validated_username = validate_username(username)
    validated_password = validate_password(password)
    normalized_role, normalized_account_type, normalized_expires_at, normalized_tool_keys = (
        _normalize_account_access(
            role=role,
            account_type=account_type,
            expires_at=expires_at,
            allowed_tool_keys=allowed_tool_keys,
        )
    )

    now = time.time()
    display = str(display_name or "").strip()
    department = str(department_id or "").strip().lower()
    position = str(job_title or "").strip()
    ding_mobile = str(dingtalk_mobile or "").strip()
    ding_userid = str(dingtalk_userid or "").strip()
    ding_unionid = str(dingtalk_unionid or "").strip()
    ding_mention_name = str(dingtalk_mention_name or "").strip().lstrip("@")
    password_hash = generate_password_hash(validated_password)

    try:
        with _connect(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO users (
                    username, display_name, password_hash, role, department_id, job_title,
                    dingtalk_mobile, dingtalk_userid, dingtalk_unionid, dingtalk_mention_name,
                    account_type, expires_at, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    validated_username,
                    display,
                    password_hash,
                    normalized_role,
                    department,
                    position,
                    ding_mobile,
                    ding_userid,
                    ding_unionid,
                    ding_mention_name,
                    normalized_account_type,
                    normalized_expires_at,
                    now,
                    now,
                ),
            )
            user_id = int(cursor.lastrowid)
            _replace_guest_tool_keys(
                connection,
                user_id=user_id,
                catalog_keys=normalized_tool_keys,
                now=now,
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个用户名已经存在。") from exc

    user = get_user_by_id(db_path, user_id)
    if user is None:
        raise RuntimeError("新用户创建后读取失败。")
    return user


def verify_user_password(db_path: Path, username: str, password: str) -> dict[str, Any] | None:
    user = get_user_by_username(db_path, username)
    if user is None:
        return None
    if not check_password_hash(str(user["password_hash"]), str(password or "")):
        return None
    return user


def update_user_password(db_path: Path, user_id: int, password: str) -> dict[str, Any]:
    ensure_store(db_path)
    validated_password = validate_password(password)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE users
            SET password_hash = ?, updated_at = ?
            WHERE id = ?
            """,
            (generate_password_hash(validated_password), now, int(user_id)),
        )
    user = get_user_by_id(db_path, int(user_id))
    if user is None:
        raise ValueError("用户不存在。")
    return user


def update_user_status(db_path: Path, user_id: int, is_active: bool) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT role, account_type, is_active FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if existing is None:
            raise ValueError("用户不存在。")
        if (
            str(existing["role"] or "").strip().lower() == ROLE_ADMIN
            and str(existing["account_type"] or "").strip().lower() == ACCOUNT_TYPE_INTERNAL
            and bool(existing["is_active"])
            and not is_active
        ):
            row = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM users
                WHERE LOWER(TRIM(role)) = ?
                  AND LOWER(TRIM(account_type)) = ?
                  AND is_active = 1
                """,
                (ROLE_ADMIN, ACCOUNT_TYPE_INTERNAL),
            ).fetchone()
            if int(row["total"] if row else 0) <= 1:
                raise ValueError("至少需要保留一个启用状态的管理员账号。")
        connection.execute(
            """
            UPDATE users
            SET is_active = ?, updated_at = ?
            WHERE id = ?
            """,
            (1 if is_active else 0, now, int(user_id)),
        )
    user = get_user_by_id(db_path, int(user_id))
    if user is None:
        raise ValueError("用户不存在。")
    return user


def update_user_role(db_path: Path, user_id: int, role: str) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_role = str(role or "").strip().lower()
    if normalized_role not in ROLE_VALUES:
        raise ValueError("用户角色无效。")
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT role, account_type, is_active FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if existing is None:
            raise ValueError("用户不存在。")
        existing_account_type = str(existing["account_type"] or "").strip().lower()
        if existing_account_type not in ACCOUNT_TYPE_VALUES:
            raise ValueError("账号类型无效。")
        if existing_account_type == ACCOUNT_TYPE_GUEST and normalized_role != ROLE_USER:
            raise ValueError("游客账号只能使用普通用户角色。")
        if (
            str(existing["role"] or "").strip().lower() == ROLE_ADMIN
            and existing_account_type == ACCOUNT_TYPE_INTERNAL
            and bool(existing["is_active"])
            and normalized_role != ROLE_ADMIN
        ):
            row = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM users
                WHERE LOWER(TRIM(role)) = ?
                  AND LOWER(TRIM(account_type)) = ?
                  AND is_active = 1
                """,
                (ROLE_ADMIN, ACCOUNT_TYPE_INTERNAL),
            ).fetchone()
            if int(row["total"] if row else 0) <= 1:
                raise ValueError("至少需要保留一个启用状态的管理员账号。")
        connection.execute(
            """
            UPDATE users
            SET role = ?, updated_at = ?
            WHERE id = ?
            """,
            (normalized_role, now, int(user_id)),
        )
    user = get_user_by_id(db_path, int(user_id))
    if user is None:
        raise ValueError("用户不存在。")
    return user


def update_user_access_policy(
    db_path: Path,
    user_id: int,
    *,
    role: str,
    account_type: str,
    expires_at: float | None = None,
    allowed_tool_keys: Iterable[str] = (),
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_role, normalized_account_type, normalized_expires_at, normalized_tool_keys = (
        _normalize_account_access(
            role=role,
            account_type=account_type,
            expires_at=expires_at,
            allowed_tool_keys=allowed_tool_keys,
        )
    )
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT role, account_type, is_active FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if existing is None:
            raise ValueError("用户不存在。")
        if (
            str(existing["role"] or "").strip().lower() == ROLE_ADMIN
            and str(existing["account_type"] or "").strip().lower() == ACCOUNT_TYPE_INTERNAL
            and bool(existing["is_active"])
            and normalized_role != ROLE_ADMIN
        ):
            row = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM users
                WHERE LOWER(TRIM(role)) = ?
                  AND LOWER(TRIM(account_type)) = ?
                  AND is_active = 1
                """,
                (ROLE_ADMIN, ACCOUNT_TYPE_INTERNAL),
            ).fetchone()
            if int(row["total"] if row else 0) <= 1:
                raise ValueError("至少需要保留一个启用状态的管理员账号。")
        cursor = connection.execute(
            """
            UPDATE users
            SET role = ?, account_type = ?, expires_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                normalized_role,
                normalized_account_type,
                normalized_expires_at,
                now,
                int(user_id),
            ),
        )
        if cursor.rowcount <= 0:
            raise ValueError("用户不存在。")
        _replace_guest_tool_keys(
            connection,
            user_id=int(user_id),
            catalog_keys=normalized_tool_keys,
            now=now,
        )
    user = get_user_by_id(db_path, int(user_id))
    if user is None:
        raise ValueError("用户不存在。")
    return user


def update_user_profile(
    db_path: Path,
    user_id: int,
    *,
    display_name: str,
    department_id: str,
    job_title: str,
    dingtalk_mobile: str = "",
    dingtalk_userid: str = "",
    dingtalk_unionid: str = "",
    dingtalk_mention_name: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE users
            SET display_name = ?, department_id = ?, job_title = ?,
                dingtalk_mobile = ?, dingtalk_userid = ?, dingtalk_unionid = ?, dingtalk_mention_name = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                str(display_name or "").strip(),
                str(department_id or "").strip().lower(),
                str(job_title or "").strip(),
                str(dingtalk_mobile or "").strip(),
                str(dingtalk_userid or "").strip(),
                str(dingtalk_unionid or "").strip(),
                str(dingtalk_mention_name or "").strip().lstrip("@"),
                now,
                int(user_id),
            ),
        )
    user = get_user_by_id(db_path, int(user_id))
    if user is None:
        raise ValueError("用户不存在。")
    return user


def delete_user(db_path: Path, user_id: int) -> None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT role, account_type, is_active FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if existing is None:
            raise ValueError("用户不存在。")
        if (
            str(existing["role"] or "").strip().lower() == ROLE_ADMIN
            and str(existing["account_type"] or "").strip().lower() == ACCOUNT_TYPE_INTERNAL
            and bool(existing["is_active"])
        ):
            row = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM users
                WHERE LOWER(TRIM(role)) = ?
                  AND LOWER(TRIM(account_type)) = ?
                  AND is_active = 1
                """,
                (ROLE_ADMIN, ACCOUNT_TYPE_INTERNAL),
            ).fetchone()
            if int(row["total"] if row else 0) <= 1:
                raise ValueError("至少需要保留一个启用状态的管理员账号。")
        connection.execute("DELETE FROM users WHERE id = ?", (int(user_id),))


def record_login(db_path: Path, user_id: int) -> None:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE users
            SET last_login_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, int(user_id)),
        )
