from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from portal_tools.packaging_approval.email_recipients import (
    PackagingEmailRecipientDirectory,
    PackagingEmailRecipientDirectoryConfig,
    PackagingEmailRecipientDirectoryError,
    PackagingEmailRecipientDirectoryNotReady,
)


class PackagingEmailRecipientDirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(
            prefix="packaging-email-recipients-"
        )
        self.addCleanup(self._temporary_directory.cleanup)
        self.root = Path(self._temporary_directory.name)
        self.directory_path = self.root / "packaging_approval" / "email_recipients.db"
        self.auth_db_path = self.root / "auth" / "users.db"
        self.config = PackagingEmailRecipientDirectoryConfig(
            directory_path=self.directory_path,
            auth_db_path=self.auth_db_path,
        )

    def _seed_auth(self, *, active: int = 1, account_type: str = "internal") -> None:
        self.auth_db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.auth_db_path) as connection:
            connection.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    is_active INTEGER NOT NULL,
                    account_type TEXT NOT NULL
                );
                """
            )
            connection.execute(
                "INSERT INTO users (id, is_active, account_type) VALUES (13, ?, ?)",
                (active, account_type),
            )

    def _seed_directory(
        self,
        *,
        directory_state: str = "enabled",
        directory_delivery_enabled: int = 1,
        row_delivery_enabled: int = 1,
        resolution_status: str = "matched",
        email_address: str = "reviewer13@orientgrow.com",
    ) -> None:
        self.directory_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.directory_path) as connection:
            connection.executescript(
                """
                CREATE TABLE packaging_email_recipient_directory_meta (
                    singleton INTEGER PRIMARY KEY,
                    schema_version INTEGER NOT NULL,
                    directory_state TEXT NOT NULL,
                    delivery_enabled INTEGER NOT NULL,
                    source_batch TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE packaging_email_recipients (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_name TEXT NOT NULL,
                    email_address TEXT NOT NULL,
                    portal_user_id INTEGER,
                    resolution_status TEXT NOT NULL,
                    resolution_note TEXT NOT NULL,
                    delivery_enabled INTEGER NOT NULL,
                    source_batch TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            connection.execute(
                """
                INSERT INTO packaging_email_recipient_directory_meta (
                    singleton, schema_version, directory_state, delivery_enabled,
                    source_batch, source_sha256, created_at, updated_at
                ) VALUES (1, 1, ?, ?, 'test', 'test-sha', 1, 1)
                """,
                (directory_state, directory_delivery_enabled),
            )
            portal_user_id = 13 if resolution_status == "matched" else None
            connection.execute(
                """
                INSERT INTO packaging_email_recipients (
                    source_name, email_address, portal_user_id, resolution_status,
                    resolution_note, delivery_enabled, source_batch, created_at, updated_at
                ) VALUES ('测试审核人', ?, ?, ?, '', ?, 'test', 1, 1)
                """,
                (
                    email_address,
                    portal_user_id,
                    resolution_status,
                    row_delivery_enabled,
                ),
            )

    @staticmethod
    def _make_clean_wal_database(path: Path) -> None:
        """Persist WAL mode but remove clean, empty sidecars for this probe."""

        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

    def test_enabled_entry_resolves_for_active_internal_user(self) -> None:
        self._seed_auth()
        self._seed_directory()
        directory = PackagingEmailRecipientDirectory(self.config)

        directory.ensure_ready()

        self.assertEqual(
            directory.recipient_address(13),
            "reviewer13@orientgrow.com",
        )
        self.assertIsNone(directory.recipient_address(999))

    def test_draft_or_globally_disabled_directory_is_not_ready(self) -> None:
        for name, state, delivery_enabled in (
            ("draft", "draft", 0),
            ("enabled-state-with-delivery-off", "enabled", 0),
        ):
            with self.subTest(name=name):
                root = self.root / name
                self.directory_path = root / "email_recipients.db"
                self.auth_db_path = root / "users.db"
                self.config = PackagingEmailRecipientDirectoryConfig(
                    directory_path=self.directory_path,
                    auth_db_path=self.auth_db_path,
                )
                self._seed_auth()
                self._seed_directory(
                    directory_state=state,
                    directory_delivery_enabled=delivery_enabled,
                )
                directory = PackagingEmailRecipientDirectory(self.config)

                with self.assertRaises(PackagingEmailRecipientDirectoryNotReady):
                    directory.ensure_ready()
                self.assertIsNone(directory.recipient_address(13))

    def test_entry_must_be_matched_and_individually_enabled(self) -> None:
        for name, resolution_status, delivery_enabled in (
            ("unmatched", "unmatched", 1),
            ("row-disabled", "matched", 0),
        ):
            with self.subTest(name=name):
                root = self.root / name
                self.directory_path = root / "email_recipients.db"
                self.auth_db_path = root / "users.db"
                self.config = PackagingEmailRecipientDirectoryConfig(
                    directory_path=self.directory_path,
                    auth_db_path=self.auth_db_path,
                )
                self._seed_auth()
                self._seed_directory(
                    resolution_status=resolution_status,
                    row_delivery_enabled=delivery_enabled,
                )

                directory = PackagingEmailRecipientDirectory(self.config)
                directory.ensure_ready()
                self.assertIsNone(directory.recipient_address(13))

    def test_recipient_must_be_active_internal_portal_user(self) -> None:
        for name, active, account_type in (
            ("inactive", 0, "internal"),
            ("guest", 1, "guest"),
        ):
            with self.subTest(name=name):
                root = self.root / name
                self.directory_path = root / "email_recipients.db"
                self.auth_db_path = root / "users.db"
                self.config = PackagingEmailRecipientDirectoryConfig(
                    directory_path=self.directory_path,
                    auth_db_path=self.auth_db_path,
                )
                self._seed_auth(active=active, account_type=account_type)
                self._seed_directory()

                directory = PackagingEmailRecipientDirectory(self.config)
                directory.ensure_ready()
                self.assertIsNone(directory.recipient_address(13))

    def test_non_company_email_is_rejected(self) -> None:
        self._seed_auth()
        self._seed_directory(email_address="reviewer13@example.test")
        directory = PackagingEmailRecipientDirectory(self.config)

        directory.ensure_ready()

        self.assertIsNone(directory.recipient_address(13))

    def test_missing_directory_fails_without_creating_a_database(self) -> None:
        directory = PackagingEmailRecipientDirectory(self.config)

        with self.assertRaises(PackagingEmailRecipientDirectoryError):
            directory.ensure_ready()

        self.assertFalse(self.directory_path.exists())
        self.assertFalse(self.auth_db_path.exists())

    def test_strict_ready_check_does_not_create_wal_sidecars(self) -> None:
        self._seed_directory()
        self._make_clean_wal_database(self.directory_path)
        before = sorted(path.name for path in self.directory_path.parent.iterdir())
        directory = PackagingEmailRecipientDirectory(self.config)

        directory.ensure_ready(strict_read_only=True)

        after = sorted(path.name for path in self.directory_path.parent.iterdir())
        self.assertEqual(before, [self.directory_path.name])
        self.assertEqual(after, before)

    def test_strict_ready_check_refuses_existing_journal_sidecar(self) -> None:
        self._seed_directory()
        sidecar = Path(f"{self.directory_path}-wal")
        sidecar.touch()
        directory = PackagingEmailRecipientDirectory(self.config)

        with self.assertRaises(PackagingEmailRecipientDirectoryError):
            directory.ensure_ready(strict_read_only=True)

        self.assertTrue(sidecar.exists())


if __name__ == "__main__":
    unittest.main()
