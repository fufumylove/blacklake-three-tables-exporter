from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet

from portal_tools.mailbox.crypto import CredentialCipher
from portal_tools.mailbox.models import MailboxCredentials
from portal_tools.mailbox.outbound import (
    BackgroundMailboxSender,
    OutboundMailboxConfig,
    OutboundMailboxConfigurationError,
    check_background_mailbox_sender_readiness,
)
from portal_tools.mailbox.provider_263 import SendReplyResult
from portal_tools.mailbox.store import MailboxStore


SENDER_USER_ID = 41
RECIPIENT_USER_ID = 73
SENDER_EMAIL = "packaging-reminders@orientgrow.com"
RECIPIENT_EMAIL = "packaging-owner@orientgrow.com"
AUTHORIZATION_CODE = "OUTBOUND_TEST_AUTHORIZATION_CODE"


class RecordingStore:
    def __init__(
        self,
        *,
        connections: dict[int, object | None],
        credentials: dict[int, MailboxCredentials | None],
    ) -> None:
        self.connections = connections
        self.credentials = credentials
        self.connection_calls: list[int] = []
        self.credential_calls: list[int] = []

    def get_connection(self, owner_user_id: int):
        owner = int(owner_user_id)
        self.connection_calls.append(owner)
        return self.connections.get(owner)

    def load_credentials(self, owner_user_id: int):
        owner = int(owner_user_id)
        self.credential_calls.append(owner)
        return self.credentials.get(owner)


class RecordingGateway:
    def __init__(self, config: object) -> None:
        self.config = config
        self.message_id_calls: list[tuple[str, str]] = []
        self.send_calls: list[tuple[str, str, dict[str, object]]] = []

    def generate_message_id(self, email_address: str, *, idempotency_key: str) -> str:
        self.message_id_calls.append((email_address, idempotency_key))
        digest = hashlib.sha256(
            f"{email_address.casefold()}\0{idempotency_key}".encode("utf-8")
        ).hexdigest()
        return f"<outbound-test-{digest[:24]}@orientgrow.com>"

    def send_reply(
        self,
        email_address: str,
        authorization_code: str,
        **kwargs: object,
    ) -> SendReplyResult:
        self.send_calls.append((email_address, authorization_code, dict(kwargs)))
        bcc = tuple(str(value) for value in kwargs.get("bcc", ()))
        return SendReplyResult(
            message_id=str(kwargs["message_id"]),
            accepted_recipients=(str(kwargs["to"]), *bcc),
            sent_at=datetime.now(timezone.utc),
        )


class PackagingMailboxOutboundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.config = OutboundMailboxConfig(
            db_path=Path(self.temp_dir.name) / "mailbox.sqlite3",
            mailbox_enabled=True,
            credential_key=Fernet.generate_key().decode("ascii"),
            allowed_domains=("orientgrow.com",),
            imap_host="imap.263.net",
            imap_port=993,
            smtp_host="smtp.263.net",
            smtp_port=465,
            timeout_seconds=12,
            max_message_bytes=10 * 1024 * 1024,
            sender_user_id=SENDER_USER_ID,
        )

    @staticmethod
    def _connection(email_address: str) -> object:
        return SimpleNamespace(account_email=email_address)

    def _build_sender(
        self,
        store: RecordingStore,
        *,
        config: OutboundMailboxConfig | None = None,
    ) -> tuple[BackgroundMailboxSender, RecordingGateway]:
        gateways: list[RecordingGateway] = []

        def gateway_factory(gateway_config: object) -> RecordingGateway:
            gateway = RecordingGateway(gateway_config)
            gateways.append(gateway)
            return gateway

        sender = BackgroundMailboxSender(
            config or self.config,
            store_factory=lambda _path, _cipher: store,
            gateway_factory=gateway_factory,
        )
        self.assertEqual(len(gateways), 1)
        return sender, gateways[0]

    def _configured_store(self) -> RecordingStore:
        return RecordingStore(
            connections={
                SENDER_USER_ID: self._connection(SENDER_EMAIL),
                RECIPIENT_USER_ID: self._connection(RECIPIENT_EMAIL),
            },
            credentials={
                SENDER_USER_ID: MailboxCredentials(
                    account_email=SENDER_EMAIL,
                    authorization_code=AUTHORIZATION_CODE,
                ),
                RECIPIENT_USER_ID: MailboxCredentials(
                    account_email=RECIPIENT_EMAIL,
                    authorization_code="RECIPIENT_SECRET_MUST_NOT_BE_LOADED",
                ),
            },
        )

    def test_explicit_sender_is_used_and_recipient_credentials_are_never_loaded(self) -> None:
        store = self._configured_store()

        sender, gateway = self._build_sender(store)

        self.assertEqual(sender.sender_user_id, SENDER_USER_ID)
        self.assertEqual(sender.sender_email, SENDER_EMAIL)
        self.assertEqual(store.connection_calls, [SENDER_USER_ID])
        self.assertEqual(store.credential_calls, [SENDER_USER_ID])
        self.assertEqual(sender.recipient_address(RECIPIENT_USER_ID), RECIPIENT_EMAIL)
        self.assertEqual(
            store.connection_calls,
            [SENDER_USER_ID, RECIPIENT_USER_ID],
        )
        self.assertEqual(store.credential_calls, [SENDER_USER_ID])
        self.assertEqual(gateway.config.allowed_domain, "orientgrow.com")

    def test_missing_sender_configuration_fails_closed(self) -> None:
        configured_store = self._configured_store()
        cases = (
            (
                "mailbox disabled",
                replace(self.config, mailbox_enabled=False),
                configured_store,
            ),
            (
                "sender id missing",
                replace(self.config, sender_user_id=0),
                configured_store,
            ),
            (
                "sender connection missing",
                self.config,
                RecordingStore(
                    connections={},
                    credentials={
                        SENDER_USER_ID: MailboxCredentials(
                            account_email=SENDER_EMAIL,
                            authorization_code=AUTHORIZATION_CODE,
                        )
                    },
                ),
            ),
            (
                "sender credentials missing",
                self.config,
                RecordingStore(
                    connections={SENDER_USER_ID: self._connection(SENDER_EMAIL)},
                    credentials={},
                ),
            ),
        )

        for label, config, store in cases:
            with self.subTest(label=label):
                with self.assertRaises(OutboundMailboxConfigurationError):
                    BackgroundMailboxSender(
                        config,
                        store_factory=lambda _path, _cipher, store=store: store,
                        gateway_factory=lambda _config: self.fail(
                            "gateway must not be created for missing sender configuration"
                        ),
                    )

    def test_recipient_without_connection_returns_none_without_loading_credentials(self) -> None:
        store = self._configured_store()
        sender, _gateway = self._build_sender(store)
        store.connection_calls.clear()
        store.credential_calls.clear()

        self.assertIsNone(sender.recipient_address(9999))
        self.assertIsNone(sender.recipient_address(0))
        self.assertIsNone(sender.recipient_address("not-an-owner"))  # type: ignore[arg-type]
        self.assertEqual(store.connection_calls, [9999])
        self.assertEqual(store.credential_calls, [])

    def test_stable_message_id_and_exact_send_arguments(self) -> None:
        store = self._configured_store()
        sender, gateway = self._build_sender(store)
        idempotency_key = "packaging-approval:project-18:due-reminder"

        first_message_id = sender.message_id_for(idempotency_key)
        second_message_id = sender.message_id_for(idempotency_key)
        self.assertEqual(first_message_id, second_message_id)

        receipt = sender.send_plaintext(
            recipient=RECIPIENT_EMAIL,
            subject="Packaging approval reminder",
            body="Please review project 18.",
            idempotency_key=idempotency_key,
            message_id=first_message_id,
            bcc=("it@orientgrow.com",),
        )

        self.assertEqual(
            gateway.message_id_calls,
            [
                (SENDER_EMAIL, idempotency_key),
                (SENDER_EMAIL, idempotency_key),
            ],
        )
        self.assertEqual(
            gateway.send_calls,
            [
                (
                    SENDER_EMAIL,
                    AUTHORIZATION_CODE,
                    {
                        "to": RECIPIENT_EMAIL,
                        "subject": "Packaging approval reminder",
                        "body_text": "Please review project 18.",
                        "message_id": first_message_id,
                        "bcc": ("it@orientgrow.com",),
                    },
                )
            ],
        )
        self.assertEqual(receipt.message_id, first_message_id)
        self.assertEqual(
            receipt.accepted_recipients,
            (RECIPIENT_EMAIL, "it@orientgrow.com"),
        )

    def test_readiness_check_is_read_only_and_never_constructs_gateway(self) -> None:
        cipher = CredentialCipher.from_key(self.config.credential_key)
        store = MailboxStore(self.config.db_path, cipher)
        store.configure_connection(
            owner_user_id=SENDER_USER_ID,
            account_email=SENDER_EMAIL,
            display_name="包装提醒",
        )
        store.store_credentials(
            SENDER_USER_ID,
            MailboxCredentials(
                account_email=SENDER_EMAIL,
                authorization_code=AUTHORIZATION_CODE,
            ),
        )
        before_files = sorted(path.name for path in self.config.db_path.parent.iterdir())
        before_stat = self.config.db_path.stat()

        with patch(
            "portal_tools.mailbox.outbound.Mailbox263Gateway",
            side_effect=AssertionError("readiness must not construct an SMTP gateway"),
        ) as gateway:
            sender_email = check_background_mailbox_sender_readiness(self.config)

        after_files = sorted(path.name for path in self.config.db_path.parent.iterdir())
        after_stat = self.config.db_path.stat()
        self.assertEqual(sender_email, SENDER_EMAIL)
        self.assertEqual(before_files, after_files)
        self.assertEqual(before_stat.st_size, after_stat.st_size)
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)
        gateway.assert_not_called()

    def test_strict_readiness_check_does_not_create_wal_sidecars(self) -> None:
        cipher = CredentialCipher.from_key(self.config.credential_key)
        store = MailboxStore(self.config.db_path, cipher)
        store.configure_connection(
            owner_user_id=SENDER_USER_ID,
            account_email=SENDER_EMAIL,
            display_name="包装提醒",
        )
        store.store_credentials(
            SENDER_USER_ID,
            MailboxCredentials(
                account_email=SENDER_EMAIL,
                authorization_code=AUTHORIZATION_CODE,
            ),
        )
        with sqlite3.connect(self.config.db_path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.config.db_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        before = sorted(path.name for path in self.config.db_path.parent.iterdir())

        sender_email = check_background_mailbox_sender_readiness(
            self.config,
            strict_read_only=True,
        )

        after = sorted(path.name for path in self.config.db_path.parent.iterdir())
        self.assertEqual(sender_email, SENDER_EMAIL)
        self.assertEqual(before, [self.config.db_path.name])
        self.assertEqual(after, before)

    def test_readiness_check_does_not_create_missing_mailbox_database(self) -> None:
        self.assertFalse(self.config.db_path.exists())

        with self.assertRaises(OutboundMailboxConfigurationError):
            check_background_mailbox_sender_readiness(self.config)

        self.assertFalse(self.config.db_path.exists())


if __name__ == "__main__":
    unittest.main()
