from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import packaging_approval_store as store
from portal_tools.packaging_approval.email_event_outbox import (
    PackagingEmailEventOutboxError,
    _check_schema,
)


class _FailOnRecipientsCreate:
    """Connection proxy that forces a mid-DDL failure for rollback coverage."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @property
    def in_transaction(self) -> bool:
        return bool(self._connection.in_transaction)

    def execute(self, sql: str, parameters: object = ()) -> sqlite3.Cursor:
        if "CREATE TABLE packaging_email_event_outbox_recipients" in sql:
            raise sqlite3.OperationalError("injected recipients DDL failure")
        return self._connection.execute(sql, parameters)

    def rollback(self) -> None:
        self._connection.rollback()

    def commit(self) -> None:
        self._connection.commit()


class PackagingEmailEventOutboxSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="packaging-email-event-outbox-schema-")
        self.addCleanup(self._temporary.cleanup)
        self.db_path = Path(self._temporary.name) / "packaging_approval.db"

    def _outbox_object_names(self) -> set[str]:
        with closing(sqlite3.connect(self.db_path)) as connection:
            rows = connection.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE (name LIKE 'packaging_email_event_outbox%'
                       OR name LIKE 'idx_packaging_email_event_outbox%')
                ORDER BY name ASC
                """
            ).fetchall()
        return {str(row[0]) for row in rows}

    def _all_schema_objects(self) -> list[tuple[str, str, str, str]]:
        with closing(sqlite3.connect(self.db_path)) as connection:
            rows = connection.execute(
                """
                SELECT type, name, tbl_name, COALESCE(sql, '')
                FROM sqlite_master
                WHERE name NOT LIKE 'sqlite_%'
                ORDER BY type ASC, name ASC
                """
            ).fetchall()
        return [tuple(str(value) for value in row) for row in rows]

    def test_fresh_database_creates_exact_disabled_v2_schema(self) -> None:
        store.ensure_store(self.db_path)

        with store._connect(self.db_path) as connection:
            state = store.validate_packaging_email_event_outbox_schema(
                connection,
                expected_enabled=False,
            )

        self.assertEqual(state["schema_version"], store.PACKAGING_EMAIL_EVENT_OUTBOX_SCHEMA_VERSION)
        self.assertFalse(state["delivery_enabled"])
        self.assertEqual(
            self._outbox_object_names(),
            {
                "idx_packaging_email_event_outbox_pending",
                "packaging_email_event_outbox",
                "packaging_email_event_outbox_comment_insert",
                "packaging_email_event_outbox_meta",
                "packaging_email_event_outbox_project_deleted",
                "packaging_email_event_outbox_recipients",
            },
        )

    def test_partial_outbox_namespace_fails_closed_without_creating_more_objects(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "CREATE TABLE packaging_email_event_outbox_meta (singleton INTEGER PRIMARY KEY)"
            )
        before = self._all_schema_objects()

        with self.assertRaisesRegex(
            store.PackagingEmailEventOutboxSchemaError,
            "event_outbox_schema_objects",
        ):
            store.ensure_store(self.db_path)

        self.assertEqual(self._outbox_object_names(), {"packaging_email_event_outbox_meta"})
        self.assertEqual(self._all_schema_objects(), before)

    def test_mid_creation_failure_rolls_back_every_outbox_object(self) -> None:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)

        with self.assertRaisesRegex(sqlite3.OperationalError, "injected recipients DDL failure"):
            store._ensure_packaging_email_event_outbox_schema(_FailOnRecipientsCreate(connection))  # type: ignore[arg-type]

        rows = connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE name LIKE 'packaging_email_event_outbox%'
               OR name LIKE 'idx_packaging_email_event_outbox%'
            """
        ).fetchall()
        self.assertEqual(rows, [])

    def test_stale_trigger_is_rejected_by_store_and_worker_validator(self) -> None:
        store.ensure_store(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("DROP TRIGGER packaging_email_event_outbox_comment_insert")
            connection.execute(
                """
                CREATE TRIGGER packaging_email_event_outbox_comment_insert
                AFTER INSERT ON packaging_comments
                BEGIN
                    SELECT 1;
                END
                """
            )

        with self.assertRaisesRegex(
            store.PackagingEmailEventOutboxSchemaError,
            "event_outbox_schema_definition",
        ):
            store._initialize_store_schema(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.row_factory = sqlite3.Row
            with self.assertRaisesRegex(PackagingEmailEventOutboxError, "event_outbox_schema_definition"):
                _check_schema(connection, expected_enabled=False)

    def test_old_meta_version_cannot_be_armed_or_rewritten(self) -> None:
        store.ensure_store(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE packaging_email_event_outbox_meta SET schema_version = 1 WHERE singleton = 1"
            )
            connection.commit()

        with self.assertRaisesRegex(
            store.PackagingEmailEventOutboxSchemaError,
            "event_outbox_schema_version",
        ):
            store.set_packaging_email_event_outbox_delivery_enabled(self.db_path, enabled=True)

        with closing(sqlite3.connect(self.db_path)) as connection:
            row = connection.execute(
                "SELECT schema_version, delivery_enabled FROM packaging_email_event_outbox_meta"
            ).fetchone()
        self.assertEqual(row, (1, 0))

    def test_delete_trigger_records_only_a_null_to_nonnull_transition(self) -> None:
        store.ensure_store(self.db_path)
        project = store.create_project(
            self.db_path,
            title="触发器幂等删除",
            keycode="DELETE-TRIGGER",
            customer="测试",
            created_by_user_id=91,
        )
        store.set_packaging_email_event_outbox_delivery_enabled(self.db_path, enabled=True)

        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE packaging_projects SET deleted_at = ? WHERE id = ?",
                (100.0, int(project["id"])),
            )
            connection.execute(
                "UPDATE packaging_projects SET deleted_at = ? WHERE id = ?",
                (101.0, int(project["id"])),
            )
            connection.commit()
            rows = connection.execute(
                """
                SELECT source_event_key
                FROM packaging_email_event_outbox
                WHERE event_key = 'deleted'
                ORDER BY id ASC
                """
            ).fetchall()

        self.assertEqual(
            rows,
            [(f"packaging-project:{int(project['id'])}:deleted:100.000000",)],
        )


if __name__ == "__main__":
    unittest.main()
