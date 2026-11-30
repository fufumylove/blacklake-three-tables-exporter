from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


PACKAGING_EMAIL_EVENT_OUTBOX_SCHEMA_VERSION = 2


class PackagingEmailEventOutboxSchemaError(RuntimeError):
    """The durable packaging-email intent schema is not safe to use."""


_PACKAGING_EMAIL_EVENT_OUTBOX_META_TABLE = "packaging_email_event_outbox_meta"
_PACKAGING_EMAIL_EVENT_OUTBOX_TABLE = "packaging_email_event_outbox"
_PACKAGING_EMAIL_EVENT_OUTBOX_RECIPIENTS_TABLE = "packaging_email_event_outbox_recipients"
_PACKAGING_EMAIL_EVENT_OUTBOX_PENDING_INDEX = "idx_packaging_email_event_outbox_pending"
_PACKAGING_EMAIL_EVENT_OUTBOX_COMMENT_TRIGGER = "packaging_email_event_outbox_comment_insert"
_PACKAGING_EMAIL_EVENT_OUTBOX_DELETED_TRIGGER = "packaging_email_event_outbox_project_deleted"
_PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_PREFIXES = (
    "packaging_email_event_outbox%",
    "idx_packaging_email_event_outbox%",
)


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(_canonical_store_path(Path(db_path))))
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


_STORE_INITIALIZATION_LOCK = threading.Lock()
_INITIALIZED_STORE_FILES: dict[Path, tuple[int, int]] = {}


def _canonical_store_path(db_path: Path) -> Path:
    expanded = os.path.expanduser(os.fspath(db_path))
    return Path(os.path.abspath(expanded))


def _store_file_identity(db_path: Path) -> tuple[int, int] | None:
    try:
        stat_result = db_path.stat()
    except FileNotFoundError:
        return None
    return int(stat_result.st_dev), int(stat_result.st_ino)


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        str(row["name"])
        for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    }


def _ensure_column(connection: sqlite3.Connection, table_name: str, column_name: str, ddl: str) -> None:
    if column_name in _table_columns(connection, table_name):
        return
    connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {ddl}")


def _as_text(value: object, *, label: str, required: bool = False, limit: int = 240) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{label}不能为空。")
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符。")
    return text


def _bounded_text(value: object, *, limit: int = 240) -> str:
    return str(value or "").strip()[: max(int(limit or 0), 0)]


def _normalize_identity_text(value: object) -> str:
    """Return the canonical business-identity representation.

    ``casefold`` and whitespace collapsing make values from HTML forms,
    imports, and legacy rows compare consistently without rewriting the
    user-visible project fields.
    """
    return " ".join(str(value or "").split()).casefold()


def canonical_project_identity(
    *,
    title: object,
    keycode: object,
    customer: object,
) -> tuple[str, str, str]:
    """Return the shared canonical identity used by storage and workflow locks."""

    return (
        _normalize_identity_text(title),
        _normalize_identity_text(keycode),
        _normalize_identity_text(customer),
    )


def _project_identity_key(*, title: object, keycode: object, customer: object) -> str:
    payload = json.dumps(
        canonical_project_identity(title=title, keycode=keycode, customer=customer),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _version_label_key(value: object) -> str:
    return _normalize_identity_text(value)


def _ensure_packaging_identity_schema(connection: sqlite3.Connection) -> None:
    _ensure_column(
        connection,
        "packaging_projects",
        "identity_key",
        "identity_key TEXT NOT NULL DEFAULT ''",
    )
    active_keys: set[str] = set()
    rows = connection.execute(
        """
        SELECT id, title, keycode, customer, identity_key, archived_at, deleted_at
        FROM packaging_projects
        ORDER BY id ASC
        """
    ).fetchall()
    for row in rows:
        canonical = _project_identity_key(
            title=row["title"],
            keycode=row["keycode"],
            customer=row["customer"],
        )
        active = row["archived_at"] is None and row["deleted_at"] is None
        stored = canonical
        if active and canonical in active_keys:
            # Preserve legacy duplicate rows without blocking the migration.
            # Every new/updated active project uses the canonical key, so the
            # partial unique index closes the race going forward.
            stored = f"legacy-duplicate:{int(row['id'])}:{canonical}"
        elif active:
            active_keys.add(canonical)
        if str(row["identity_key"] or "") != stored:
            connection.execute(
                "UPDATE packaging_projects SET identity_key = ? WHERE id = ?",
                (stored, int(row["id"])),
            )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_packaging_projects_active_identity
        ON packaging_projects(identity_key)
        WHERE identity_key != '' AND archived_at IS NULL AND deleted_at IS NULL
        """
    )


def _ensure_packaging_version_identity_schema(connection: sqlite3.Connection) -> None:
    _ensure_column(
        connection,
        "packaging_versions",
        "version_key",
        "version_key TEXT NOT NULL DEFAULT ''",
    )
    seen_by_project: dict[int, set[str]] = {}
    rows = connection.execute(
        """
        SELECT id, project_id, version_label, version_key
        FROM packaging_versions
        ORDER BY project_id ASC, created_at ASC, id ASC
        """
    ).fetchall()
    for row in rows:
        project_id = int(row["project_id"])
        canonical = _version_label_key(row["version_label"])
        seen = seen_by_project.setdefault(project_id, set())
        stored = canonical
        if canonical and canonical in seen:
            # Do not rename business-visible legacy labels during migration.
            stored = f"legacy-duplicate:{int(row['id'])}:{canonical}"
        elif canonical:
            seen.add(canonical)
        if str(row["version_key"] or "") != stored:
            connection.execute(
                "UPDATE packaging_versions SET version_key = ? WHERE id = ?",
                (stored, int(row["id"])),
            )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_packaging_versions_project_label
        ON packaging_versions(project_id, version_key)
        WHERE version_key != ''
        """
    )


_PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_DEFINITIONS: tuple[tuple[str, str, str, str], ...] = (
    (
        "table",
        _PACKAGING_EMAIL_EVENT_OUTBOX_META_TABLE,
        _PACKAGING_EMAIL_EVENT_OUTBOX_META_TABLE,
        """
        CREATE TABLE packaging_email_event_outbox_meta (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            schema_version INTEGER NOT NULL,
            delivery_enabled INTEGER NOT NULL DEFAULT 0 CHECK (delivery_enabled IN (0, 1))
        )
        """,
    ),
    (
        "table",
        _PACKAGING_EMAIL_EVENT_OUTBOX_TABLE,
        _PACKAGING_EMAIL_EVENT_OUTBOX_TABLE,
        """
        CREATE TABLE packaging_email_event_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_event_key TEXT NOT NULL UNIQUE,
            event_key TEXT NOT NULL,
            notification_variant TEXT NOT NULL DEFAULT '',
            project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE RESTRICT,
            version_id INTEGER REFERENCES packaging_versions(id) ON DELETE SET NULL,
            comment_id INTEGER REFERENCES packaging_comments(id) ON DELETE SET NULL,
            occurred_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'materializing', 'materialized')
            ),
            attempt_count INTEGER NOT NULL DEFAULT 0,
            claim_token TEXT NOT NULL DEFAULT '',
            claimed_at REAL,
            materialized_at REAL,
            last_error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
        """,
    ),
    (
        "table",
        _PACKAGING_EMAIL_EVENT_OUTBOX_RECIPIENTS_TABLE,
        _PACKAGING_EMAIL_EVENT_OUTBOX_RECIPIENTS_TABLE,
        """
        CREATE TABLE packaging_email_event_outbox_recipients (
            outbox_id INTEGER NOT NULL REFERENCES packaging_email_event_outbox(id) ON DELETE CASCADE,
            recipient_user_id INTEGER NOT NULL CHECK (
                typeof(recipient_user_id) = 'integer' AND recipient_user_id > 0
            ),
            recipient_name TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(outbox_id, recipient_user_id)
        )
        """,
    ),
    (
        "index",
        _PACKAGING_EMAIL_EVENT_OUTBOX_PENDING_INDEX,
        _PACKAGING_EMAIL_EVENT_OUTBOX_TABLE,
        """
        CREATE INDEX idx_packaging_email_event_outbox_pending
        ON packaging_email_event_outbox(status, occurred_at, id)
        """,
    ),
    (
        "trigger",
        _PACKAGING_EMAIL_EVENT_OUTBOX_COMMENT_TRIGGER,
        "packaging_comments",
        f"""
        CREATE TRIGGER packaging_email_event_outbox_comment_insert
        AFTER INSERT ON packaging_comments
        WHEN EXISTS (
            SELECT 1
            FROM packaging_email_event_outbox_meta
            WHERE singleton = 1
              AND schema_version = {PACKAGING_EMAIL_EVENT_OUTBOX_SCHEMA_VERSION}
              AND delivery_enabled = 1
        )
        BEGIN
            INSERT OR IGNORE INTO packaging_email_event_outbox (
                source_event_key, event_key, notification_variant,
                project_id, version_id, comment_id, occurred_at, created_at
            ) VALUES (
                'packaging-comment:' || NEW.id || ':' ||
                    CASE WHEN NEW.parent_comment_id IS NULL THEN 'comment_added' ELSE 'reply_added' END,
                'comment_added',
                CASE WHEN NEW.parent_comment_id IS NULL THEN '' ELSE 'reply_added' END,
                NEW.project_id,
                NEW.version_id,
                NEW.id,
                NEW.created_at,
                NEW.created_at
            );

            INSERT OR IGNORE INTO packaging_email_event_outbox_recipients (
                outbox_id, recipient_user_id, recipient_name
            )
            SELECT outbox.id, participant.user_id,
                   COALESCE(participant.display_name, participant.username, '')
            FROM packaging_email_event_outbox AS outbox
            INNER JOIN packaging_participants AS participant
                ON participant.project_id = NEW.project_id
            WHERE outbox.comment_id = NEW.id
              AND typeof(participant.user_id) = 'integer'
              AND participant.user_id > 0;

            INSERT OR IGNORE INTO packaging_email_event_outbox_recipients (
                outbox_id, recipient_user_id, recipient_name
            )
            SELECT outbox.id, project.created_by_user_id, ''
            FROM packaging_email_event_outbox AS outbox
            INNER JOIN packaging_projects AS project
                ON project.id = NEW.project_id
            WHERE outbox.comment_id = NEW.id
              AND typeof(project.created_by_user_id) = 'integer'
              AND project.created_by_user_id > 0;

            INSERT OR IGNORE INTO packaging_email_event_outbox_recipients (
                outbox_id, recipient_user_id, recipient_name
            )
            SELECT outbox.id, version.uploaded_by_user_id, ''
            FROM packaging_email_event_outbox AS outbox
            INNER JOIN packaging_versions AS version
                ON version.id = NEW.version_id
            WHERE outbox.comment_id = NEW.id
              AND typeof(version.uploaded_by_user_id) = 'integer'
              AND version.uploaded_by_user_id > 0;
        END
        """,
    ),
    (
        "trigger",
        _PACKAGING_EMAIL_EVENT_OUTBOX_DELETED_TRIGGER,
        "packaging_projects",
        f"""
        CREATE TRIGGER packaging_email_event_outbox_project_deleted
        AFTER UPDATE OF deleted_at ON packaging_projects
        WHEN OLD.deleted_at IS NULL
          AND NEW.deleted_at IS NOT NULL
          AND EXISTS (
              SELECT 1
              FROM packaging_email_event_outbox_meta
              WHERE singleton = 1
                AND schema_version = {PACKAGING_EMAIL_EVENT_OUTBOX_SCHEMA_VERSION}
                AND delivery_enabled = 1
          )
        BEGIN
            INSERT OR IGNORE INTO packaging_email_event_outbox (
                source_event_key, event_key, notification_variant,
                project_id, version_id, occurred_at, created_at
            ) VALUES (
                'packaging-project:' || NEW.id || ':deleted:' || printf('%.6f', NEW.deleted_at),
                'deleted',
                '',
                NEW.id,
                NEW.current_version_id,
                NEW.deleted_at,
                NEW.deleted_at
            );

            INSERT OR IGNORE INTO packaging_email_event_outbox_recipients (
                outbox_id, recipient_user_id, recipient_name
            )
            SELECT outbox.id, participant.user_id,
                   COALESCE(participant.display_name, participant.username, '')
            FROM packaging_email_event_outbox AS outbox
            INNER JOIN packaging_participants AS participant
                ON participant.project_id = NEW.id
            WHERE outbox.project_id = NEW.id
              AND outbox.source_event_key =
                    'packaging-project:' || NEW.id || ':deleted:' || printf('%.6f', NEW.deleted_at)
              AND typeof(participant.user_id) = 'integer'
              AND participant.user_id > 0;

            INSERT OR IGNORE INTO packaging_email_event_outbox_recipients (
                outbox_id, recipient_user_id, recipient_name
            )
            SELECT outbox.id, NEW.created_by_user_id, ''
            FROM packaging_email_event_outbox AS outbox
            WHERE outbox.project_id = NEW.id
              AND outbox.source_event_key =
                    'packaging-project:' || NEW.id || ':deleted:' || printf('%.6f', NEW.deleted_at)
              AND typeof(NEW.created_by_user_id) = 'integer'
              AND NEW.created_by_user_id > 0;
        END
        """,
    ),
)
_PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_NAMES = frozenset(
    definition[1] for definition in _PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_DEFINITIONS
)


def _normalize_schema_sql(definition: str | None) -> str:
    return re.sub(r"\s+", " ", str(definition or "").strip()).rstrip(";")


def _packaging_email_event_outbox_objects(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    try:
        rows = connection.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_master
            WHERE type IN ('table', 'index', 'trigger', 'view')
              AND (
                    name LIKE ?
                    OR name LIKE ?
                    OR (
                        tbl_name IN (?, ?, ?)
                        AND sql IS NOT NULL
                    )
              )
            ORDER BY name ASC
            """,
            (
                *_PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_PREFIXES,
                _PACKAGING_EMAIL_EVENT_OUTBOX_META_TABLE,
                _PACKAGING_EMAIL_EVENT_OUTBOX_TABLE,
                _PACKAGING_EMAIL_EVENT_OUTBOX_RECIPIENTS_TABLE,
            ),
        ).fetchall()
    except sqlite3.Error as exc:
        raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_inspection_failed") from exc
    return {str(row["name"]): row for row in rows}


def _assert_packaging_email_event_outbox_foreign_keys(connection: sqlite3.Connection) -> None:
    expected_by_table = {
        _PACKAGING_EMAIL_EVENT_OUTBOX_TABLE: {
            ("packaging_projects", "project_id", "id", "NO ACTION", "RESTRICT", "NONE"),
            ("packaging_versions", "version_id", "id", "NO ACTION", "SET NULL", "NONE"),
            ("packaging_comments", "comment_id", "id", "NO ACTION", "SET NULL", "NONE"),
        },
        _PACKAGING_EMAIL_EVENT_OUTBOX_RECIPIENTS_TABLE: {
            (_PACKAGING_EMAIL_EVENT_OUTBOX_TABLE, "outbox_id", "id", "NO ACTION", "CASCADE", "NONE"),
        },
    }
    try:
        for table_name, expected in expected_by_table.items():
            actual = {
                (
                    str(row["table"]),
                    str(row["from"]),
                    str(row["to"]),
                    str(row["on_update"]),
                    str(row["on_delete"]),
                    str(row["match"]),
                )
                for row in connection.execute(f"PRAGMA foreign_key_list({table_name})").fetchall()
            }
            if actual != expected:
                raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_foreign_keys")
            if connection.execute(f"PRAGMA foreign_key_check({table_name})").fetchone() is not None:
                raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_foreign_key_data")
    except PackagingEmailEventOutboxSchemaError:
        raise
    except sqlite3.Error as exc:
        raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_foreign_keys") from exc


def validate_packaging_email_event_outbox_schema(
    connection: sqlite3.Connection,
    *,
    expected_enabled: bool | None = None,
) -> dict[str, Any]:
    """Strictly validate the business-side outbox without changing it.

    An outbox records durable notification intents.  Treating a same-named
    partial table or trigger as usable would silently lose email events, so
    this is intentionally an exact v2 schema assertion rather than a
    best-effort ``CREATE IF NOT EXISTS`` migration.
    """

    objects = _packaging_email_event_outbox_objects(connection)
    if set(objects) != _PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_NAMES:
        raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_objects")
    for object_type, object_name, table_name, expected_sql in _PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_DEFINITIONS:
        actual = objects.get(object_name)
        if (
            actual is None
            or str(actual["type"]) != object_type
            or str(actual["tbl_name"]) != table_name
            or _normalize_schema_sql(actual["sql"]) != _normalize_schema_sql(expected_sql)
        ):
            raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_definition")

    _assert_packaging_email_event_outbox_foreign_keys(connection)
    try:
        meta_rows = connection.execute(
            """
            SELECT singleton, schema_version, delivery_enabled,
                   typeof(singleton) AS singleton_type,
                   typeof(schema_version) AS schema_version_type,
                   typeof(delivery_enabled) AS delivery_enabled_type
            FROM packaging_email_event_outbox_meta
            ORDER BY singleton ASC
            """
        ).fetchall()
    except sqlite3.Error as exc:
        raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_meta") from exc
    if len(meta_rows) != 1:
        raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_meta")
    meta = meta_rows[0]
    if (
        str(meta["singleton_type"]) != "integer"
        or int(meta["singleton"]) != 1
        or str(meta["schema_version_type"]) != "integer"
        or int(meta["schema_version"]) != PACKAGING_EMAIL_EVENT_OUTBOX_SCHEMA_VERSION
        or str(meta["delivery_enabled_type"]) != "integer"
        or int(meta["delivery_enabled"]) not in {0, 1}
    ):
        raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_version")
    delivery_enabled = bool(int(meta["delivery_enabled"]))
    if expected_enabled is not None and delivery_enabled != bool(expected_enabled):
        raise PackagingEmailEventOutboxSchemaError("event_outbox_delivery_mismatch")
    return {
        "schema_version": PACKAGING_EMAIL_EVENT_OUTBOX_SCHEMA_VERSION,
        "delivery_enabled": delivery_enabled,
    }


def _create_packaging_email_event_outbox_schema(connection: sqlite3.Connection) -> None:
    for _object_type, _object_name, _table_name, definition in _PACKAGING_EMAIL_EVENT_OUTBOX_OBJECT_DEFINITIONS:
        connection.execute(definition)
    connection.execute(
        """
        INSERT INTO packaging_email_event_outbox_meta (
            singleton, schema_version, delivery_enabled
        ) VALUES (?, ?, 0)
        """,
        (1, PACKAGING_EMAIL_EVENT_OUTBOX_SCHEMA_VERSION),
    )


def _ensure_packaging_email_event_outbox_schema(connection: sqlite3.Connection) -> None:
    """Create a fresh v2 outbox or fail closed on every pre-existing variant."""

    owns_transaction = False
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
        owns_transaction = True
    connection.execute("SAVEPOINT packaging_email_event_outbox_schema")
    try:
        if _packaging_email_event_outbox_objects(connection):
            validate_packaging_email_event_outbox_schema(connection)
        else:
            _create_packaging_email_event_outbox_schema(connection)
            validate_packaging_email_event_outbox_schema(connection, expected_enabled=False)
    except Exception:
        connection.execute("ROLLBACK TO SAVEPOINT packaging_email_event_outbox_schema")
        connection.execute("RELEASE SAVEPOINT packaging_email_event_outbox_schema")
        if owns_transaction:
            connection.rollback()
        raise
    else:
        connection.execute("RELEASE SAVEPOINT packaging_email_event_outbox_schema")
        if owns_transaction:
            connection.commit()


def _create_packaging_participants_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS packaging_participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
            role_key TEXT NOT NULL,
            user_id INTEGER,
            username TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            assigned_at REAL NOT NULL,
            UNIQUE(project_id, role_key, user_id)
        )
        """
    )


def _copy_legacy_participants(
    connection: sqlite3.Connection,
    legacy_table_name: str,
    legacy_columns: set[str],
) -> None:
    if not {"project_id", "role_key"}.issubset(legacy_columns):
        return

    now = time.time()
    target_columns = ["project_id", "role_key", "user_id", "username", "display_name", "assigned_at"]
    select_parts: list[str] = []
    params: list[object] = []
    for column in target_columns:
        if column in legacy_columns:
            if column in {"username", "display_name"}:
                select_parts.append(f"COALESCE({column}, '')")
            elif column == "assigned_at":
                select_parts.append(f"COALESCE({column}, ?)")
                params.append(now)
            else:
                select_parts.append(column)
        elif column == "user_id":
            select_parts.append("NULL")
        elif column in {"username", "display_name"}:
            select_parts.append("''")
        elif column == "assigned_at":
            select_parts.append("?")
            params.append(now)

    connection.execute(
        f"""
        INSERT INTO packaging_participants ({", ".join(target_columns)})
        SELECT {", ".join(select_parts)}
        FROM {legacy_table_name}
        WHERE project_id IS NOT NULL
          AND TRIM(COALESCE(role_key, '')) != ''
        """,
        params,
    )


def _dedupe_packaging_participants(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        DELETE FROM packaging_participants
        WHERE user_id IS NOT NULL
          AND id NOT IN (
              SELECT MIN(id)
              FROM packaging_participants
              WHERE user_id IS NOT NULL
              GROUP BY project_id, role_key, user_id
          )
        """
    )
    connection.execute(
        """
        DELETE FROM packaging_participants
        WHERE user_id IS NULL
          AND id NOT IN (
              SELECT MIN(id)
              FROM packaging_participants
              WHERE user_id IS NULL
              GROUP BY project_id, role_key, username, display_name
          )
        """
    )


def _ensure_packaging_participants_schema(connection: sqlite3.Connection) -> None:
    _create_packaging_participants_table(connection)
    columns = _table_columns(connection, "packaging_participants")
    core_columns = {"id", "project_id", "role_key"}
    if not core_columns.issubset(columns):
        legacy_table_name = f"packaging_participants_legacy_{int(time.time())}"
        connection.execute(f"ALTER TABLE packaging_participants RENAME TO {legacy_table_name}")
        _create_packaging_participants_table(connection)
        _copy_legacy_participants(connection, legacy_table_name, columns)
    else:
        _ensure_column(connection, "packaging_participants", "user_id", "user_id INTEGER")
        _ensure_column(connection, "packaging_participants", "username", "username TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "packaging_participants", "display_name", "display_name TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "packaging_participants", "assigned_at", "assigned_at REAL NOT NULL DEFAULT 0")

    _dedupe_packaging_participants(connection)
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_packaging_participants_unique_user
        ON packaging_participants(project_id, role_key, user_id)
        WHERE user_id IS NOT NULL
        """
    )


def _initialize_store_schema(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        # Check an existing outbox before touching the long-lived packaging
        # schema. A same-named partial outbox must not be "helped" by an
        # otherwise unrelated store migration; operators need an explicit
        # recovery decision for that database.
        if _packaging_email_event_outbox_objects(connection):
            validate_packaging_email_event_outbox_schema(connection)
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                keycode TEXT NOT NULL DEFAULT '',
                customer TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'reviewing',
                current_version_id INTEGER,
                created_by_user_id INTEGER,
                sent_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                sent_at REAL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_label TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                original_name TEXT NOT NULL,
                stored_relpath TEXT NOT NULL,
                mimetype TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                uploaded_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_id INTEGER NOT NULL REFERENCES packaging_versions(id) ON DELETE CASCADE,
                role_key TEXT NOT NULL,
                decision TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                decided_by_user_id INTEGER,
                decided_by_name TEXT NOT NULL DEFAULT '',
                decided_at REAL NOT NULL,
                UNIQUE(version_id, role_key)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_id INTEGER REFERENCES packaging_versions(id) ON DELETE SET NULL,
                parent_comment_id INTEGER REFERENCES packaging_comments(id) ON DELETE CASCADE,
                role_key TEXT NOT NULL DEFAULT '',
                comment_text TEXT NOT NULL,
                marker_x REAL,
                marker_y REAL,
                marker_x2 REAL,
                marker_y2 REAL,
                marker_page INTEGER NOT NULL DEFAULT 1,
                marker_tool TEXT NOT NULL DEFAULT 'pin',
                created_by_user_id INTEGER,
                created_by_name TEXT NOT NULL DEFAULT '',
                resolved_at REAL,
                resolved_by_user_id INTEGER,
                starred_at REAL,
                starred_by_user_id INTEGER,
                deleted_at REAL,
                deleted_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_comment_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                comment_id INTEGER NOT NULL REFERENCES packaging_comments(id) ON DELETE CASCADE,
                original_name TEXT NOT NULL,
                stored_relpath TEXT NOT NULL,
                mimetype TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                uploaded_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_page_bookmarks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_id INTEGER NOT NULL REFERENCES packaging_versions(id) ON DELETE CASCADE,
                page_number INTEGER NOT NULL DEFAULT 1,
                user_id INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                UNIQUE(project_id, version_id, page_number, user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_id INTEGER REFERENCES packaging_versions(id) ON DELETE SET NULL,
                comment_id INTEGER REFERENCES packaging_comments(id) ON DELETE SET NULL,
                event_type TEXT NOT NULL,
                actor_user_id INTEGER,
                actor_name TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_event_reads (
                event_id INTEGER NOT NULL REFERENCES packaging_events(id) ON DELETE CASCADE,
                user_key TEXT NOT NULL,
                read_at REAL NOT NULL,
                PRIMARY KEY(event_id, user_key)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_dingtalk_todos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id TEXT NOT NULL UNIQUE,
                project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_id INTEGER REFERENCES packaging_versions(id) ON DELETE SET NULL,
                task_type TEXT NOT NULL DEFAULT '',
                role_key TEXT NOT NULL DEFAULT '',
                user_id INTEGER,
                dingtalk_unionid TEXT NOT NULL DEFAULT '',
                task_id TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                detail_url TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                last_error TEXT NOT NULL DEFAULT '',
                last_response_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_ai_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_id INTEGER REFERENCES packaging_versions(id) ON DELETE SET NULL,
                status TEXT NOT NULL DEFAULT 'success',
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                extraction_method TEXT NOT NULL DEFAULT '',
                language_codes TEXT NOT NULL DEFAULT '',
                page_count INTEGER NOT NULL DEFAULT 0,
                extracted_char_count INTEGER NOT NULL DEFAULT 0,
                issue_count INTEGER NOT NULL DEFAULT 0,
                risk_level TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                result_json TEXT NOT NULL DEFAULT '{}',
                raw_response TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_by_name TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                completed_at REAL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_ai_review_ignores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                review_id INTEGER NOT NULL REFERENCES packaging_ai_reviews(id) ON DELETE CASCADE,
                project_id INTEGER NOT NULL REFERENCES packaging_projects(id) ON DELETE CASCADE,
                version_id INTEGER REFERENCES packaging_versions(id) ON DELETE SET NULL,
                issue_key TEXT NOT NULL,
                ignored_by_user_id INTEGER,
                ignored_by_name TEXT NOT NULL DEFAULT '',
                ignored_at REAL NOT NULL,
                UNIQUE(review_id, issue_key)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_reference_uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_filename TEXT NOT NULL DEFAULT '',
                stored_relpath TEXT NOT NULL DEFAULT '',
                sheet_name TEXT NOT NULL DEFAULT '',
                schema TEXT NOT NULL DEFAULT '',
                format_label TEXT NOT NULL DEFAULT '',
                header_row INTEGER NOT NULL DEFAULT 0,
                row_count INTEGER NOT NULL DEFAULT 0,
                columns_json TEXT NOT NULL DEFAULT '[]',
                uploaded_by_user_id INTEGER,
                uploaded_by_name TEXT NOT NULL DEFAULT '',
                uploaded_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_reference_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                upload_id INTEGER NOT NULL REFERENCES packaging_reference_uploads(id) ON DELETE CASCADE,
                source_filename TEXT NOT NULL DEFAULT '',
                source_row_number INTEGER NOT NULL DEFAULT 0,
                primary_keycode TEXT NOT NULL DEFAULT '',
                kmart_keycode TEXT NOT NULL DEFAULT '',
                target_keycode TEXT NOT NULL DEFAULT '',
                apn_label TEXT NOT NULL DEFAULT '',
                product_description TEXT NOT NULL DEFAULT '',
                search_text TEXT NOT NULL DEFAULT '',
                row_json TEXT NOT NULL DEFAULT '{}',
                uploaded_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_reviewer_role_settings (
                role_key TEXT PRIMARY KEY,
                scope_configured INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                updated_by_user_id INTEGER,
                updated_by_name TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS packaging_reviewer_role_members (
                role_key TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                assigned_by_user_id INTEGER,
                assigned_at REAL NOT NULL,
                PRIMARY KEY(role_key, user_id)
            )
            """
        )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS packaging_product_associations (
                project_id INTEGER PRIMARY KEY REFERENCES packaging_projects(id) ON DELETE CASCADE,
                module TEXT NOT NULL, rid TEXT NOT NULL,
                linked_at REAL NOT NULL, linked_by_user_id INTEGER,
                snapshot_json TEXT NOT NULL DEFAULT '{}'
            )
        """)
        _ensure_column(connection, "packaging_projects", "archived_at", "archived_at REAL")
        _ensure_column(connection, "packaging_projects", "archived_by_user_id", "archived_by_user_id INTEGER")
        _ensure_column(connection, "packaging_projects", "deleted_at", "deleted_at REAL")
        _ensure_column(connection, "packaging_projects", "deleted_by_user_id", "deleted_by_user_id INTEGER")
        _ensure_packaging_identity_schema(connection)
        _ensure_packaging_version_identity_schema(connection)
        _ensure_column(connection, "packaging_comments", "parent_comment_id", "parent_comment_id INTEGER REFERENCES packaging_comments(id) ON DELETE CASCADE")
        _ensure_column(connection, "packaging_comments", "marker_x", "marker_x REAL")
        _ensure_column(connection, "packaging_comments", "marker_y", "marker_y REAL")
        _ensure_column(connection, "packaging_comments", "marker_x2", "marker_x2 REAL")
        _ensure_column(connection, "packaging_comments", "marker_y2", "marker_y2 REAL")
        _ensure_column(connection, "packaging_comments", "marker_page", "marker_page INTEGER NOT NULL DEFAULT 1")
        _ensure_column(connection, "packaging_comments", "marker_tool", "marker_tool TEXT NOT NULL DEFAULT 'pin'")
        _ensure_column(connection, "packaging_comments", "resolved_at", "resolved_at REAL")
        _ensure_column(connection, "packaging_comments", "resolved_by_user_id", "resolved_by_user_id INTEGER")
        _ensure_column(connection, "packaging_comments", "starred_at", "starred_at REAL")
        _ensure_column(connection, "packaging_comments", "starred_by_user_id", "starred_by_user_id INTEGER")
        _ensure_column(connection, "packaging_comments", "deleted_at", "deleted_at REAL")
        _ensure_column(connection, "packaging_comments", "deleted_by_user_id", "deleted_by_user_id INTEGER")
        _ensure_column(connection, "packaging_reviewer_role_settings", "scope_configured", "scope_configured INTEGER NOT NULL DEFAULT 1")
        _ensure_column(connection, "packaging_reviewer_role_settings", "sort_order", "sort_order INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "packaging_reviewer_role_members", "sort_order", "sort_order INTEGER NOT NULL DEFAULT 0")
        _ensure_packaging_participants_schema(connection)
        _ensure_packaging_email_event_outbox_schema(connection)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_projects_updated ON packaging_projects(updated_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_versions_project ON packaging_versions(project_id, created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_decisions_project ON packaging_decisions(project_id, version_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_comments_project ON packaging_comments(project_id, created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_participants_project ON packaging_participants(project_id, role_key)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_events_project ON packaging_events(project_id, created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_event_reads_user ON packaging_event_reads(user_key, read_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_dingtalk_todos_project ON packaging_dingtalk_todos(project_id, version_id, status)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_attachments_comment ON packaging_comment_attachments(comment_id, created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_ai_reviews_project ON packaging_ai_reviews(project_id, version_id, created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_ai_review_ignores_review ON packaging_ai_review_ignores(review_id, ignored_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_bookmarks_project ON packaging_page_bookmarks(project_id, version_id, user_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_reference_uploads_uploaded ON packaging_reference_uploads(uploaded_at DESC, id DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_reference_rows_upload ON packaging_reference_rows(upload_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_reference_rows_keycode ON packaging_reference_rows(primary_keycode, uploaded_at DESC, id DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packaging_reviewer_members_role ON packaging_reviewer_role_members(role_key, sort_order, user_id)")
    return db_path


def ensure_store(db_path: Path) -> Path:
    """Initialize one database file once per process.

    Direct scripts and tests may call any store function against a new path, so
    each public operation keeps its existing initialization guard. The costly
    schema and migration pass only repeats when the logical path has not been
    initialized in this process or now points at a different device/inode.
    """

    requested_path = Path(db_path)
    canonical_path = _canonical_store_path(requested_path)
    identity = _store_file_identity(canonical_path)
    if identity is not None and _INITIALIZED_STORE_FILES.get(canonical_path) == identity:
        return requested_path

    with _STORE_INITIALIZATION_LOCK:
        identity = _store_file_identity(canonical_path)
        if identity is not None and _INITIALIZED_STORE_FILES.get(canonical_path) == identity:
            return requested_path

        _initialize_store_schema(canonical_path)
        initialized_identity = _store_file_identity(canonical_path)
        if initialized_identity is None:
            raise RuntimeError("包装审批数据库初始化后不可用。")
        _INITIALIZED_STORE_FILES[canonical_path] = initialized_identity
    return requested_path


def packaging_email_event_outbox_status(db_path: Path) -> dict[str, Any]:
    """Return the business-side email intent outbox state for operator checks.

    The hourly email worker owns delivery.  This function deliberately only
    exposes aggregate intent state; it never resolves recipient addresses or
    touches the separate hourly-digest SQLite file.
    """

    ensure_store(db_path)
    with _connect(db_path) as connection:
        meta = validate_packaging_email_event_outbox_schema(connection)
        counts = connection.execute(
            """
            SELECT status, COUNT(*) AS count
            FROM packaging_email_event_outbox
            GROUP BY status
            """
        ).fetchall()
    grouped = {str(row["status"]): int(row["count"]) for row in counts}
    return {
        "schema_version": int(meta["schema_version"]),
        "delivery_enabled": bool(meta["delivery_enabled"]),
        "pending": int(grouped.get("pending", 0)),
        "materializing": int(grouped.get("materializing", 0)),
        "materialized": int(grouped.get("materialized", 0)),
    }


def set_packaging_email_event_outbox_delivery_enabled(
    db_path: Path,
    *,
    enabled: bool,
) -> dict[str, Any]:
    """Explicitly arm or disarm only new business-side email intents.

    Changing this value never scans prior projects, comments, or events.  The
    triggers fire solely for source writes committed while it is true.
    """

    ensure_store(db_path)
    with _connect(db_path) as connection:
        validate_packaging_email_event_outbox_schema(connection)
        updated = connection.execute(
            """
            UPDATE packaging_email_event_outbox_meta
            SET delivery_enabled = ?
            WHERE singleton = 1
            """,
            (1 if enabled else 0,),
        )
        if int(updated.rowcount or 0) != 1:
            raise PackagingEmailEventOutboxSchemaError("event_outbox_schema_meta")
        validate_packaging_email_event_outbox_schema(connection, expected_enabled=bool(enabled))
    return packaging_email_event_outbox_status(db_path)


def list_reviewer_role_settings(db_path: Path) -> dict[str, dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT role_key, scope_configured, sort_order, updated_by_user_id, updated_by_name, updated_at
            FROM packaging_reviewer_role_settings
            ORDER BY role_key COLLATE NOCASE ASC
            """
        ).fetchall()
    return {str(row["role_key"]): dict(row) for row in rows}


def list_reviewer_role_members(db_path: Path) -> dict[str, list[int]]:
    ensure_store(db_path)
    grouped: dict[str, list[int]] = {}
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT role_key, user_id
            FROM packaging_reviewer_role_members
            ORDER BY role_key COLLATE NOCASE ASC, sort_order ASC, user_id ASC
            """
        ).fetchall()
    for row in rows:
        role_key = str(row["role_key"] or "").strip()
        if not role_key:
            continue
        grouped.setdefault(role_key, []).append(int(row["user_id"]))
    return grouped


def list_reviewer_role_member_orders(db_path: Path) -> dict[str, dict[int, int]]:
    ensure_store(db_path)
    grouped: dict[str, dict[int, int]] = {}
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT role_key, user_id, sort_order
            FROM packaging_reviewer_role_members
            ORDER BY role_key COLLATE NOCASE ASC, sort_order ASC, user_id ASC
            """
        ).fetchall()
    for row in rows:
        role_key = str(row["role_key"] or "").strip()
        if not role_key:
            continue
        grouped.setdefault(role_key, {})[int(row["user_id"])] = int(row["sort_order"] or 0)
    return grouped


def set_reviewer_role_sort_orders(
    db_path: Path,
    *,
    role_sort_orders: dict[str, int],
    updated_by_user_id: int | None = None,
    updated_by_name: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_orders: dict[str, int] = {}
    for raw_role_key, raw_sort_order in role_sort_orders.items():
        role_key = _as_text(raw_role_key, label="审核部门", required=True, limit=80)
        try:
            sort_order = int(raw_sort_order)
        except Exception:
            sort_order = 0
        normalized_orders[role_key] = max(sort_order, 0)

    now = time.time()
    with _connect(db_path) as connection:
        for role_key, sort_order in normalized_orders.items():
            connection.execute(
                """
                INSERT INTO packaging_reviewer_role_settings (
                    role_key, scope_configured, sort_order,
                    updated_by_user_id, updated_by_name, updated_at
                )
                VALUES (?, 0, ?, ?, ?, ?)
                ON CONFLICT(role_key) DO UPDATE SET
                    sort_order = excluded.sort_order,
                    updated_by_user_id = excluded.updated_by_user_id,
                    updated_by_name = excluded.updated_by_name,
                    updated_at = excluded.updated_at
                """,
                (
                    role_key,
                    sort_order,
                    updated_by_user_id,
                    _as_text(updated_by_name, label="更新人", limit=120),
                    now,
                ),
            )
    return {
        "role_sort_orders": normalized_orders,
        "updated_by_user_id": updated_by_user_id,
        "updated_by_name": str(updated_by_name or "").strip(),
        "updated_at": now,
    }


def set_reviewer_role_members(
    db_path: Path,
    *,
    role_key: str,
    user_ids: list[int] | tuple[int, ...] | set[int],
    user_sort_orders: dict[int, int] | None = None,
    role_sort_order: int | None = None,
    updated_by_user_id: int | None = None,
    updated_by_name: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_role = _as_text(role_key, label="审核角色", required=True, limit=80)
    normalized_user_ids: list[int] = []
    seen: set[int] = set()
    for raw_user_id in user_ids:
        try:
            user_id = int(raw_user_id)
        except Exception:
            continue
        if user_id <= 0 or user_id in seen:
            continue
        seen.add(user_id)
        normalized_user_ids.append(user_id)

    now = time.time()
    normalized_user_sort_orders: dict[int, int] = {}
    for raw_user_id, raw_sort_order in dict(user_sort_orders or {}).items():
        try:
            user_id = int(raw_user_id)
            sort_order = int(raw_sort_order)
        except Exception:
            continue
        if user_id > 0:
            normalized_user_sort_orders[user_id] = max(sort_order, 0)

    with _connect(db_path) as connection:
        if role_sort_order is None:
            setting_row = connection.execute(
                "SELECT sort_order FROM packaging_reviewer_role_settings WHERE role_key = ?",
                (normalized_role,),
            ).fetchone()
            normalized_role_sort_order = int(setting_row["sort_order"] or 0) if setting_row else 0
        else:
            try:
                normalized_role_sort_order = int(role_sort_order)
            except Exception:
                normalized_role_sort_order = 0
            normalized_role_sort_order = max(normalized_role_sort_order, 0)
        connection.execute(
            """
            INSERT INTO packaging_reviewer_role_settings (
                role_key, scope_configured, sort_order,
                updated_by_user_id, updated_by_name, updated_at
            )
            VALUES (?, 1, ?, ?, ?, ?)
            ON CONFLICT(role_key) DO UPDATE SET
                scope_configured = 1,
                sort_order = excluded.sort_order,
                updated_by_user_id = excluded.updated_by_user_id,
                updated_by_name = excluded.updated_by_name,
                updated_at = excluded.updated_at
            """,
            (
                normalized_role,
                normalized_role_sort_order,
                updated_by_user_id,
                _as_text(updated_by_name, label="更新人", limit=120),
                now,
            ),
        )
        connection.execute(
            "DELETE FROM packaging_reviewer_role_members WHERE role_key = ?",
            (normalized_role,),
        )
        for sort_index, user_id in enumerate(normalized_user_ids):
            sort_order = normalized_user_sort_orders.get(user_id, sort_index + 1)
            connection.execute(
                """
                INSERT INTO packaging_reviewer_role_members (
                    role_key, user_id, sort_order, assigned_by_user_id, assigned_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (normalized_role, user_id, sort_order, updated_by_user_id, now),
            )
    return {
        "role_key": normalized_role,
        "user_ids": normalized_user_ids,
        "updated_by_user_id": updated_by_user_id,
        "updated_by_name": str(updated_by_name or "").strip(),
        "updated_at": now,
    }


def _reference_keycodes(row: dict[str, Any]) -> list[str]:
    keycodes: list[str] = []
    for key in ("kmart_keycode", "target_keycode"):
        value = str(row.get(key) or "").strip()
        if value and value not in keycodes:
            keycodes.append(value)
    return keycodes


def _json_loads_object(value: object, *, fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        decoded = json.loads(str(value or "{}"))
    except Exception:
        return dict(fallback or {})
    return decoded if isinstance(decoded, dict) else dict(fallback or {})


def _json_loads_list(value: object) -> list[Any]:
    try:
        decoded = json.loads(str(value or "[]"))
    except Exception:
        return []
    return decoded if isinstance(decoded, list) else []


def _reference_upload_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row_to_dict(row)
    if not item:
        return None
    item["columns"] = _json_loads_list(item.pop("columns_json", "[]"))
    return item


def save_reference_upload(
    db_path: Path,
    *,
    payload: dict[str, Any],
    stored_relpath: str = "",
    uploaded_by_user_id: int | None = None,
    uploaded_by_name: str = "",
    uploaded_at: float | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = float(uploaded_at or time.time())
    rows = [dict(row) for row in list(payload.get("rows") or []) if isinstance(row, dict)]
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO packaging_reference_uploads (
                source_filename, stored_relpath, sheet_name, schema, format_label,
                header_row, row_count, columns_json,
                uploaded_by_user_id, uploaded_by_name, uploaded_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _as_text(payload.get("source_filename"), label="基准表文件名", required=True, limit=255),
                _as_text(stored_relpath or payload.get("stored_relpath"), label="基准表存储路径", limit=500),
                _as_text(payload.get("sheet_name"), label="工作表", limit=160),
                _as_text(payload.get("schema"), label="基准表格式", limit=120),
                _as_text(payload.get("format_label"), label="基准表格式名称", limit=160),
                max(int(payload.get("header_row") or 0), 0),
                len(rows),
                json.dumps(list(payload.get("columns") or []), ensure_ascii=False, separators=(",", ":")),
                uploaded_by_user_id,
                _as_text(uploaded_by_name, label="上传人", limit=120),
                now,
            ),
        )
        upload_id = int(cursor.lastrowid)
        for row in rows:
            keycodes = _reference_keycodes(row)
            connection.execute(
                """
                INSERT INTO packaging_reference_rows (
                    upload_id, source_filename, source_row_number, primary_keycode,
                    kmart_keycode, target_keycode, apn_label, product_description,
                    search_text, row_json, uploaded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    upload_id,
                    _as_text(payload.get("source_filename"), label="基准表文件名", limit=255),
                    max(int(row.get("row_number") or 0), 0),
                    keycodes[0] if keycodes else "",
                    str(row.get("kmart_keycode") or "").strip(),
                    str(row.get("target_keycode") or "").strip(),
                    str(row.get("apn_label") or "").strip(),
                    _bounded_text(row.get("product_description"), limit=500),
                    _bounded_text(row.get("search_text"), limit=2000),
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
    upload = get_reference_upload(db_path, upload_id)
    if upload is None:
        raise RuntimeError("包装基准表保存后读取失败。")
    return upload


def get_reference_upload(db_path: Path, upload_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, source_filename, stored_relpath, sheet_name, schema, format_label,
                   header_row, row_count, columns_json,
                   uploaded_by_user_id, uploaded_by_name, uploaded_at
            FROM packaging_reference_uploads
            WHERE id = ?
            """,
            (int(upload_id),),
        ).fetchone()
    return _reference_upload_to_dict(row)


def list_reference_uploads(db_path: Path, *, limit: int = 20) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, source_filename, stored_relpath, sheet_name, schema, format_label,
                   header_row, row_count, columns_json,
                   uploaded_by_user_id, uploaded_by_name, uploaded_at
            FROM packaging_reference_uploads
            ORDER BY uploaded_at DESC, id DESC
            LIMIT ?
            """,
            (max(int(limit or 20), 1),),
        ).fetchall()
    return [item for item in (_reference_upload_to_dict(row) for row in rows) if item]


def build_latest_reference_payload(db_path: Path) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        latest_row = connection.execute(
            """
            SELECT id, source_filename, stored_relpath, sheet_name, schema, format_label,
                   header_row, row_count, columns_json,
                   uploaded_by_user_id, uploaded_by_name, uploaded_at
            FROM packaging_reference_uploads
            ORDER BY uploaded_at DESC, id DESC
            LIMIT 1
            """
        ).fetchone()
        if latest_row is None:
            return None
        upload_count = int(
            connection.execute("SELECT COUNT(*) AS value FROM packaging_reference_uploads").fetchone()["value"]
            or 0
        )
        row_records = connection.execute(
            """
            SELECT r.id, r.row_json, r.uploaded_at, r.source_filename, r.source_row_number
            FROM packaging_reference_rows r
            JOIN packaging_reference_uploads u ON u.id = r.upload_id
            ORDER BY r.uploaded_at ASC, r.upload_id ASC, r.source_row_number ASC, r.id ASC
            """
        ).fetchall()

    latest = _reference_upload_to_dict(latest_row)
    if not latest:
        return None

    effective_rows_by_id: dict[int, dict[str, Any]] = {}
    identity_keys: dict[int, set[str]] = {}
    key_to_identity: dict[str, int] = {}
    rows_without_key: list[dict[str, Any]] = []
    for record in row_records:
        row = _json_loads_object(record["row_json"])
        if not row:
            continue
        row["reference_source_filename"] = str(record["source_filename"] or "")
        row["reference_uploaded_at"] = float(record["uploaded_at"] or 0)
        row["reference_row_id"] = int(record["id"] or 0)
        keycodes = _reference_keycodes(row)
        if not keycodes:
            rows_without_key.append(row)
            continue

        replaced_identities = {key_to_identity[keycode] for keycode in keycodes if keycode in key_to_identity}
        for identity in replaced_identities:
            effective_rows_by_id.pop(identity, None)
            for old_keycode in identity_keys.pop(identity, set()):
                key_to_identity.pop(old_keycode, None)

        identity = int(record["id"])
        effective_rows_by_id[identity] = row
        identity_keys[identity] = set(keycodes)
        for keycode in keycodes:
            key_to_identity[keycode] = identity

    effective_rows = list(effective_rows_by_id.values()) + rows_without_key
    effective_rows.sort(
        key=lambda row: (
            -float(row.get("reference_uploaded_at") or 0),
            int(row.get("row_number") or 0),
            int(row.get("reference_row_id") or 0),
        )
    )
    return {
        "version": 3,
        "schema": latest.get("schema") or "",
        "format_label": latest.get("format_label") or "",
        "source_filename": latest.get("source_filename") or "",
        "stored_relpath": latest.get("stored_relpath") or "",
        "sheet_name": latest.get("sheet_name") or "",
        "header_row": int(latest.get("header_row") or 0),
        "row_count": len(effective_rows),
        "effective_row_count": len(effective_rows),
        "latest_upload_row_count": int(latest.get("row_count") or 0),
        "upload_count": upload_count,
        "stored_upload_count": upload_count,
        "uploaded_at": float(latest.get("uploaded_at") or 0),
        "uploaded_by_user_id": latest.get("uploaded_by_user_id"),
        "uploaded_by_name": latest.get("uploaded_by_name") or "",
        "rows": effective_rows,
        "columns": list(latest.get("columns") or []),
    }


def create_project(
    db_path: Path,
    *,
    title: str,
    keycode: str = "",
    customer: str = "",
    description: str = "",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    normalized_title = _as_text(title, label="项目名称", required=True, limit=180)
    normalized_keycode = _as_text(keycode, label="产品编号", limit=120)
    normalized_customer = _as_text(customer, label="客户", limit=120)
    identity_key = _project_identity_key(
        title=normalized_title,
        keycode=normalized_keycode,
        customer=normalized_customer,
    )
    with _connect(db_path) as connection:
        try:
            cursor = connection.execute(
                """
                INSERT INTO packaging_projects (
                    title, keycode, customer, identity_key, description, status,
                    created_by_user_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'reviewing', ?, ?, ?)
                """,
                (
                    normalized_title,
                    normalized_keycode,
                    normalized_customer,
                    identity_key,
                    _as_text(description, label="备注", limit=1000),
                    created_by_user_id,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if "packaging_projects.identity_key" in str(exc):
                raise ValueError("同名、同产品编号和同客户的包装项目已存在。") from exc
            raise
        project_id = int(cursor.lastrowid)
    project = get_project(db_path, project_id)
    if project is None:
        raise RuntimeError("包装设计稿项目创建后读取失败。")
    return project


def find_active_project_by_identity(
    db_path: Path,
    *,
    title: object,
    keycode: object = "",
    customer: object = "",
) -> dict[str, Any] | None:
    """Look up one active project by its durable normalized identity."""
    ensure_store(db_path)
    identity_key = _project_identity_key(title=title, keycode=keycode, customer=customer)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id
            FROM packaging_projects
            WHERE identity_key = ?
              AND archived_at IS NULL
              AND deleted_at IS NULL
            LIMIT 1
            """,
            (identity_key,),
        ).fetchone()
    if row is None:
        return None
    return get_project(db_path, int(row["id"]))


def get_project(db_path: Path, project_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT
                p.id, p.title, p.keycode, p.customer, p.description, p.status,
                p.current_version_id, p.created_by_user_id, p.sent_by_user_id,
                p.created_at, p.updated_at, p.sent_at,
                p.archived_at, p.archived_by_user_id, p.deleted_at, p.deleted_by_user_id,
                v.version_label AS current_version_label,
                v.original_name AS current_original_name,
                v.mimetype AS current_mimetype,
                v.size_bytes AS current_size_bytes,
                v.created_at AS current_version_created_at
            FROM packaging_projects p
            LEFT JOIN packaging_versions v ON v.id = p.current_version_id
            WHERE p.id = ?
            """,
            (int(project_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_projects(
    db_path: Path,
    *,
    query: str = "",
    status: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    search = str(query or "").strip().lower()
    status_filter = str(status or "").strip().lower()
    where: list[str] = []
    params: list[object] = []
    if search:
        token = f"%{search}%"
        where.append(
            """
            (
                lower(p.title) LIKE ?
                OR lower(p.keycode) LIKE ?
                OR lower(p.customer) LIKE ?
                OR lower(p.description) LIKE ?
            )
            """
        )
        params.extend([token, token, token, token])
    if status_filter == "archived":
        where.append("p.archived_at IS NOT NULL AND p.deleted_at IS NULL")
    elif status_filter == "deleted":
        where.append("p.deleted_at IS NOT NULL")
    else:
        where.append("p.deleted_at IS NULL")
        where.append("p.archived_at IS NULL")
    if status_filter and status_filter not in {"archived", "deleted"}:
        where.append("p.status = ?")
        params.append(status_filter)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    params.append(int(limit))
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT
                p.id, p.title, p.keycode, p.customer, p.description, p.status,
                p.current_version_id, p.created_by_user_id, p.sent_by_user_id,
                p.created_at, p.updated_at, p.sent_at,
                p.archived_at, p.archived_by_user_id, p.deleted_at, p.deleted_by_user_id,
                v.version_label AS current_version_label,
                v.original_name AS current_original_name,
                v.mimetype AS current_mimetype,
                v.size_bytes AS current_size_bytes,
                v.created_at AS current_version_created_at,
                COUNT(DISTINCT c.id) AS comment_count
            FROM packaging_projects p
            LEFT JOIN packaging_versions v ON v.id = p.current_version_id
            LEFT JOIN packaging_comments c ON c.project_id = p.id AND c.deleted_at IS NULL
            {where_sql}
            GROUP BY p.id
            ORDER BY p.updated_at DESC, p.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["comment_count"] = int(item.get("comment_count") or 0)
        result.append(item)
    return result


def add_version(
    db_path: Path,
    *,
    project_id: int,
    version_label: str,
    notes: str = "",
    original_name: str,
    stored_relpath: str,
    mimetype: str = "",
    size_bytes: int = 0,
    uploaded_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    normalized_version_label = _as_text(version_label, label="版本号", limit=80)
    version_key = _version_label_key(normalized_version_label)
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        project_row = connection.execute(
            "SELECT archived_at, deleted_at FROM packaging_projects WHERE id = ?",
            (int(project_id),),
        ).fetchone()
        if project_row is None:
            raise ValueError("包装设计稿项目不存在。")
        if project_row["deleted_at"] is not None:
            raise ValueError("包装设计稿项目已删除，不能上传新版。")
        if project_row["archived_at"] is not None:
            raise ValueError("包装设计稿项目已存档，不能上传新版。")
        try:
            cursor = connection.execute(
                """
                INSERT INTO packaging_versions (
                    project_id, version_label, version_key, notes, original_name, stored_relpath,
                    mimetype, size_bytes, uploaded_by_user_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(project_id),
                    normalized_version_label,
                    version_key,
                    _as_text(notes, label="版本说明", limit=1000),
                    _as_text(original_name, label="原文件名", required=True, limit=255),
                    _as_text(stored_relpath, label="存储路径", required=True, limit=500),
                    _as_text(mimetype, label="MIME", limit=160),
                    max(int(size_bytes or 0), 0),
                    uploaded_by_user_id,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if "packaging_versions.project_id, packaging_versions.version_key" in str(exc):
                raise ValueError(f"版本号 {normalized_version_label or '空白'} 已存在，请使用新的版本号。") from exc
            raise
        version_id = int(cursor.lastrowid)
        connection.execute(
            """
            UPDATE packaging_projects
            SET current_version_id = ?, status = 'reviewing', updated_at = ?, sent_at = NULL, sent_by_user_id = NULL
            WHERE id = ?
            """,
            (version_id, now, int(project_id)),
        )
    version = get_version(db_path, version_id)
    if version is None:
        raise RuntimeError("包装设计稿版本保存后读取失败。")
    return version


def rollback_version(
    db_path: Path,
    *,
    project_id: int,
    version_id: int,
    previous_project: dict[str, Any],
) -> None:
    """Remove an uncompleted workflow version and restore its project snapshot.

    This is intentionally narrow: the caller must still own the per-project
    workflow lock, and the version being removed must remain the project's
    current version.  Refusing a stale rollback prevents one failed request
    from erasing a later successful upload.
    """
    ensure_store(db_path)
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT current_version_id FROM packaging_projects WHERE id = ?",
            (int(project_id),),
        ).fetchone()
        if row is None:
            raise ValueError("包装设计稿项目不存在。")
        if int(row["current_version_id"] or 0) != int(version_id):
            raise RuntimeError("包装设计稿版本回滚已过期，已拒绝覆盖较新的版本。")
        connection.execute(
            "DELETE FROM packaging_versions WHERE id = ? AND project_id = ?",
            (int(version_id), int(project_id)),
        )
        connection.execute(
            """
            UPDATE packaging_projects
            SET current_version_id = ?, status = ?, sent_by_user_id = ?,
                sent_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                previous_project.get("current_version_id"),
                str(previous_project.get("status") or "reviewing"),
                previous_project.get("sent_by_user_id"),
                previous_project.get("sent_at"),
                float(previous_project.get("updated_at") or time.time()),
                int(project_id),
            ),
        )


def rollback_decision(
    db_path: Path,
    *,
    project_id: int,
    version_id: int,
    role_key: str,
    committed_decision: dict[str, Any],
    previous_decision: dict[str, Any] | None,
    previous_project: dict[str, Any],
) -> None:
    """Restore a decision and project status after an integration failure.

    The committed decision id/timestamp guard prevents a delayed compensator
    from deleting a newer reviewer update.
    """
    ensure_store(db_path)
    normalized_role = _as_text(role_key, label="确认角色", required=True, limit=40)
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute(
            """
            SELECT id, decided_at
            FROM packaging_decisions
            WHERE project_id = ? AND version_id = ? AND role_key = ?
            """,
            (int(project_id), int(version_id), normalized_role),
        ).fetchone()
        if (
            current is None
            or int(current["id"]) != int(committed_decision.get("id") or 0)
            or float(current["decided_at"] or 0) != float(committed_decision.get("decided_at") or 0)
        ):
            raise RuntimeError("包装审批确认回滚已过期，已拒绝覆盖较新的确认。")
        project_row = connection.execute(
            "SELECT current_version_id FROM packaging_projects WHERE id = ?",
            (int(project_id),),
        ).fetchone()
        if project_row is None or int(project_row["current_version_id"] or 0) != int(version_id):
            raise RuntimeError("包装审批确认回滚已过期，当前版本已经变化。")

        connection.execute(
            "DELETE FROM packaging_decisions WHERE id = ?",
            (int(committed_decision["id"]),),
        )
        if previous_decision is not None:
            connection.execute(
                """
                INSERT INTO packaging_decisions (
                    id, project_id, version_id, role_key, decision, note,
                    decided_by_user_id, decided_by_name, decided_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(previous_decision["id"]),
                    int(previous_decision["project_id"]),
                    int(previous_decision["version_id"]),
                    str(previous_decision["role_key"]),
                    str(previous_decision["decision"]),
                    str(previous_decision.get("note") or ""),
                    previous_decision.get("decided_by_user_id"),
                    str(previous_decision.get("decided_by_name") or ""),
                    float(previous_decision["decided_at"]),
                ),
            )
        connection.execute(
            "UPDATE packaging_projects SET status = ?, updated_at = ? WHERE id = ?",
            (
                str(previous_project.get("status") or "reviewing"),
                float(previous_project.get("updated_at") or time.time()),
                int(project_id),
            ),
        )


def rollback_archive(
    db_path: Path,
    *,
    project_id: int,
    committed_project: dict[str, Any],
    previous_project: dict[str, Any],
) -> None:
    """Restore a project archive snapshot unless another transition won."""
    ensure_store(db_path)
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute(
            "SELECT archived_at, archived_by_user_id FROM packaging_projects WHERE id = ?",
            (int(project_id),),
        ).fetchone()
        if current is None:
            raise ValueError("包装设计稿项目不存在。")
        if (
            float(current["archived_at"] or 0) != float(committed_project.get("archived_at") or 0)
            or current["archived_by_user_id"] != committed_project.get("archived_by_user_id")
        ):
            raise RuntimeError("包装审批存档回滚已过期，已拒绝覆盖较新的状态。")
        connection.execute(
            """
            UPDATE packaging_projects
            SET archived_at = ?, archived_by_user_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                previous_project.get("archived_at"),
                previous_project.get("archived_by_user_id"),
                float(previous_project.get("updated_at") or time.time()),
                int(project_id),
            ),
        )


def hard_delete_project(db_path: Path, *, project_id: int) -> bool:
    """Delete a workflow-created project while its identity lock is held."""
    ensure_store(db_path)
    with _connect(db_path) as connection:
        cursor = connection.execute(
            "DELETE FROM packaging_projects WHERE id = ?",
            (int(project_id),),
        )
    return bool(cursor.rowcount)


def get_version(db_path: Path, version_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, project_id, version_label, notes, original_name, stored_relpath,
                   mimetype, size_bytes, uploaded_by_user_id, created_at
            FROM packaging_versions
            WHERE id = ?
            """,
            (int(version_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_versions(db_path: Path, *, project_id: int) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, project_id, version_label, notes, original_name, stored_relpath,
                   mimetype, size_bytes, uploaded_by_user_id, created_at
            FROM packaging_versions
            WHERE project_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(project_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def list_decisions(db_path: Path, *, project_id: int, version_id: int | None = None) -> list[dict[str, Any]]:
    ensure_store(db_path)
    params: list[object] = [int(project_id)]
    where = "WHERE project_id = ?"
    if version_id is not None:
        where += " AND version_id = ?"
        params.append(int(version_id))
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, project_id, version_id, role_key, decision, note,
                   decided_by_user_id, decided_by_name, decided_at
            FROM packaging_decisions
            {where}
            ORDER BY decided_at DESC, id DESC
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def set_decision(
    db_path: Path,
    *,
    project_id: int,
    version_id: int,
    role_key: str,
    decision: str,
    note: str = "",
    decided_by_user_id: int | None = None,
    decided_by_name: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_decision = str(decision or "").strip().lower()
    if normalized_decision not in {"approved", "changes_requested"}:
        raise ValueError("确认状态无效。")
    normalized_role = _as_text(role_key, label="确认角色", required=True, limit=40)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        version_row = connection.execute(
            """
            SELECT v.project_id, p.archived_at, p.deleted_at
            FROM packaging_versions v
            JOIN packaging_projects p ON p.id = v.project_id
            WHERE v.id = ?
            """,
            (int(version_id),),
        ).fetchone()
        if version_row is None or int(version_row["project_id"]) != int(project_id):
            raise ValueError("版本不存在或不属于当前项目。")
        if version_row["deleted_at"] is not None:
            raise ValueError("包装设计稿项目已删除，不能提交确认。")
        if version_row["archived_at"] is not None:
            raise ValueError("包装设计稿项目已存档，不能提交确认。")
        connection.execute(
            """
            INSERT INTO packaging_decisions (
                project_id, version_id, role_key, decision, note,
                decided_by_user_id, decided_by_name, decided_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(version_id, role_key) DO UPDATE SET
                decision = excluded.decision,
                note = excluded.note,
                decided_by_user_id = excluded.decided_by_user_id,
                decided_by_name = excluded.decided_by_name,
                decided_at = excluded.decided_at
            """,
            (
                int(project_id),
                int(version_id),
                normalized_role,
                normalized_decision,
                _as_text(note, label="确认备注", limit=1000),
                decided_by_user_id,
                _as_text(decided_by_name, label="确认人", limit=120),
                now,
            ),
        )
        status = "needs_revision" if normalized_decision == "changes_requested" else "reviewing"
        connection.execute(
            "UPDATE packaging_projects SET status = ?, updated_at = ? WHERE id = ?",
            (status, now, int(project_id)),
        )
    decision_row = next(
        (item for item in list_decisions(db_path, project_id=project_id, version_id=version_id) if item["role_key"] == normalized_role),
        None,
    )
    if decision_row is None:
        raise RuntimeError("确认记录保存后读取失败。")
    return decision_row


def delete_decision(
    db_path: Path,
    *,
    project_id: int,
    version_id: int,
    role_key: str,
) -> bool:
    ensure_store(db_path)
    normalized_role = _as_text(role_key, label="确认角色", required=True, limit=40)
    version = get_version(db_path, int(version_id))
    if version is None or int(version["project_id"]) != int(project_id):
        raise ValueError("版本不存在或不属于当前项目。")
    now = time.time()
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            DELETE FROM packaging_decisions
            WHERE project_id = ? AND version_id = ? AND role_key = ?
            """,
            (int(project_id), int(version_id), normalized_role),
        )
        if cursor.rowcount:
            connection.execute(
                "UPDATE packaging_projects SET status = 'reviewing', updated_at = ? WHERE id = ?",
                (now, int(project_id)),
            )
    return bool(cursor.rowcount)


def update_project_status(db_path: Path, *, project_id: int, status: str) -> dict[str, Any]:
    ensure_store(db_path)
    normalized = _as_text(status, label="项目状态", required=True, limit=40)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            "UPDATE packaging_projects SET status = ?, updated_at = ? WHERE id = ?",
            (normalized, now, int(project_id)),
        )
    project = get_project(db_path, int(project_id))
    if project is None:
        raise ValueError("包装设计稿项目不存在。")
    return project


def mark_sent_to_customer(
    db_path: Path,
    *,
    project_id: int,
    sent_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE packaging_projects
            SET status = 'sent_to_customer', sent_by_user_id = ?, sent_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (sent_by_user_id, now, now, int(project_id)),
        )
    project = get_project(db_path, int(project_id))
    if project is None:
        raise ValueError("包装设计稿项目不存在。")
    return project


def rollback_sent_to_customer(
    db_path: Path,
    *,
    project_id: int,
    committed_project: dict[str, Any],
    previous_project: dict[str, Any],
) -> None:
    """Restore the pre-completion project snapshot if no later writer won."""

    ensure_store(db_path)
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute(
            """
            SELECT status, sent_by_user_id, sent_at
            FROM packaging_projects
            WHERE id = ?
            """,
            (int(project_id),),
        ).fetchone()
        if current is None:
            raise ValueError("包装设计稿项目不存在。")
        if (
            str(current["status"] or "") != str(committed_project.get("status") or "")
            or current["sent_by_user_id"] != committed_project.get("sent_by_user_id")
            or float(current["sent_at"] or 0) != float(committed_project.get("sent_at") or 0)
        ):
            raise RuntimeError("包装审批内部完成回滚已过期，已拒绝覆盖较新的状态。")
        connection.execute(
            """
            UPDATE packaging_projects
            SET status = ?, sent_by_user_id = ?, sent_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                str(previous_project.get("status") or "reviewing"),
                previous_project.get("sent_by_user_id"),
                previous_project.get("sent_at"),
                float(previous_project.get("updated_at") or time.time()),
                int(project_id),
            ),
        )


def archive_project(
    db_path: Path,
    *,
    project_id: int,
    archived_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE packaging_projects
            SET archived_at = ?, archived_by_user_id = ?, updated_at = ?
            WHERE id = ? AND deleted_at IS NULL
            """,
            (now, archived_by_user_id, now, int(project_id)),
        )
    project = get_project(db_path, int(project_id))
    if project is None:
        raise ValueError("包装设计稿项目不存在。")
    return project


def soft_delete_project(
    db_path: Path,
    *,
    project_id: int,
    deleted_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        updated = connection.execute(
            """
            UPDATE packaging_projects
            SET deleted_at = ?, deleted_by_user_id = ?, updated_at = ?
            WHERE id = ? AND deleted_at IS NULL
            """,
            (now, deleted_by_user_id, now, int(project_id)),
        )
        if int(updated.rowcount or 0) != 1:
            existing = connection.execute(
                "SELECT deleted_at FROM packaging_projects WHERE id = ?",
                (int(project_id),),
            ).fetchone()
            if existing is None:
                raise ValueError("包装设计稿项目不存在。")
            raise ValueError("包装设计稿项目已删除。")
    project = get_project(db_path, int(project_id))
    if project is None:
        raise ValueError("包装设计稿项目不存在。")
    return project


def restore_project(
    db_path: Path,
    *,
    project_id: int,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE packaging_projects
            SET archived_at = NULL,
                archived_by_user_id = NULL,
                deleted_at = NULL,
                deleted_by_user_id = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (now, int(project_id)),
        )
    project = get_project(db_path, int(project_id))
    if project is None:
        raise ValueError("包装设计稿项目不存在。")
    return project


def add_comment(
    db_path: Path,
    *,
    project_id: int,
    version_id: int | None = None,
    parent_comment_id: int | None = None,
    role_key: str = "",
    comment_text: str,
    marker_x: float | None = None,
    marker_y: float | None = None,
    marker_x2: float | None = None,
    marker_y2: float | None = None,
    marker_page: int = 1,
    marker_tool: str = "pin",
    created_by_user_id: int | None = None,
    created_by_name: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    if get_project(db_path, int(project_id)) is None:
        raise ValueError("包装设计稿项目不存在。")
    if version_id is not None:
        version = get_version(db_path, int(version_id))
        if version is None or int(version["project_id"]) != int(project_id):
            raise ValueError("版本不存在或不属于当前项目。")
    if parent_comment_id is not None:
        parent = get_comment(db_path, int(parent_comment_id))
        if parent is None or int(parent["project_id"]) != int(project_id):
            raise ValueError("回复的评论不存在或不属于当前项目。")
    if marker_x is not None and not (0 <= float(marker_x) <= 100):
        raise ValueError("标记横向位置无效。")
    if marker_y is not None and not (0 <= float(marker_y) <= 100):
        raise ValueError("标记纵向位置无效。")
    if marker_x2 is not None and not (0 <= float(marker_x2) <= 100):
        raise ValueError("标记区域横向位置无效。")
    if marker_y2 is not None and not (0 <= float(marker_y2) <= 100):
        raise ValueError("标记区域纵向位置无效。")
    normalized_marker_page = max(int(marker_page or 1), 1)
    normalized_marker_tool = _as_text(marker_tool, label="标记方式", limit=24) or "pin"
    now = time.time()
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO packaging_comments (
                project_id, version_id, parent_comment_id, role_key, comment_text, marker_x, marker_y, marker_x2, marker_y2, marker_page,
                marker_tool, created_by_user_id, created_by_name, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(project_id),
                int(version_id) if version_id is not None else None,
                int(parent_comment_id) if parent_comment_id is not None else None,
                _as_text(role_key, label="留言角色", limit=40),
                _as_text(comment_text, label="留言内容", required=True, limit=2000),
                float(marker_x) if marker_x is not None else None,
                float(marker_y) if marker_y is not None else None,
                float(marker_x2) if marker_x2 is not None else None,
                float(marker_y2) if marker_y2 is not None else None,
                normalized_marker_page,
                normalized_marker_tool,
                created_by_user_id,
                _as_text(created_by_name, label="留言人", limit=120),
                now,
            ),
        )
        comment_id = int(cursor.lastrowid)
        connection.execute(
            "UPDATE packaging_projects SET updated_at = ? WHERE id = ?",
            (now, int(project_id)),
        )
    return get_comment(db_path, comment_id) or {}


def set_comment_resolved(
    db_path: Path,
    *,
    comment_id: int,
    resolved: bool,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time() if resolved else None
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE packaging_comments
            SET resolved_at = ?, resolved_by_user_id = ?
            WHERE id = ? AND deleted_at IS NULL
            """,
            (now, user_id if resolved else None, int(comment_id)),
        )
        row = connection.execute("SELECT project_id FROM packaging_comments WHERE id = ? AND deleted_at IS NULL", (int(comment_id),)).fetchone()
        if row:
            connection.execute("UPDATE packaging_projects SET updated_at = ? WHERE id = ?", (time.time(), int(row["project_id"])))
    comment = get_comment(db_path, int(comment_id))
    if comment is None:
        raise ValueError("评论不存在。")
    return comment


def set_comment_starred(
    db_path: Path,
    *,
    comment_id: int,
    starred: bool,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time() if starred else None
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE packaging_comments
            SET starred_at = ?, starred_by_user_id = ?
            WHERE id = ? AND deleted_at IS NULL
            """,
            (now, user_id if starred else None, int(comment_id)),
        )
        row = connection.execute("SELECT project_id FROM packaging_comments WHERE id = ? AND deleted_at IS NULL", (int(comment_id),)).fetchone()
        if row:
            connection.execute("UPDATE packaging_projects SET updated_at = ? WHERE id = ?", (time.time(), int(row["project_id"])))
    comment = get_comment(db_path, int(comment_id))
    if comment is None:
        raise ValueError("评论不存在。")
    return comment


def delete_comment(
    db_path: Path,
    *,
    comment_id: int,
    user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        root = connection.execute(
            """
            SELECT id, project_id, version_id, parent_comment_id
            FROM packaging_comments
            WHERE id = ? AND deleted_at IS NULL
            """,
            (int(comment_id),),
        ).fetchone()
        if root is None:
            raise ValueError("评论不存在。")
        target_ids = [int(root["id"])]
        queue = [int(root["id"])]
        while queue:
            placeholders = ",".join("?" for _ in queue)
            rows = connection.execute(
                f"""
                SELECT id
                FROM packaging_comments
                WHERE deleted_at IS NULL AND parent_comment_id IN ({placeholders})
                """,
                tuple(queue),
            ).fetchall()
            queue = [int(row["id"]) for row in rows if int(row["id"]) not in target_ids]
            target_ids.extend(queue)
        placeholders = ",".join("?" for _ in target_ids)
        connection.execute(
            f"""
            UPDATE packaging_comments
            SET deleted_at = ?, deleted_by_user_id = ?
            WHERE id IN ({placeholders}) AND deleted_at IS NULL
            """,
            (now, user_id, *target_ids),
        )
        connection.execute(
            "UPDATE packaging_projects SET updated_at = ? WHERE id = ?",
            (now, int(root["project_id"])),
        )
    comment = get_comment(db_path, int(comment_id), include_deleted=True)
    if comment is None:
        raise ValueError("评论不存在。")
    return comment


def add_comment_attachment(
    db_path: Path,
    *,
    comment_id: int,
    original_name: str,
    stored_relpath: str,
    mimetype: str = "",
    size_bytes: int = 0,
    uploaded_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    if get_comment(db_path, int(comment_id)) is None:
        raise ValueError("评论不存在。")
    now = time.time()
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO packaging_comment_attachments (
                comment_id, original_name, stored_relpath, mimetype,
                size_bytes, uploaded_by_user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(comment_id),
                _as_text(original_name, label="附件名称", required=True, limit=255),
                _as_text(stored_relpath, label="附件路径", required=True, limit=500),
                _as_text(mimetype, label="MIME", limit=160),
                max(int(size_bytes or 0), 0),
                uploaded_by_user_id,
                now,
            ),
        )
        attachment_id = int(cursor.lastrowid)
    return get_comment_attachment(db_path, attachment_id) or {}


def get_comment_attachment(db_path: Path, attachment_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, comment_id, original_name, stored_relpath, mimetype,
                   size_bytes, uploaded_by_user_id, created_at
            FROM packaging_comment_attachments
            WHERE id = ?
            """,
            (int(attachment_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_comment_attachments(db_path: Path, *, project_id: int) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT a.id, a.comment_id, a.original_name, a.stored_relpath,
                   a.mimetype, a.size_bytes, a.uploaded_by_user_id, a.created_at
            FROM packaging_comment_attachments a
            INNER JOIN packaging_comments c ON c.id = a.comment_id
            WHERE c.project_id = ?
            ORDER BY a.created_at DESC, a.id DESC
            """,
            (int(project_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def add_event(
    db_path: Path,
    *,
    event_type: str,
    project_id: int | None = None,
    version_id: int | None = None,
    comment_id: int | None = None,
    actor_user_id: int | None = None,
    actor_name: str = "",
    message: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    metadata_json = "{}"
    if metadata:
        metadata_json = json_dumps(metadata)
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO packaging_events (
                project_id, version_id, comment_id, event_type, actor_user_id,
                actor_name, message, metadata_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(project_id) if project_id is not None else None,
                int(version_id) if version_id is not None else None,
                int(comment_id) if comment_id is not None else None,
                _as_text(event_type, label="事件类型", required=True, limit=80),
                actor_user_id,
                _as_text(actor_name, label="操作人", limit=120),
                _as_text(message, label="事件说明", limit=1000),
                metadata_json,
                now,
            ),
        )
        event_id = int(cursor.lastrowid)
        if project_id is not None:
            connection.execute("UPDATE packaging_projects SET updated_at = ? WHERE id = ?", (now, int(project_id)))
    return get_event(db_path, event_id) or {}


def json_dumps(value: dict[str, Any]) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)


def get_event(db_path: Path, event_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, project_id, version_id, comment_id, event_type, actor_user_id,
                   actor_name, message, metadata_json, created_at
            FROM packaging_events
            WHERE id = ?
            """,
            (int(event_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_event_read_ids(
    db_path: Path,
    *,
    user_key: str,
    event_ids: list[int],
) -> set[int]:
    ensure_store(db_path)
    normalized_user_key = _as_text(user_key, label="已读用户", required=True, limit=160)
    normalized_event_ids = sorted({int(event_id) for event_id in event_ids if int(event_id) > 0})
    if not normalized_event_ids:
        return set()
    placeholders = ",".join("?" for _ in normalized_event_ids)
    params: list[object] = [normalized_user_key, *normalized_event_ids]
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT event_id
            FROM packaging_event_reads
            WHERE user_key = ?
              AND event_id IN ({placeholders})
            """,
            params,
        ).fetchall()
    return {int(row["event_id"]) for row in rows}


def mark_events_read(
    db_path: Path,
    *,
    user_key: str,
    event_ids: list[int],
) -> int:
    ensure_store(db_path)
    normalized_user_key = _as_text(user_key, label="已读用户", required=True, limit=160)
    normalized_event_ids = sorted({int(event_id) for event_id in event_ids if int(event_id) > 0})
    if not normalized_event_ids:
        return 0
    placeholders = ",".join("?" for _ in normalized_event_ids)
    now = time.time()
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id
            FROM packaging_events
            WHERE id IN ({placeholders})
            """,
            normalized_event_ids,
        ).fetchall()
        existing_ids = [int(row["id"]) for row in rows]
        connection.executemany(
            """
            INSERT OR IGNORE INTO packaging_event_reads (event_id, user_key, read_at)
            VALUES (?, ?, ?)
            """,
            [(event_id, normalized_user_key, now) for event_id in existing_ids],
        )
    return len(existing_ids)


def add_ai_review(
    db_path: Path,
    *,
    project_id: int,
    version_id: int | None = None,
    status: str = "success",
    provider: str = "",
    model: str = "",
    extraction_method: str = "",
    language_codes: str = "",
    page_count: int = 0,
    extracted_char_count: int = 0,
    issue_count: int = 0,
    risk_level: str = "",
    summary: str = "",
    result: dict[str, Any] | None = None,
    raw_response: str = "",
    error_message: str = "",
    created_by_user_id: int | None = None,
    created_by_name: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    project = get_project(db_path, int(project_id))
    if project is None:
        raise ValueError("包装设计稿项目不存在。")
    if version_id is not None:
        version = get_version(db_path, int(version_id))
        if version is None or int(version["project_id"]) != int(project_id):
            raise ValueError("版本不存在或不属于当前项目。")
    now = time.time()
    normalized_status = _as_text(status, label="AI预审状态", required=True, limit=40)
    completed_at = None if normalized_status in {"running", "queued"} else now
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO packaging_ai_reviews (
                project_id, version_id, status, provider, model, extraction_method,
                language_codes, page_count, extracted_char_count, issue_count,
                risk_level, summary, result_json, raw_response, error_message,
                created_by_user_id, created_by_name, created_at, completed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(project_id),
                int(version_id) if version_id is not None else None,
                normalized_status,
                _as_text(provider, label="AI服务", limit=80),
                _as_text(model, label="AI模型", limit=120),
                _as_text(extraction_method, label="提取方式", limit=80),
                _as_text(language_codes, label="OCR语言", limit=120),
                max(int(page_count or 0), 0),
                max(int(extracted_char_count or 0), 0),
                max(int(issue_count or 0), 0),
                _as_text(risk_level, label="风险等级", limit=40),
                _as_text(summary, label="AI预审摘要", limit=1000),
                json_dumps(result or {}),
                _as_text(raw_response, label="AI原始响应", limit=120000),
                _as_text(error_message, label="错误信息", limit=1000),
                created_by_user_id,
                _as_text(created_by_name, label="预审人", limit=120),
                now,
                completed_at,
            ),
        )
        review_id = int(cursor.lastrowid)
        connection.execute("UPDATE packaging_projects SET updated_at = ? WHERE id = ?", (now, int(project_id)))
    return get_ai_review(db_path, review_id) or {}


def update_ai_review(
    db_path: Path,
    *,
    review_id: int,
    status: str = "success",
    provider: str = "",
    model: str = "",
    extraction_method: str = "",
    language_codes: str = "",
    page_count: int = 0,
    extracted_char_count: int = 0,
    issue_count: int = 0,
    risk_level: str = "",
    summary: str = "",
    result: dict[str, Any] | None = None,
    raw_response: str = "",
    error_message: str = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    existing = get_ai_review(db_path, int(review_id))
    if existing is None:
        raise ValueError("AI预审记录不存在。")
    now = time.time()
    normalized_status = _as_text(status, label="AI预审状态", required=True, limit=40)
    completed_at = None if normalized_status in {"running", "queued"} else now
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE packaging_ai_reviews
            SET status = ?, provider = ?, model = ?, extraction_method = ?,
                language_codes = ?, page_count = ?, extracted_char_count = ?,
                issue_count = ?, risk_level = ?, summary = ?, result_json = ?,
                raw_response = ?, error_message = ?, completed_at = ?
            WHERE id = ?
            """,
            (
                normalized_status,
                _as_text(provider, label="AI服务", limit=80),
                _as_text(model, label="AI模型", limit=120),
                _as_text(extraction_method, label="提取方式", limit=80),
                _as_text(language_codes, label="OCR语言", limit=120),
                max(int(page_count or 0), 0),
                max(int(extracted_char_count or 0), 0),
                max(int(issue_count or 0), 0),
                _as_text(risk_level, label="风险等级", limit=40),
                _as_text(summary, label="AI预审摘要", limit=1000),
                json_dumps(result or {}),
                _as_text(raw_response, label="AI原始响应", limit=120000),
                _as_text(error_message, label="错误信息", limit=1000),
                completed_at,
                int(review_id),
            ),
        )
        connection.execute("UPDATE packaging_projects SET updated_at = ? WHERE id = ?", (now, int(existing["project_id"])))
    return get_ai_review(db_path, int(review_id)) or {}


def get_ai_review(db_path: Path, review_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, project_id, version_id, status, provider, model, extraction_method,
                   language_codes, page_count, extracted_char_count, issue_count,
                   risk_level, summary, result_json, raw_response, error_message,
                   created_by_user_id, created_by_name, created_at, completed_at
            FROM packaging_ai_reviews
            WHERE id = ?
            """,
            (int(review_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_ai_reviews(
    db_path: Path,
    *,
    project_id: int,
    version_id: int | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    params: list[object] = [int(project_id)]
    version_filter = ""
    if version_id is not None:
        version_filter = " AND version_id = ?"
        params.append(int(version_id))
    params.append(int(limit))
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, project_id, version_id, status, provider, model, extraction_method,
                   language_codes, page_count, extracted_char_count, issue_count,
                   risk_level, summary, result_json, raw_response, error_message,
                   created_by_user_id, created_by_name, created_at, completed_at
            FROM packaging_ai_reviews
            WHERE project_id = ?{version_filter}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def list_ai_review_ignores(db_path: Path, *, review_id: int) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, review_id, project_id, version_id, issue_key,
                   ignored_by_user_id, ignored_by_name, ignored_at
            FROM packaging_ai_review_ignores
            WHERE review_id = ?
            ORDER BY ignored_at DESC, id DESC
            """,
            (int(review_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def set_ai_review_issue_ignored(
    db_path: Path,
    *,
    review_id: int,
    issue_key: str,
    ignored: bool = True,
    ignored_by_user_id: int | None = None,
    ignored_by_name: str = "",
) -> dict[str, Any] | None:
    ensure_store(db_path)
    normalized_issue_key = _as_text(issue_key, label="AI问题标识", required=True, limit=120)
    review = get_ai_review(db_path, int(review_id))
    if review is None:
        raise ValueError("AI预审记录不存在。")
    project_id = int(review["project_id"])
    version_id = int(review["version_id"]) if review.get("version_id") is not None else None
    now = time.time()
    with _connect(db_path) as connection:
        if ignored:
            connection.execute(
                """
                INSERT INTO packaging_ai_review_ignores (
                    review_id, project_id, version_id, issue_key,
                    ignored_by_user_id, ignored_by_name, ignored_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(review_id, issue_key) DO UPDATE SET
                    ignored_by_user_id = excluded.ignored_by_user_id,
                    ignored_by_name = excluded.ignored_by_name,
                    ignored_at = excluded.ignored_at
                """,
                (
                    int(review_id),
                    project_id,
                    version_id,
                    normalized_issue_key,
                    ignored_by_user_id,
                    _as_text(ignored_by_name, label="忽略人", limit=120),
                    now,
                ),
            )
        else:
            connection.execute(
                """
                DELETE FROM packaging_ai_review_ignores
                WHERE review_id = ? AND issue_key = ?
                """,
                (int(review_id), normalized_issue_key),
            )
        connection.execute("UPDATE packaging_projects SET updated_at = ? WHERE id = ?", (now, project_id))
    if not ignored:
        return None
    ignores = list_ai_review_ignores(db_path, review_id=int(review_id))
    return next((item for item in ignores if str(item.get("issue_key") or "") == normalized_issue_key), None)


def list_events(
    db_path: Path,
    *,
    project_id: int | None = None,
    limit: int = 80,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    params: list[object] = []
    where = ""
    if project_id is not None:
        where = "WHERE project_id = ?"
        params.append(int(project_id))
    params.append(int(limit))
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, project_id, version_id, comment_id, event_type, actor_user_id,
                   actor_name, message, metadata_json, created_at
            FROM packaging_events
            {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def _dingtalk_todo_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    item = _row_to_dict(row)
    if not item:
        return None
    item["last_response"] = _json_loads_object(item.pop("last_response_json", "{}"))
    return item


def list_dingtalk_todo_tasks(
    db_path: Path,
    *,
    project_id: int | None = None,
    version_id: int | None = None,
    statuses: list[str] | tuple[str, ...] | set[str] | None = None,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    where: list[str] = []
    params: list[object] = []
    if project_id is not None:
        where.append("project_id = ?")
        params.append(int(project_id))
    if version_id is not None:
        where.append("version_id = ?")
        params.append(int(version_id))
    normalized_statuses = [str(status or "").strip() for status in list(statuses or []) if str(status or "").strip()]
    if normalized_statuses:
        placeholders = ",".join("?" for _ in normalized_statuses)
        where.append(f"status IN ({placeholders})")
        params.extend(normalized_statuses)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"""
            SELECT id, source_id, project_id, version_id, task_type, role_key, user_id,
                   dingtalk_unionid, task_id, subject, detail_url, status, last_error,
                   last_response_json, created_at, updated_at, completed_at
            FROM packaging_dingtalk_todos
            {where_sql}
            ORDER BY updated_at DESC, id DESC
            """,
            params,
        ).fetchall()
    return [item for item in (_dingtalk_todo_to_dict(row) for row in rows) if item]


def get_dingtalk_todo_task(db_path: Path, *, source_id: str) -> dict[str, Any] | None:
    ensure_store(db_path)
    normalized_source_id = _as_text(source_id, label="待办来源", required=True, limit=160)
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT id, source_id, project_id, version_id, task_type, role_key, user_id,
                   dingtalk_unionid, task_id, subject, detail_url, status, last_error,
                   last_response_json, created_at, updated_at, completed_at
            FROM packaging_dingtalk_todos
            WHERE source_id = ?
            """,
            (normalized_source_id,),
        ).fetchone()
    return _dingtalk_todo_to_dict(row)


def upsert_dingtalk_todo_task(
    db_path: Path,
    *,
    source_id: str,
    project_id: int,
    version_id: int | None = None,
    task_type: str = "",
    role_key: str = "",
    user_id: int | None = None,
    dingtalk_unionid: str = "",
    task_id: str = "",
    subject: str = "",
    detail_url: str = "",
    status: str = "pending",
    last_error: str = "",
    last_response: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    normalized_source_id = _as_text(source_id, label="待办来源", required=True, limit=160)
    response_json = json_dumps(last_response or {})
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO packaging_dingtalk_todos (
                source_id, project_id, version_id, task_type, role_key, user_id,
                dingtalk_unionid, task_id, subject, detail_url, status, last_error,
                last_response_json, created_at, updated_at, completed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                project_id = excluded.project_id,
                version_id = excluded.version_id,
                task_type = excluded.task_type,
                role_key = excluded.role_key,
                user_id = excluded.user_id,
                dingtalk_unionid = excluded.dingtalk_unionid,
                task_id = CASE
                    WHEN excluded.task_id != '' THEN excluded.task_id
                    ELSE packaging_dingtalk_todos.task_id
                END,
                subject = excluded.subject,
                detail_url = excluded.detail_url,
                status = excluded.status,
                last_error = excluded.last_error,
                last_response_json = excluded.last_response_json,
                updated_at = excluded.updated_at,
                completed_at = excluded.completed_at
            """,
            (
                normalized_source_id,
                int(project_id),
                int(version_id) if version_id is not None else None,
                _as_text(task_type, label="待办类型", limit=60),
                _as_text(role_key, label="审核角色", limit=60),
                int(user_id) if user_id is not None else None,
                _as_text(dingtalk_unionid, label="钉钉unionId", limit=160),
                _as_text(task_id, label="钉钉待办ID", limit=160),
                _as_text(subject, label="待办标题", limit=240),
                _as_text(detail_url, label="待办链接", limit=1000),
                _as_text(status, label="待办状态", limit=40) or "pending",
                _as_text(last_error, label="待办错误", limit=1000),
                response_json,
                now,
                now,
                now if status in {"done", "completed", "deleted", "closed"} else None,
            ),
        )
    task = get_dingtalk_todo_task(db_path, source_id=normalized_source_id)
    if task is None:
        raise RuntimeError("钉钉待办记录保存后读取失败。")
    return task


def update_dingtalk_todo_task_result(
    db_path: Path,
    *,
    source_id: str,
    status: str,
    task_id: str = "",
    last_error: str = "",
    last_response: dict[str, Any] | None = None,
    completed: bool = False,
) -> dict[str, Any] | None:
    ensure_store(db_path)
    normalized_source_id = _as_text(source_id, label="待办来源", required=True, limit=160)
    normalized_status = _as_text(status, label="待办状态", required=True, limit=40)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE packaging_dingtalk_todos
            SET status = ?,
                task_id = CASE WHEN ? != '' THEN ? ELSE task_id END,
                last_error = ?,
                last_response_json = ?,
                updated_at = ?,
                completed_at = CASE WHEN ? THEN COALESCE(completed_at, ?) ELSE completed_at END
            WHERE source_id = ?
            """,
            (
                normalized_status,
                _as_text(task_id, label="钉钉待办ID", limit=160),
                _as_text(task_id, label="钉钉待办ID", limit=160),
                _as_text(last_error, label="待办错误", limit=1000),
                json_dumps(last_response or {}),
                now,
                1 if completed else 0,
                now,
                normalized_source_id,
            ),
        )
    return get_dingtalk_todo_task(db_path, source_id=normalized_source_id)


def set_project_participants(
    db_path: Path,
    *,
    project_id: int,
    participants: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    if get_project(db_path, int(project_id)) is None:
        raise ValueError("包装设计稿项目不存在。")
    normalized_participants: list[dict[str, Any]] = []
    seen: set[tuple[object, ...]] = set()
    for participant in participants:
        role_key = _as_text(participant.get("role_key"), label="接收角色", required=True, limit=40)
        raw_user_id = participant.get("user_id")
        user_id: int | None = None
        if raw_user_id not in {None, ""}:
            user_id = int(raw_user_id)
        username = _as_text(participant.get("username"), label="用户名", limit=120)
        display_name = _as_text(participant.get("display_name"), label="显示名称", limit=120)
        marker = (role_key, user_id) if user_id is not None else (role_key, None, username.lower(), display_name.lower())
        if marker in seen:
            continue
        seen.add(marker)
        normalized_participants.append(
            {
                "role_key": role_key,
                "user_id": user_id,
                "username": username,
                "display_name": display_name,
            }
        )
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute("DELETE FROM packaging_participants WHERE project_id = ?", (int(project_id),))
        for participant in normalized_participants:
            connection.execute(
                """
                INSERT OR IGNORE INTO packaging_participants (
                    project_id, role_key, user_id, username, display_name, assigned_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    int(project_id),
                    participant["role_key"],
                    participant["user_id"],
                    participant["username"],
                    participant["display_name"],
                    now,
                ),
            )
        connection.execute(
            "UPDATE packaging_projects SET updated_at = ? WHERE id = ?",
            (now, int(project_id)),
        )
    return list_project_participants(db_path, project_id=project_id)


def list_project_participants(db_path: Path, *, project_id: int) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, project_id, role_key, user_id, username, display_name, assigned_at
            FROM packaging_participants
            WHERE project_id = ?
            ORDER BY role_key ASC, display_name COLLATE NOCASE ASC, username COLLATE NOCASE ASC
            """,
            (int(project_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def list_page_bookmarks(
    db_path: Path,
    *,
    project_id: int,
    version_id: int,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, project_id, version_id, page_number, user_id, created_at
            FROM packaging_page_bookmarks
            WHERE project_id = ? AND version_id = ? AND user_id = ?
            ORDER BY page_number ASC
            """,
            (int(project_id), int(version_id), int(user_id or 0)),
        ).fetchall()
    return [dict(row) for row in rows]


def set_page_bookmark(
    db_path: Path,
    *,
    project_id: int,
    version_id: int,
    page_number: int,
    bookmarked: bool,
    user_id: int | None = None,
) -> bool:
    ensure_store(db_path)
    project = get_project(db_path, int(project_id))
    if project is None:
        raise ValueError("包装设计稿项目不存在。")
    version = get_version(db_path, int(version_id))
    if version is None or int(version["project_id"]) != int(project_id):
        raise ValueError("版本不存在或不属于当前项目。")
    normalized_page = max(int(page_number or 1), 1)
    normalized_user_id = int(user_id or 0)
    now = time.time()
    with _connect(db_path) as connection:
        if bookmarked:
            connection.execute(
                """
                INSERT OR IGNORE INTO packaging_page_bookmarks (
                    project_id, version_id, page_number, user_id, created_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (int(project_id), int(version_id), normalized_page, normalized_user_id, now),
            )
        else:
            connection.execute(
                """
                DELETE FROM packaging_page_bookmarks
                WHERE project_id = ? AND version_id = ? AND page_number = ? AND user_id = ?
                """,
                (int(project_id), int(version_id), normalized_page, normalized_user_id),
            )
    return bool(bookmarked)


def get_comment(db_path: Path, comment_id: int, *, include_deleted: bool = False) -> dict[str, Any] | None:
    ensure_store(db_path)
    deleted_filter = "" if include_deleted else " AND deleted_at IS NULL"
    with _connect(db_path) as connection:
        row = connection.execute(
            f"""
            SELECT id, project_id, version_id, parent_comment_id, role_key, comment_text, marker_x, marker_y, marker_x2, marker_y2, marker_page, marker_tool,
                   created_by_user_id, created_by_name, resolved_at, resolved_by_user_id,
                   starred_at, starred_by_user_id, deleted_at, deleted_by_user_id, created_at
            FROM packaging_comments
            WHERE id = ?{deleted_filter}
            """,
            (int(comment_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_comments(db_path: Path, *, project_id: int, limit: int = 200) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, project_id, version_id, parent_comment_id, role_key, comment_text, marker_x, marker_y, marker_x2, marker_y2, marker_page, marker_tool,
                   created_by_user_id, created_by_name, resolved_at, resolved_by_user_id,
                   starred_at, starred_by_user_id, deleted_at, deleted_by_user_id, created_at
            FROM packaging_comments
            WHERE project_id = ? AND deleted_at IS NULL
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (int(project_id), int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def get_product_association(db_path: Path, project_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute("SELECT * FROM packaging_product_associations WHERE project_id = ?", (int(project_id),)).fetchone()
    association = _row_to_dict(row)
    if association:
        try:
            association['product'] = json.loads(association['snapshot_json'])
        except (ValueError, TypeError):
            association['product'] = {}
    return association


def set_product_association(db_path: Path, *, project_id: int, product: dict | None,
                            user_id: int, expected_linked_at: object = 0) -> None:
    ensure_store(db_path)
    try:
        expected = float(expected_linked_at)
    except (TypeError, ValueError):
        raise ValueError("产品关联版本无效，请刷新页面。") from None
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        project = connection.execute("SELECT archived_at, deleted_at FROM packaging_projects WHERE id = ?", (int(project_id),)).fetchone()
        if project is None or project['archived_at'] or project['deleted_at']:
            raise ValueError("项目不可修改。")
        old = connection.execute("SELECT * FROM packaging_product_associations WHERE project_id = ?", (int(project_id),)).fetchone()
        if float(old['linked_at'] if old else 0) != expected:
            raise ValueError("产品关联已被其他同事修改，请刷新后重新确认。")
        if product is None:
            connection.execute("DELETE FROM packaging_product_associations WHERE project_id = ?", (int(project_id),))
        else:
            connection.execute("""INSERT INTO packaging_product_associations
                (project_id, module, rid, linked_at, linked_by_user_id, snapshot_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET module=excluded.module, rid=excluded.rid,
                linked_at=excluded.linked_at, linked_by_user_id=excluded.linked_by_user_id, snapshot_json=excluded.snapshot_json""",
                (int(project_id), _as_text(product.get('module'), label='产品模块', required=True, limit=120),
                 _as_text(product.get('rid'), label='产品记录', required=True, limit=160), time.time(), int(user_id),
                 json.dumps(product, ensure_ascii=False)))
        connection.execute("UPDATE packaging_projects SET updated_at = ? WHERE id = ?", (time.time(), int(project_id)))
