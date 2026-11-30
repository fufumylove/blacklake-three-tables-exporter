from __future__ import annotations

import imaplib
import math
import socket
import unittest
from contextlib import contextmanager
from email.message import EmailMessage

from portal_tools.mailbox.provider_263 import (
    MailboxNotFoundError,
    MailboxStaleUidError,
    Mailbox263Config,
    Mailbox263Gateway,
    MailboxConnectionError,
    MailboxMessageTooLargeError,
    MailboxPartialSendError,
    MailboxProtocolError,
    MailboxTimeoutError,
    MailboxValidationError,
)


ACCOUNT_EMAIL = "jack@orientgrow.com"
AUTHORIZATION_CODE = "test-only-263-authorization-code"
UID_VALIDITY = 9001


class FakeImapClient:
    def __init__(
        self,
        uids: list[int],
        *,
        unread_count: int = 0,
        body_text: str = "Provider body kept only in memory.",
    ) -> None:
        self.uids = list(uids)
        self.unread_count = unread_count
        self.body_text = body_text
        self.status_calls: list[tuple[str, str]] = []
        self.select_calls: list[tuple[str, bool]] = []
        self.fetch_calls: list[tuple[str, str]] = []
        self.uid_calls: list[tuple[str, str, str]] = []
        self.noop_calls = 0
        self.search_calls = 0
        self.store_calls = 0
        self.status_result: tuple[object, object] | None = None
        self.select_result: tuple[object, object] | None = None
        self.status_exception: BaseException | None = None
        self.fetch_exception: BaseException | None = None
        self.size_override: int | None = None
        self.seen_uids: set[int] = set()
        self.uid_validity_value = str(UID_VALIDITY).encode("ascii")
        self.crafted_bodystructure_first = False
        self.include_unsolicited_fetch = False
        self.header_override: bytes | None = None

    def status(self, mailbox: str, items: str) -> tuple[object, object]:
        self.status_calls.append((mailbox, items))
        if self.status_exception is not None:
            raise self.status_exception
        if self.status_result is not None:
            return self.status_result
        return "OK", [f"{mailbox} (UNSEEN {self.unread_count})".encode("ascii")]

    def select(self, mailbox: str, readonly: bool = False) -> tuple[object, object]:
        self.select_calls.append((mailbox, readonly))
        if self.select_result is not None:
            return self.select_result
        return "OK", [str(len(self.uids)).encode("ascii")]

    def response(self, name: str) -> tuple[str, list[bytes]]:
        if name != "UIDVALIDITY":
            raise AssertionError(f"unexpected IMAP response request: {name}")
        return "UIDVALIDITY", [self.uid_validity_value]

    def fetch(self, sequence: str, items: str) -> tuple[str, list[object]]:
        self.fetch_calls.append((sequence, items))
        if self.fetch_exception is not None:
            raise self.fetch_exception
        sequence_number = int(sequence)
        if not 1 <= sequence_number <= len(self.uids):
            return "OK", []
        uid = self.uids[sequence_number - 1]
        unsolicited = []
        if self.include_unsolicited_fetch:
            unsolicited = [
                b"999 (FLAGS (\\Seen))",
                f"{sequence_number} (UID {uid} FLAGS (\\Seen))".encode("ascii"),
            ]
        if items == "(UID)":
            return "OK", [*unsolicited, f"{sequence_number} (UID {uid})".encode("ascii")]
        if "BODY.PEEK[HEADER.FIELDS" not in items:
            raise AssertionError(f"unexpected sequence FETCH fields: {items}")
        flags = b"\\Seen" if uid in self.seen_uids else b""
        raw_header = (
            self.header_override
            if self.header_override is not None
            else self._raw_header(uid, include_body=False)
        )
        bodystructure = 'BODYSTRUCTURE ("TEXT" "PLAIN" ("NAME" "UID 999 RFC822.SIZE 999999 FLAGS (\\Seen)") NIL NIL "7BIT" 12 1) '
        ordinary = (
            f'UID {uid} FLAGS ({flags.decode("ascii")}) '
            f'RFC822.SIZE {len(raw_header)} INTERNALDATE "15-Jul-2026 09:00:00 +0800" '
        )
        attributes = bodystructure + ordinary if self.crafted_bodystructure_first else ordinary + bodystructure
        metadata = (
            f"{sequence_number} ({attributes}"
            "BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID CONTENT-TYPE CONTENT-DISPOSITION)] "
            f"{{{len(raw_header)}}}"
        ).encode("ascii")
        return "OK", [*unsolicited, (metadata, raw_header), b")"]

    def uid(self, command: str, uid: str, items: str) -> tuple[str, list[object]]:
        self.uid_calls.append((command, uid, items))
        if command.upper() != "FETCH":
            raise AssertionError(f"unexpected UID command: {command}")
        normalized_uid = int(uid)
        if normalized_uid not in self.uids:
            return "OK", []
        sequence_number = self.uids.index(normalized_uid) + 1
        raw_message = self._raw_header(normalized_uid, include_body=True)
        size_bytes = self.size_override if self.size_override is not None else len(raw_message)
        metadata = (
            f'{sequence_number} (UID {normalized_uid} RFC822.SIZE {size_bytes} '
            'INTERNALDATE "15-Jul-2026 09:00:00 +0800"'
        ).encode("ascii")
        if "BODY.PEEK[]" in items:
            literal_marker = f" BODY[] {{{len(raw_message)}}}".encode("ascii")
            return "OK", [(metadata + literal_marker, raw_message), b")"]
        return "OK", [metadata + b")"]

    def search(self, *args: object, **kwargs: object) -> tuple[str, list[bytes]]:
        self.search_calls += 1
        raise AssertionError("mailbox-wide SEARCH is forbidden")

    def store(self, *args: object, **kwargs: object) -> tuple[str, list[bytes]]:
        self.store_calls += 1
        raise AssertionError("STORE is forbidden for a read-only mailbox")

    def noop(self) -> tuple[str, list[bytes]]:
        self.noop_calls += 1
        return "OK", [b"NOOP completed"]

    def _raw_header(self, uid: int, *, include_body: bool) -> bytes:
        lines = [
            "From: Customer <customer@example.com>",
            f"To: {ACCOUNT_EMAIL}",
            f"Subject: Provider contract {uid}",
            f"Message-ID: <provider-{uid}@example.com>",
            "Date: Wed, 15 Jul 2026 01:00:00 +0000",
            "Content-Type: text/plain; charset=utf-8",
            "",
        ]
        if include_body:
            lines.append(self.body_text)
        return "\r\n".join(lines).encode("utf-8")


class FakeSmtpClient:
    def __init__(
        self,
        *,
        noop_code: object = 250,
        allow_send: bool = False,
        refused_addresses: tuple[str, ...] = (),
    ) -> None:
        self.noop_code = noop_code
        self.allow_send = allow_send
        self.refused_addresses = tuple(refused_addresses)
        self.noop_calls = 0
        self.send_calls = 0
        self.sent_messages: list[tuple[EmailMessage, str, tuple[str, ...]]] = []

    def noop(self) -> tuple[object, bytes]:
        self.noop_calls += 1
        return self.noop_code, b"OK"

    def send_message(self, *args: object, **kwargs: object) -> dict[str, object]:
        self.send_calls += 1
        if not self.allow_send:
            raise AssertionError("credential probe must never send a message")
        message = args[0] if args else kwargs["msg"]
        if not isinstance(message, EmailMessage):
            raise AssertionError("expected EmailMessage")
        self.sent_messages.append(
            (
                message,
                str(kwargs["from_addr"]),
                tuple(str(value) for value in kwargs["to_addrs"]),
            )
        )
        return {
            address: (550, b"test recipient rejected")
            for address in self.refused_addresses
        }


class GatewayHarness(Mailbox263Gateway):
    def __init__(
        self,
        imap_client: FakeImapClient,
        *,
        smtp_client: FakeSmtpClient | None = None,
        config: Mailbox263Config | None = None,
    ) -> None:
        super().__init__(config=config)
        self.imap_client = imap_client
        self.smtp_client = smtp_client or FakeSmtpClient()
        self.imap_sessions: list[tuple[str, str]] = []
        self.smtp_sessions: list[tuple[str, str]] = []

    @contextmanager
    def _imap(self, account_email: str, authorization_code: str):  # type: ignore[override]
        self.imap_sessions.append((account_email, authorization_code))
        yield self.imap_client

    @contextmanager
    def _smtp(self, account_email: str, authorization_code: str):  # type: ignore[override]
        self.smtp_sessions.append((account_email, authorization_code))
        yield self.smtp_client


class PersonalMailboxProviderTest(unittest.TestCase):
    def test_contract_attachment_send_preserves_bytes_and_rejects_unsafe_name(self):
        smtp = FakeSmtpClient(allow_send=True)
        gateway = GatewayHarness(FakeImapClient([]), smtp_client=smtp,
            config=Mailbox263Config(allowed_domain="orientgrow.com"))
        arguments = dict(to=["supplier@example.com"], cc=["buyer@example.com"],
            subject="采购合同", body_text="请查收。", message_id="<contract-test@orientgrow.com>")
        gateway.send_reply("it@orientgrow.com", "test-only-authorization", **arguments,
            attachments=[("合同.pdf", b"%PDF-1.4\nfixture", "application/pdf")])
        message = smtp.sent_messages[0][0]
        attachment = list(message.iter_attachments())[0]
        self.assertEqual(attachment.get_filename(), "合同.pdf")
        self.assertEqual(attachment.get_payload(decode=True), b"%PDF-1.4\nfixture")
        with self.assertRaises(MailboxValidationError):
            gateway.send_reply("it@orientgrow.com", "test-only-authorization", **arguments,
                attachments=[("../合同.pdf", b"x", "application/pdf")])
        self.assertEqual(smtp.send_calls, 1)

    def test_send_reply_keeps_bcc_out_of_headers_and_in_smtp_envelope(self) -> None:
        smtp_client = FakeSmtpClient(allow_send=True)
        gateway = GatewayHarness(FakeImapClient([]), smtp_client=smtp_client)

        result = gateway.send_reply(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            to="reviewer@orientgrow.com",
            bcc=("it@orientgrow.com",),
            subject="Packaging digest",
            body_text="Please review the current version.",
            message_id="<packaging-digest@orientgrow.com>",
        )

        self.assertEqual(smtp_client.send_calls, 1)
        message, from_addr, envelope = smtp_client.sent_messages[0]
        self.assertEqual(from_addr, ACCOUNT_EMAIL)
        self.assertEqual(envelope, ("reviewer@orientgrow.com", "it@orientgrow.com"))
        self.assertEqual(message["To"], "reviewer@orientgrow.com")
        self.assertIsNone(message["Cc"])
        self.assertIsNone(message["Bcc"])
        self.assertNotIn("it@orientgrow.com", message.as_string())
        self.assertEqual(result.accepted_recipients, envelope)

    def test_send_reply_casefold_deduplicates_same_address_across_to_and_bcc(self) -> None:
        smtp_client = FakeSmtpClient(allow_send=True)
        gateway = GatewayHarness(FakeImapClient([]), smtp_client=smtp_client)

        result = gateway.send_reply(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            to="it@orientgrow.com",
            bcc=("IT@orientgrow.com",),
            subject="Packaging digest",
            body_text="One delivery only.",
            message_id="<packaging-digest-dedup@orientgrow.com>",
        )

        message, _from_addr, envelope = smtp_client.sent_messages[0]
        self.assertEqual(envelope, ("it@orientgrow.com",))
        self.assertEqual(result.accepted_recipients, envelope)
        self.assertIsNone(message["Bcc"])

    def test_send_reply_reports_each_partial_delivery_direction(self) -> None:
        cases = (
            (
                "primary refused",
                ("reviewer@orientgrow.com",),
                ("it@orientgrow.com",),
            ),
            (
                "backup refused",
                ("it@orientgrow.com",),
                ("reviewer@orientgrow.com",),
            ),
        )
        for label, refused, accepted in cases:
            with self.subTest(label=label):
                smtp_client = FakeSmtpClient(
                    allow_send=True,
                    refused_addresses=refused,
                )
                gateway = GatewayHarness(FakeImapClient([]), smtp_client=smtp_client)

                with self.assertRaises(MailboxPartialSendError) as caught:
                    gateway.send_reply(
                        ACCOUNT_EMAIL,
                        AUTHORIZATION_CODE,
                        to="reviewer@orientgrow.com",
                        bcc=("it@orientgrow.com",),
                        subject="Packaging digest",
                        body_text="Partial delivery test.",
                        message_id="<packaging-digest-partial@orientgrow.com>",
                    )

                self.assertEqual(caught.exception.refused_recipients, refused)
                self.assertEqual(caught.exception.accepted_recipients, accepted)
                message, _from_addr, envelope = smtp_client.sent_messages[0]
                self.assertEqual(
                    envelope,
                    ("reviewer@orientgrow.com", "it@orientgrow.com"),
                )
                self.assertIsNone(message["Bcc"])

    def test_sync_recent_is_readonly_peek_bounded_and_has_no_search_or_store(self) -> None:
        uids = [10_000 + (index * 3) for index in range(250)]
        client = FakeImapClient(uids, unread_count=37)
        gateway = GatewayHarness(client)

        result = gateway.sync_recent(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            limit=5,
        )

        self.assertEqual(result.unread_count, 37)
        self.assertEqual(
            [message.uid for message in result.messages],
            list(reversed(uids[-5:])),
        )
        self.assertEqual(result.next_before_uid, uids[-5])
        self.assertEqual(client.status_calls, [("INBOX", "(UNSEEN)")])
        self.assertEqual(client.select_calls, [("INBOX", True)])
        self.assertEqual(len(client.fetch_calls), 5)
        self.assertEqual([int(call[0]) for call in client.fetch_calls], [250, 249, 248, 247, 246])
        self.assertTrue(
            all("BODY.PEEK[HEADER.FIELDS" in items for _, items in client.fetch_calls)
        )
        self.assertTrue(all("<0.65537>" in items for _, items in client.fetch_calls))
        self.assertEqual(client.uid_calls, [])
        self.assertEqual(client.search_calls, 0)
        self.assertEqual(client.store_calls, 0)

    def test_sync_recent_uses_partial_fetch_and_rejects_oversized_header_literal(self) -> None:
        client = FakeImapClient([42])
        client.header_override = b"X" * 1025
        gateway = GatewayHarness(
            client,
            config=Mailbox263Config(max_message_bytes=1024),
        )

        with self.assertRaises(MailboxMessageTooLargeError):
            gateway.sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=1,
            )

        self.assertEqual(len(client.fetch_calls), 1)
        self.assertIn("<0.1025>", client.fetch_calls[0][1])
        self.assertEqual(client.search_calls, 0)
        self.assertEqual(client.store_calls, 0)

    def test_before_uid_uses_bounded_binary_sequence_probes_and_keeps_pagination(self) -> None:
        uids = [20_000 + (index * 2) for index in range(1024)]
        cursor = uids[700]
        client = FakeImapClient(uids, unread_count=9)
        gateway = GatewayHarness(client)

        result = gateway.sync_recent(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            limit=4,
            before_uid=cursor,
        )

        self.assertEqual(
            [message.uid for message in result.messages],
            [uids[699], uids[698], uids[697], uids[696]],
        )
        self.assertEqual(result.next_before_uid, uids[696])
        uid_probe_calls = [call for call in client.fetch_calls if call[1] == "(UID)"]
        header_calls = [call for call in client.fetch_calls if call[1] != "(UID)"]
        self.assertLessEqual(len(uid_probe_calls), math.ceil(math.log2(len(uids))) + 1)
        self.assertEqual(len(header_calls), 4)
        self.assertLessEqual(len(client.fetch_calls), 15)
        self.assertTrue(all("BODY.PEEK[HEADER.FIELDS" in items for _, items in header_calls))
        self.assertEqual(client.uid_calls, [])
        self.assertEqual(client.search_calls, 0)
        self.assertEqual(client.store_calls, 0)

    def test_nested_metadata_and_unsolicited_fetch_cannot_spoof_message_identity(self) -> None:
        uids = [123, 456]
        client = FakeImapClient(uids, unread_count=2)
        client.crafted_bodystructure_first = True
        client.include_unsolicited_fetch = True
        gateway = GatewayHarness(client)

        result = gateway.sync_recent(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            limit=1,
            before_uid=999_999,
        )

        self.assertEqual([message.uid for message in result.messages], [456])
        self.assertEqual(result.messages[0].size_bytes, len(client._raw_header(456, include_body=False)))
        self.assertTrue(result.messages[0].is_unread)
        self.assertNotEqual(result.messages[0].uid, 999)
        self.assertNotEqual(result.messages[0].size_bytes, 999_999)

    def test_empty_mailbox_needs_no_fetch_and_has_no_next_page(self) -> None:
        client = FakeImapClient([], unread_count=0)
        result = GatewayHarness(client).sync_recent(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            limit=20,
        )

        self.assertEqual(result.messages, ())
        self.assertEqual(result.unread_count, 0)
        self.assertIsNone(result.next_before_uid)
        self.assertEqual(client.fetch_calls, [])
        self.assertEqual(client.select_calls, [("INBOX", True)])

    def test_uid_cursor_pages_through_gapped_uids_without_duplicates(self) -> None:
        uids = [1_000 + (index * index) + index for index in range(73)]
        client = FakeImapClient(uids, unread_count=11)
        gateway = GatewayHarness(client)
        received: list[int] = []
        before_uid: int | None = None

        while True:
            call_start = len(client.fetch_calls)
            result = gateway.sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=7,
                before_uid=before_uid,
            )
            received.extend(message.uid for message in result.messages)
            page_calls = client.fetch_calls[call_start:]
            self.assertLessEqual(len(page_calls), 7 + 7)
            if result.next_before_uid is None:
                break
            self.assertNotEqual(result.next_before_uid, before_uid)
            before_uid = result.next_before_uid

        self.assertEqual(received, list(reversed(uids)))
        self.assertEqual(len(received), len(set(received)))
        self.assertEqual(client.uid_calls, [])
        self.assertEqual(client.search_calls, 0)
        self.assertEqual(client.store_calls, 0)

    def test_attachment_bytes_names_and_nested_eml_are_downloadable(self) -> None:
        message = EmailMessage()
        message.set_content("Visible body")
        message.add_attachment(b"binary\x00\xff", maintype="application", subtype="octet-stream", filename="../../报价.xlsx")
        message.add_attachment(b"duplicate", maintype="application", subtype="pdf", filename="报价.xlsx")
        nested = EmailMessage()
        nested["Subject"] = "Forwarded mail"
        nested.set_content("Nested message")
        message.add_attachment(nested)
        raw = message.as_bytes()
        client = FakeImapClient([42])
        client._raw_header = lambda *args, **kwargs: raw
        gateway = GatewayHarness(client)
        detail = gateway.fetch_message(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=42, expected_uid_validity=UID_VALIDITY)
        self.assertEqual(len(detail.attachments), 3)
        self.assertEqual(detail.attachments[0].filename, "报价.xlsx")
        self.assertEqual(detail.attachments[0].size_bytes, 8)
        for index, expected in enumerate((b"binary\x00\xff", b"duplicate")):
            result = gateway.fetch_attachment(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=42, expected_uid_validity=UID_VALIDITY, attachment_index=index)
            self.assertEqual(result.data, expected)
            self.assertNotIn(repr(expected), repr(result))
        result = gateway.fetch_attachment(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=42, expected_uid_validity=UID_VALIDITY, attachment_index=2)
        self.assertTrue(result.filename.endswith(".eml"))
        self.assertIn(b"Nested message", result.data)
        self.assertTrue(all(readonly for _, readonly in client.select_calls))
        self.assertEqual(client.store_calls, 0)

    def test_attachment_rejects_missing_stale_and_oversized_messages(self) -> None:
        client = FakeImapClient([42])
        gateway = GatewayHarness(client)
        for index in (-1, 200, 0, "../x"):
            with self.assertRaises(MailboxNotFoundError):
                gateway.fetch_attachment(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=42, expected_uid_validity=UID_VALIDITY, attachment_index=index)
        client.uid_calls.clear()
        with self.assertRaises(MailboxStaleUidError):
            gateway.fetch_attachment(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=42, expected_uid_validity=UID_VALIDITY + 1, attachment_index=0)
        self.assertEqual(client.uid_calls, [])
        client.size_override = 30 * 1024 * 1024
        with self.assertRaises(MailboxMessageTooLargeError):
            gateway.fetch_attachment(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=42, expected_uid_validity=UID_VALIDITY, attachment_index=0)
        self.assertFalse(any("BODY.PEEK" in call[2] for call in client.uid_calls))

    def test_fetch_message_checks_size_before_body_and_never_marks_seen(self) -> None:
        client = FakeImapClient([42], body_text="BODY_SENTINEL_263_PROVIDER")
        client.size_override = 4096
        config = Mailbox263Config(max_message_bytes=128)
        gateway = GatewayHarness(client, config=config)

        with self.assertRaises(MailboxMessageTooLargeError):
            gateway.fetch_message(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                uid=42,
                expected_uid_validity=UID_VALIDITY,
            )

        self.assertEqual(client.select_calls, [("INBOX", True)])
        self.assertEqual(len(client.uid_calls), 1)
        self.assertEqual(client.uid_calls[0][0], "FETCH")
        self.assertNotIn("BODY", client.uid_calls[0][2])
        self.assertEqual(client.store_calls, 0)

    def test_fetch_message_uses_body_peek_and_redacts_text_from_repr(self) -> None:
        body_sentinel = "BODY_SENTINEL_263_PROVIDER"
        client = FakeImapClient([42], body_text=body_sentinel)
        gateway = GatewayHarness(client)

        detail = gateway.fetch_message(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            uid=42,
            expected_uid_validity=UID_VALIDITY,
        )

        self.assertEqual(detail.text, body_sentinel)
        self.assertNotIn(body_sentinel, repr(detail))
        self.assertEqual(len(client.uid_calls), 2)
        self.assertEqual(client.uid_calls[0][2], "(UID RFC822.SIZE INTERNALDATE)")
        self.assertEqual(client.uid_calls[1][2], "(UID RFC822.SIZE BODY.PEEK[])")
        self.assertEqual(client.store_calls, 0)

    def test_probe_uses_noop_only_and_never_sends(self) -> None:
        imap_client = FakeImapClient([42])
        smtp_client = FakeSmtpClient()
        gateway = GatewayHarness(imap_client, smtp_client=smtp_client)

        result = gateway.probe_credentials(ACCOUNT_EMAIL, AUTHORIZATION_CODE)

        self.assertEqual(result.account_email, ACCOUNT_EMAIL)
        self.assertEqual(imap_client.noop_calls, 1)
        self.assertEqual(smtp_client.noop_calls, 1)
        self.assertEqual(smtp_client.send_calls, 0)
        self.assertEqual(imap_client.status_calls, [])
        self.assertEqual(imap_client.select_calls, [])
        self.assertEqual(imap_client.fetch_calls, [])
        self.assertEqual(imap_client.uid_calls, [])

    def test_protocol_timeout_and_disconnect_errors_are_typed_and_do_not_echo_secret(self) -> None:
        bad_status = FakeImapClient([42])
        bad_status.status_result = ("NO", [b"server refused status"])
        with self.assertRaises(MailboxProtocolError) as protocol_error:
            GatewayHarness(bad_status).sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=1,
            )
        self.assertNotIn(AUTHORIZATION_CODE, str(protocol_error.exception))

        timed_out = FakeImapClient([42])
        timed_out.status_exception = socket.timeout(AUTHORIZATION_CODE)
        with self.assertRaises(MailboxTimeoutError) as timeout_error:
            GatewayHarness(timed_out).sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=1,
            )
        self.assertNotIn(AUTHORIZATION_CODE, str(timeout_error.exception))

        disconnected = FakeImapClient([42])
        disconnected.fetch_exception = imaplib.IMAP4.abort(AUTHORIZATION_CODE)
        with self.assertRaises(MailboxConnectionError) as connection_error:
            GatewayHarness(disconnected).sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=1,
            )
        self.assertNotIn(AUTHORIZATION_CODE, str(connection_error.exception))

    def test_malformed_status_and_select_counters_fail_closed_as_protocol_errors(self) -> None:
        malformed_status = FakeImapClient([42])
        malformed_status.status_result = ("OK", [b"INBOX (MESSAGES 1)"])
        with self.assertRaises(MailboxProtocolError):
            GatewayHarness(malformed_status).sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=1,
            )

        oversized_status = FakeImapClient([42])
        oversized_status.status_result = (
            "OK",
            [b"INBOX (UNSEEN " + (b"9" * 5_000) + b")"],
        )
        with self.assertRaises(MailboxProtocolError):
            GatewayHarness(oversized_status).sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=1,
            )

        malformed_select = FakeImapClient([42])
        malformed_select.select_result = ("OK", [b"not-a-count"])
        with self.assertRaises(MailboxProtocolError):
            GatewayHarness(malformed_select).sync_recent(
                ACCOUNT_EMAIL,
                AUTHORIZATION_CODE,
                limit=1,
            )

        for invalid_uid_validity in (b"0", b"4294967296", b"9" * 5_000):
            with self.subTest(uid_validity=invalid_uid_validity[:20]):
                malformed_uid_validity = FakeImapClient([42])
                malformed_uid_validity.uid_validity_value = invalid_uid_validity
                with self.assertRaises(MailboxProtocolError):
                    GatewayHarness(malformed_uid_validity).sync_recent(
                        ACCOUNT_EMAIL,
                        AUTHORIZATION_CODE,
                        limit=1,
                    )

    def test_probe_rejects_non_success_noop_without_echoing_secret(self) -> None:
        gateway = GatewayHarness(
            FakeImapClient([42]),
            smtp_client=FakeSmtpClient(noop_code=500),
        )

        with self.assertRaises(MailboxProtocolError) as error:
            gateway.probe_credentials(ACCOUNT_EMAIL, AUTHORIZATION_CODE)

        self.assertNotIn(AUTHORIZATION_CODE, str(error.exception))
        self.assertEqual(gateway.smtp_client.send_calls, 0)


if __name__ == "__main__":
    unittest.main()
