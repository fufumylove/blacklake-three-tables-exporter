from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from flask import Flask

from portal_tools.mailbox.crypto import CredentialCipher, CredentialIntegrityError
from portal_tools.mailbox.models import (
    ConnectionStatus,
    MailboxCredentials,
    MessageSummary,
    SendState,
)
from portal_tools.mailbox.provider_263 import (
    AttachmentDownload,
    AttachmentMetadata,
    MailboxNotFoundError,
    MailboxStaleUidError,
    CredentialProbeResult,
    MailAddress,
    MailboxSyncResult,
    MessageDetail,
    MessageHeader,
    SendReplyResult,
)
from portal_tools.mailbox.routes import (
    MAILBOX_CSRF_SESSION_KEY,
    GeneratedMailboxReply,
    MailboxRouteDeps,
    register_mailbox_routes,
)
from portal_tools.mailbox.store import DEFAULT_FOLDER, MailboxStore


ROOT = Path(__file__).resolve().parents[1]
ACCOUNT_EMAIL = "jack@orientgrow.com"
AUTHORIZATION_CODE = "mailbox-app-password-do-not-store-in-cleartext"
UID_VALIDITY = 9001
MESSAGE_UID = 42
INCOMING_BODY = "CUSTOMER_BODY_ONLY_ON_DEMAND_7f173d4d"


class FakeMailboxGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.fail_send = False
        self.send_exception: Exception | None = None
        self.after_fetch: Callable[[], None] | None = None
        self.sync_pages: dict[int | None, MailboxSyncResult] = {}

    def probe_credentials(
        self, account_email: str, authorization_code: str
    ) -> CredentialProbeResult:
        self.calls.append(("probe", account_email))
        if authorization_code != AUTHORIZATION_CODE:
            raise AssertionError("unexpected authorization code")
        return CredentialProbeResult(account_email=account_email)

    def sync_recent(
        self,
        account_email: str,
        authorization_code: str,
        *,
        limit: int,
        before_uid: int | None = None,
    ) -> MailboxSyncResult:
        self.calls.append(("sync", (account_email, limit, before_uid)))
        if authorization_code != AUTHORIZATION_CODE:
            raise AssertionError("unexpected authorization code")
        configured_page = self.sync_pages.get(before_uid)
        if configured_page is not None:
            return configured_page
        return MailboxSyncResult(
            account_email=account_email,
            uid_validity=UID_VALIDITY,
            unread_count=1,
            messages=(
                MessageHeader(
                    uid=MESSAGE_UID,
                    message_id="<incoming-42@example.com>",
                    subject="Shipment question",
                    sender=MailAddress("Customer", "customer@example.com"),
                    received_at=datetime(2026, 7, 15, 1, 2, tzinfo=timezone.utc),
                    is_unread=True,
                    has_attachments=False,
                    size_bytes=2048,
                ),
            ),
            next_before_uid=None,
        )

    def fetch_message(
        self,
        account_email: str,
        authorization_code: str,
        *,
        uid: int,
        expected_uid_validity: int,
    ) -> MessageDetail:
        self.calls.append(("fetch", (uid, expected_uid_validity)))
        if authorization_code != AUTHORIZATION_CODE:
            raise AssertionError("unexpected authorization code")
        if uid != MESSAGE_UID or expected_uid_validity != UID_VALIDITY:
            raise AssertionError("unexpected message identity")
        detail = MessageDetail(
            uid=uid,
            uid_validity=expected_uid_validity,
            message_id="<incoming-42@example.com>",
            subject="Shipment question",
            sender=MailAddress("Customer", "customer@example.com"),
            to=(MailAddress("Jack", account_email),),
            cc=(),
            received_at=datetime(2026, 7, 15, 1, 2, tzinfo=timezone.utc),
            in_reply_to="",
            references=(),
            text=INCOMING_BODY,
            attachments=(),
            size_bytes=2048,
        )
        if self.after_fetch is not None:
            callback = self.after_fetch
            self.after_fetch = None
            callback()
        return detail

    def generate_message_id(self, account_email: str, *, idempotency_key: str) -> str:
        self.calls.append(("generate_message_id", idempotency_key))
        return f"<{idempotency_key}@{account_email.split('@', 1)[1]}>"

    def send_reply(
        self,
        account_email: str,
        authorization_code: str,
        *,
        to: tuple[str, ...],
        cc: tuple[str, ...],
        subject: str,
        body_text: str,
        message_id: str,
        in_reply_to: str,
        references: tuple[str, ...],
    ) -> SendReplyResult:
        self.calls.append(
            (
                "send",
                {
                    "to": to,
                    "cc": cc,
                    "subject": subject,
                    "body_text": body_text,
                    "message_id": message_id,
                    "in_reply_to": in_reply_to,
                    "references": references,
                },
            )
        )
        if authorization_code != AUTHORIZATION_CODE:
            raise AssertionError("unexpected authorization code")
        if self.send_exception is not None:
            raise self.send_exception
        if self.fail_send:
            raise RuntimeError("connection dropped after SMTP DATA")
        return SendReplyResult(
            message_id=message_id,
            accepted_recipients=to + cc,
            sent_at=datetime.now(timezone.utc),
        )


@dataclass
class MailboxHarness:
    app: Flask
    db_path: Path
    credential_key: str
    gateway: FakeMailboxGateway
    ai_calls: list[tuple[MessageDetail, str, str, str]]
    user_state: dict[str, int]

    def store(self) -> MailboxStore:
        return MailboxStore(
            self.db_path,
            CredentialCipher.from_key(self.credential_key),
        )


class PersonalMailboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        self.temp_dir = Path(self._temporary_directory.name)

    def _build_harness(
        self,
        *,
        enabled: bool = True,
        gateway: FakeMailboxGateway | None = None,
        credential_key: str | None = None,
        forbidden_credential_keys: tuple[str, ...] = (),
    ) -> MailboxHarness:
        gateway = gateway or FakeMailboxGateway()
        db_path = self.temp_dir / f"mailbox-{len(list(self.temp_dir.iterdir()))}.sqlite3"
        credential_key = credential_key or Fernet.generate_key().decode("ascii")
        ai_calls: list[tuple[MessageDetail, str, str, str]] = []
        user_state = {"id": 1}

        app = Flask(
            __name__,
            template_folder=str(ROOT / "templates"),
            static_folder=str(ROOT / "static"),
        )
        app.config.update(TESTING=True, SECRET_KEY="mailbox-test-session-key")
        app.jinja_env.filters["datetime_human"] = lambda value: str(value or "")

        def current_user() -> dict[str, object]:
            owner = user_state["id"]
            return {
                "id": owner,
                "username": f"user-{owner}",
                "display_name": f"User {owner}",
                "job_title": "Tester",
            }

        @app.context_processor
        def inject_portal_globals() -> dict[str, object]:
            user = current_user()
            return {
                "auth_user": user,
                "auth_user_name": user["display_name"],
                "auth_user_job_title": user["job_title"],
                "auth_is_admin": False,
                "company_name": "Test Company",
                "portal_title": "Test Portal",
            }

        def dummy_endpoint() -> str:
            return ""

        for endpoint in (
            "index",
            "login",
            "logout",
            "favicon",
            "account_workbench",
            "account_history",
            "account_password",
            "admin_users",
        ):
            app.add_url_rule(
                f"/_test/{endpoint}",
                endpoint=endpoint,
                view_func=dummy_endpoint,
            )

        def generate_reply(
            message: MessageDetail,
            requirements: str,
            preferred_language: str,
            tone: str,
        ) -> GeneratedMailboxReply:
            ai_calls.append((message, requirements, preferred_language, tone))
            return GeneratedMailboxReply(
                subject="Re: Shipment question",
                body_text="AI generated reply draft",
                provider="fake-ai",
                model="fake-model",
            )

        register_mailbox_routes(
            app,
            MailboxRouteDeps(
                db_path=db_path,
                enabled=enabled,
                credential_key=credential_key,
                allowed_domains=("orientgrow.com",),
                recent_limit=20,
                current_user=current_user,
                current_user_id=lambda: user_state["id"],
                gateway_factory=lambda _domain: gateway,
                generate_reply=generate_reply,
                ai_service_name=lambda: "Fake AI",
                forbidden_credential_keys=forbidden_credential_keys,
            ),
        )
        return MailboxHarness(
            app=app,
            db_path=db_path,
            credential_key=credential_key,
            gateway=gateway,
            ai_calls=ai_calls,
            user_state=user_state,
        )

    @staticmethod
    def _csrf_token(client: object) -> str:
        with client.session_transaction() as session:
            return str(session[MAILBOX_CSRF_SESSION_KEY]["token"])

    def _connect(self, harness: MailboxHarness, client: object) -> str:
        response = client.get("/account/mailbox")
        self.assertEqual(response.status_code, 200)
        csrf_token = self._csrf_token(client)
        response = client.post(
            "/account/mailbox/connect",
            data={
                "csrf_token": csrf_token,
                "email_address": ACCOUNT_EMAIL,
                "authorization_code": AUTHORIZATION_CODE,
            },
        )
        self.assertEqual(response.status_code, 302)
        return csrf_token

    @staticmethod
    def _sync_page(
        *,
        uid: int,
        subject: str,
        next_before_uid: int | None,
        unread_count: int = 1,
    ) -> MailboxSyncResult:
        return MailboxSyncResult(
            account_email=ACCOUNT_EMAIL,
            uid_validity=UID_VALIDITY,
            unread_count=unread_count,
            messages=(
                MessageHeader(
                    uid=uid,
                    message_id=f"<incoming-{uid}@example.com>",
                    subject=subject,
                    sender=MailAddress("Customer", "customer@example.com"),
                    received_at=datetime(2026, 7, 15, 1, 2, tzinfo=timezone.utc),
                    is_unread=bool(unread_count),
                    has_attachments=False,
                    size_bytes=2048,
                ),
            ),
            next_before_uid=next_before_uid,
        )

    def _create_draft(
        self, harness: MailboxHarness, client: object, csrf_token: str
    ) -> object:
        response = client.post(
            f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}/draft",
            data={
                "csrf_token": csrf_token,
                "confirm_ai": "1",
                "reply_requirements": "Confirm the shipment date",
                "preferred_language": "English",
                "tone": "Professional",
            },
        )
        self.assertEqual(response.status_code, 302)
        drafts = harness.store().list_reply_drafts(1)
        self.assertEqual(len(drafts), 1)
        return drafts[0]

    @staticmethod
    def _send_payload(csrf_token: str, draft: object) -> dict[str, object]:
        return {
            "csrf_token": csrf_token,
            "confirm_send": "1",
            "revision": draft.revision,
            "subject": draft.subject,
            "body_text": draft.body_text,
        }

    def test_reading_pane_preserves_cached_list_without_fetching_other_bodies(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        self._connect(harness, client)
        fetches = self._call_count(harness.gateway, "fetch")
        response = client.get(f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}?page=1")
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        html = response.get_data(as_text=True)
        self.assertIn('aria-label="收件箱邮件列表"', html)
        self.assertIn('aria-label="邮件阅读区"', html)
        self.assertIn('aria-current="true"', html)
        self.assertIn('data-mail-search', html)
        self.assertIn(INCOMING_BODY, html)
        self.assertEqual(self._call_count(harness.gateway, "fetch"), fetches + 1)
        self.assertEqual(harness.ai_calls, [])
        inbox = client.get("/account/mailbox").get_data(as_text=True)
        self.assertIn("选择一封邮件开始阅读", inbox)
        self.assertNotIn(INCOMING_BODY, inbox)
        self.assertEqual(self._call_count(harness.gateway, "fetch"), fetches + 1)

    def test_mailbox_routes_match_release_snapshot(self) -> None:
        harness = self._build_harness()
        actual = sorted(
            (rule.rule, rule.endpoint, tuple(sorted(rule.methods - {"HEAD", "OPTIONS"})))
            for rule in harness.app.url_map.iter_rules()
            if rule.rule.startswith("/account/mailbox")
        )
        expected = sorted(
            (row["rule"], row["endpoint"], tuple(row["methods"]))
            for row in json.loads((ROOT / "tests/route_snapshot.json").read_text())
            if row["rule"].startswith("/account/mailbox")
        )
        self.assertEqual(actual, expected)

    def test_attachment_list_download_and_owner_isolation(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        self._connect(harness, client)
        detail = harness.gateway.fetch_message(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=MESSAGE_UID, expected_uid_validity=UID_VALIDITY)
        detail = replace(detail, attachments=(AttachmentMetadata("报价.xlsx", "application/octet-stream", 7, "", False),))
        url = f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}/attachments/0/download"
        with mock.patch.object(harness.gateway, "fetch_message", return_value=detail):
            page = client.get(f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(url, page.get_data(as_text=True))
        self.assertIn("报价.xlsx", page.get_data(as_text=True))
        with mock.patch.object(harness.gateway, "fetch_attachment", create=True, return_value=AttachmentDownload("报价.xlsx", b"PAYLOAD")) as fetch:
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b"PAYLOAD")
            self.assertIn("attachment;", response.headers["Content-Disposition"])
            self.assertIn("filename*=UTF-8", response.headers["Content-Disposition"])
            self.assertEqual(response.mimetype, "application/octet-stream")
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            self.assertNotIn("ETag", response.headers)
            fetch.assert_called_once_with(ACCOUNT_EMAIL, AUTHORIZATION_CODE, uid=MESSAGE_UID, expected_uid_validity=UID_VALIDITY, attachment_index=0)
            for invalid in ("200", "-1", "not-a-number"):
                self.assertEqual(client.get(url.replace("/0/download", f"/{invalid}/download")).status_code, 404)
            harness.user_state["id"] = 2
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(fetch.call_count, 1)
            harness.user_state["id"] = 0
            self.assertEqual(client.get(url).status_code, 401)
        self.assertEqual(harness.ai_calls, [])
        self.assertNotIn(b"PAYLOAD", harness.db_path.read_bytes())

    def test_attachment_rejects_missing_stale_or_disconnected_mailbox(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        self._connect(harness, client)
        url = f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}/attachments/0/download"
        for exception, status in ((MailboxNotFoundError("missing"), 404), (MailboxStaleUidError("stale"), 400)):
            with mock.patch.object(harness.gateway, "fetch_attachment", create=True, side_effect=exception):
                self.assertEqual(client.get(url).status_code, status)
        with mock.patch.object(harness.gateway, "fetch_attachment", create=True, return_value=AttachmentDownload("safe.txt", b"private")):
            with mock.patch.object(MailboxStore, "get_connection", side_effect=[harness.store().get_connection(1), None]):
                response = client.get(url)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(b"private", response.data)
        with mock.patch.object(harness.gateway, "fetch_attachment", create=True) as fetch:
            self.assertEqual(client.get(url, base_url="http://tools.example.com", environ_overrides={"REMOTE_ADDR": "203.0.113.10"}).status_code, 403)
            fetch.assert_not_called()

    def test_credentials_use_independent_fernet_key_and_never_store_code_plaintext(self) -> None:
        key_one = Fernet.generate_key()
        key_two = Fernet.generate_key()
        cipher_one = CredentialCipher.from_key(key_one)
        cipher_two = CredentialCipher.from_key(key_two)
        credentials = MailboxCredentials(ACCOUNT_EMAIL, AUTHORIZATION_CODE)

        encrypted = cipher_one.encrypt(credentials)
        self.assertNotIn(AUTHORIZATION_CODE.encode(), encrypted)
        self.assertEqual(cipher_one.decrypt(encrypted), credentials)
        with self.assertRaises(CredentialIntegrityError):
            cipher_two.decrypt(encrypted)

        db_path = self.temp_dir / "encrypted-store.sqlite3"
        store = MailboxStore(db_path, cipher_one)
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_EMAIL)
        store.store_credentials(1, credentials)
        with sqlite3.connect(db_path) as connection:
            blob = connection.execute(
                "SELECT encrypted_blob FROM mailbox_credentials WHERE owner_user_id = 1"
            ).fetchone()[0]
        self.assertNotIn(AUTHORIZATION_CODE.encode(), bytes(blob))
        self.assertNotIn(AUTHORIZATION_CODE.encode(), db_path.read_bytes())

    def test_store_isolates_owners_and_invalidates_old_uidvalidity(self) -> None:
        db_path = self.temp_dir / "owner-scope.sqlite3"
        store = MailboxStore(
            db_path,
            CredentialCipher.from_key(Fernet.generate_key()),
        )
        store.configure_connection(owner_user_id=1, account_email=ACCOUNT_EMAIL)
        store.configure_connection(owner_user_id=2, account_email="other@orientgrow.com")

        def summary(owner: int, validity: int, subject: str) -> MessageSummary:
            return MessageSummary(
                owner_user_id=owner,
                folder=DEFAULT_FOLDER,
                uid_validity=validity,
                remote_uid=7,
                message_id=f"<{owner}-{validity}@example.com>",
                subject=subject,
                sender_name="Sender",
                sender_address="sender@example.com",
                received_at=datetime.now(timezone.utc),
                is_unread=True,
                has_attachments=False,
                size_bytes=100,
                cached_at=datetime.now(timezone.utc),
            )

        store.replace_message_summaries(
            1, folder=DEFAULT_FOLDER, uid_validity=101, summaries=(summary(1, 101, "one-old"),)
        )
        store.replace_message_summaries(
            2, folder=DEFAULT_FOLDER, uid_validity=201, summaries=(summary(2, 201, "two"),)
        )
        store.replace_message_summaries(
            1, folder=DEFAULT_FOLDER, uid_validity=102, summaries=(summary(1, 102, "one-new"),)
        )

        self.assertIsNone(
            store.get_message_summary(
                1, folder=DEFAULT_FOLDER, uid_validity=101, remote_uid=7
            )
        )
        self.assertEqual(
            store.get_message_summary(
                1, folder=DEFAULT_FOLDER, uid_validity=102, remote_uid=7
            ).subject,
            "one-new",
        )
        self.assertIsNone(
            store.get_message_summary(
                1, folder=DEFAULT_FOLDER, uid_validity=201, remote_uid=7
            )
        )
        self.assertEqual([item.subject for item in store.list_message_summaries(2)], ["two"])
        with self.assertRaises(ValueError):
            store.replace_message_summaries(
                1,
                folder=DEFAULT_FOLDER,
                uid_validity=201,
                summaries=(summary(2, 201, "wrong owner"),),
            )

    def test_csrf_missing_and_cross_session_requests_fail(self) -> None:
        harness = self._build_harness()
        first_client = harness.app.test_client()
        second_client = harness.app.test_client()
        self.assertEqual(first_client.get("/account/mailbox").status_code, 200)
        first_token = self._csrf_token(first_client)
        connect_data = {
            "email_address": ACCOUNT_EMAIL,
            "authorization_code": AUTHORIZATION_CODE,
        }

        self.assertEqual(
            first_client.post("/account/mailbox/connect", data=connect_data).status_code,
            400,
        )
        self.assertEqual(
            second_client.post(
                "/account/mailbox/connect",
                data={**connect_data, "csrf_token": first_token},
            ).status_code,
            400,
        )
        self.assertEqual(harness.gateway.calls, [])
        self.assertIsNone(harness.store().get_connection(1))

    def test_history_pages_load_in_order_only_after_explicit_confirmation(self) -> None:
        gateway = FakeMailboxGateway()
        gateway.sync_pages = {
            None: self._sync_page(
                uid=42,
                subject="Newest mail",
                next_before_uid=41,
            ),
            41: self._sync_page(
                uid=40,
                subject="Older mail",
                next_before_uid=None,
                unread_count=0,
            ),
        }
        harness = self._build_harness(gateway=gateway)
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)

        first_page = client.get("/account/mailbox")
        self.assertEqual(first_page.status_code, 200)
        self.assertIn("Newest mail", first_page.get_data(as_text=True))
        self.assertNotIn("Older mail", first_page.get_data(as_text=True))
        self.assertIn("加载更早邮件", first_page.get_data(as_text=True))
        self.assertEqual(
            client.post("/account/mailbox/page", data={"page_number": "2"}).status_code,
            400,
        )
        self.assertEqual(
            client.post(
                "/account/mailbox/page",
                data={"csrf_token": csrf_token, "page_number": "3"},
                follow_redirects=True,
            ).status_code,
            200,
        )
        self.assertNotIn(("sync", (ACCOUNT_EMAIL, 20, 40)), gateway.calls)

        older_page = client.post(
            "/account/mailbox/page",
            data={"csrf_token": csrf_token, "page_number": "2"},
            follow_redirects=True,
        )
        self.assertEqual(older_page.status_code, 200)
        self.assertIn("Older mail", older_page.get_data(as_text=True))
        self.assertIn("已到当前可读取范围末尾", older_page.get_data(as_text=True))
        self.assertIn(("sync", (ACCOUNT_EMAIL, 20, 41)), gateway.calls)
        self.assertEqual(
            [item.subject for item in harness.store().get_message_page(1, page_number=1).messages],
            ["Newest mail"],
        )
        self.assertEqual(
            [item.subject for item in harness.store().get_message_page(1, page_number=2).messages],
            ["Older mail"],
        )

    def test_refresh_rebuilds_history_chain_from_the_latest_page(self) -> None:
        gateway = FakeMailboxGateway()
        gateway.sync_pages = {
            None: self._sync_page(uid=42, subject="Newest mail", next_before_uid=41),
            41: self._sync_page(uid=40, subject="Older mail", next_before_uid=None),
        }
        harness = self._build_harness(gateway=gateway)
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)
        client.post(
            "/account/mailbox/page",
            data={"csrf_token": csrf_token, "page_number": "2"},
        )
        self.assertIsNotNone(harness.store().get_message_page(1, page_number=2))

        gateway.sync_pages[None] = self._sync_page(
            uid=80,
            subject="New arrival after refresh",
            next_before_uid=None,
        )
        refreshed = client.post(
            "/account/mailbox/refresh",
            data={"csrf_token": csrf_token},
            follow_redirects=True,
        )
        self.assertEqual(refreshed.status_code, 200)
        self.assertIn("New arrival after refresh", refreshed.get_data(as_text=True))
        self.assertIsNone(harness.store().get_message_page(1, page_number=2))
        self.assertIsNone(
            harness.store().get_message_summary(
                1,
                folder=DEFAULT_FOLDER,
                uid_validity=UID_VALIDITY,
                remote_uid=40,
            )
        )

    def test_disabled_mailbox_fails_closed_without_gateway_or_database(self) -> None:
        harness = self._build_harness(enabled=False)
        client = harness.app.test_client()
        response = client.get("/account/mailbox")
        self.assertEqual(response.status_code, 200)
        self.assertIn("邮箱接入暂未启用", response.get_data(as_text=True))
        csrf_token = self._csrf_token(client)

        response = client.post(
            "/account/mailbox/connect",
            data={
                "csrf_token": csrf_token,
                "email_address": ACCOUNT_EMAIL,
                "authorization_code": AUTHORIZATION_CODE,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            client.post(
                "/account/mailbox/refresh", data={"csrf_token": csrf_token}
            ).status_code,
            302,
        )
        self.assertEqual(harness.gateway.calls, [])
        self.assertFalse(harness.db_path.exists())

    def test_fake_gateway_full_flow_requires_confirmation_and_blocks_duplicate_send(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)
        store = harness.store()

        connection = store.get_connection(1)
        self.assertEqual(connection.status, ConnectionStatus.CONNECTED)
        summary = store.get_message_summary(
            1,
            folder=DEFAULT_FOLDER,
            uid_validity=UID_VALIDITY,
            remote_uid=MESSAGE_UID,
        )
        self.assertIsNotNone(summary)
        self.assertNotIn(INCOMING_BODY.encode(), harness.db_path.read_bytes())

        message_response = client.get(
            f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}"
        )
        self.assertEqual(message_response.status_code, 200)
        self.assertIn(INCOMING_BODY, message_response.get_data(as_text=True))
        self.assertNotIn(INCOMING_BODY.encode(), harness.db_path.read_bytes())

        no_consent = client.post(
            f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}/draft",
            data={"csrf_token": csrf_token, "confirm_ai": "0"},
        )
        self.assertEqual(no_consent.status_code, 302)
        self.assertEqual(harness.ai_calls, [])

        draft = self._create_draft(harness, client, csrf_token)
        self.assertEqual(draft.send_state, SendState.DRAFT)
        self.assertEqual(len(harness.ai_calls), 1)
        self.assertEqual(harness.ai_calls[0][0].text, INCOMING_BODY)

        no_send_consent = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data={**self._send_payload(csrf_token, draft), "confirm_send": "0"},
        )
        self.assertEqual(no_send_consent.status_code, 302)
        self.assertEqual(self._call_count(harness.gateway, "send"), 0)

        send_response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data=self._send_payload(csrf_token, draft),
        )
        self.assertEqual(send_response.status_code, 302)
        sent_draft = harness.store().get_reply_draft(1, draft.draft_id)
        self.assertEqual(sent_draft.send_state, SendState.SENT)
        self.assertEqual(self._call_count(harness.gateway, "send"), 1)

        duplicate_response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data=self._send_payload(csrf_token, sent_draft),
        )
        self.assertEqual(duplicate_response.status_code, 302)
        self.assertEqual(self._call_count(harness.gateway, "send"), 1)
        self.assertEqual(
            harness.store().get_reply_draft(1, draft.draft_id).send_state,
            SendState.SENT,
        )

        with sqlite3.connect(harness.db_path) as connection:
            summary_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(mailbox_message_summaries)"
                ).fetchall()
            }
        self.assertFalse({"body", "body_text", "snippet"} & summary_columns)
        self.assertNotIn(INCOMING_BODY.encode(), harness.db_path.read_bytes())

    def test_compose_draft_validates_recipients_and_sends_once_after_confirmation(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)

        compose = client.get("/account/mailbox/compose")
        self.assertEqual(compose.status_code, 200)
        self.assertIn("写邮件", compose.get_data(as_text=True))
        invalid = client.post(
            "/account/mailbox/compose",
            data={
                "csrf_token": csrf_token,
                "to_addresses": "Customer <customer@example.com>",
                "cc_addresses": "",
                "subject": "New order",
                "body_text": "Please confirm the order.",
            },
            follow_redirects=True,
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertIn("纯邮箱地址", invalid.get_data(as_text=True))
        self.assertEqual(harness.store().list_reply_drafts(1), [])

        created = client.post(
            "/account/mailbox/compose",
            data={
                "csrf_token": csrf_token,
                "to_addresses": "customer@example.com, buyer@example.com",
                "cc_addresses": "manager@example.com",
                "subject": "New order",
                "body_text": "Please confirm the order.",
            },
        )
        self.assertEqual(created.status_code, 302)
        draft = harness.store().list_reply_drafts(1)[0]
        self.assertEqual(draft.source_folder, "OUTBOX")
        self.assertEqual(draft.to_addresses, ("customer@example.com", "buyer@example.com"))
        self.assertEqual(draft.cc_addresses, ("manager@example.com",))

        no_consent = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data={
                "csrf_token": csrf_token,
                "revision": draft.revision,
                "to_addresses": "customer@example.com, buyer@example.com",
                "cc_addresses": "manager@example.com",
                "subject": draft.subject,
                "body_text": draft.body_text,
            },
        )
        self.assertEqual(no_consent.status_code, 302)
        self.assertEqual(self._call_count(harness.gateway, "send"), 0)

        sent = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data={
                "csrf_token": csrf_token,
                "confirm_send": "1",
                "revision": draft.revision,
                "to_addresses": "customer@example.com, buyer@example.com",
                "cc_addresses": "manager@example.com",
                "subject": draft.subject,
                "body_text": draft.body_text,
            },
        )
        self.assertEqual(sent.status_code, 302)
        saved = harness.store().get_reply_draft(1, draft.draft_id)
        self.assertEqual(saved.send_state, SendState.SENT)
        send_call = next(payload for name, payload in harness.gateway.calls if name == "send")
        self.assertEqual(send_call["to"], ("customer@example.com", "buyer@example.com"))
        self.assertEqual(send_call["cc"], ("manager@example.com",))
        self.assertEqual(send_call["in_reply_to"], "")
        sent_page = client.get("/account/mailbox/sent")
        self.assertEqual(sent_page.status_code, 200)
        self.assertIn("New order", sent_page.get_data(as_text=True))

    def test_send_exception_is_persisted_as_send_unknown_and_cannot_retry(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)
        draft = self._create_draft(harness, client, csrf_token)
        harness.gateway.fail_send = True

        response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data=self._send_payload(csrf_token, draft),
        )
        self.assertEqual(response.status_code, 302)
        unknown_draft = harness.store().get_reply_draft(1, draft.draft_id)
        self.assertEqual(unknown_draft.send_state, SendState.SEND_UNKNOWN)
        self.assertEqual(unknown_draft.last_send_error_code, "send_result_unknown")
        self.assertEqual(self._call_count(harness.gateway, "send"), 1)

        response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data=self._send_payload(csrf_token, unknown_draft),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._call_count(harness.gateway, "send"), 1)
        self.assertEqual(
            harness.store().get_reply_draft(1, draft.draft_id).send_state,
            SendState.SEND_UNKNOWN,
        )
        switched = client.post(
            "/account/mailbox/connect",
            data={
                "csrf_token": csrf_token,
                "email_address": "finance@orientgrow.com",
                "authorization_code": AUTHORIZATION_CODE,
            },
            follow_redirects=True,
        )
        self.assertEqual(switched.status_code, 200)
        self.assertIn("系统未切换邮箱或清除记录", switched.get_data(as_text=True))
        self.assertEqual(harness.store().get_connection(1).account_email, ACCOUNT_EMAIL)
        self.assertEqual(
            harness.store().get_reply_draft(1, draft.draft_id).send_state,
            SendState.SEND_UNKNOWN,
        )

    def test_mailbox_pages_fail_closed_on_public_http_and_set_private_headers(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        public_http = client.get(
            "/account/mailbox",
            base_url="http://portal.example.test",
            environ_overrides={"REMOTE_ADDR": "203.0.113.8"},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(public_http.status_code, 403)
        secure = client.get(
            "/account/mailbox",
            base_url="https://portal.example.test",
            environ_overrides={"REMOTE_ADDR": "203.0.113.8"},
        )
        self.assertEqual(secure.status_code, 200)
        self.assertEqual(secure.headers["Cache-Control"], "no-store, private")
        self.assertEqual(secure.headers["Pragma"], "no-cache")
        self.assertEqual(secure.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(secure.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", secure.headers["Content-Security-Policy"])

    def test_mailbox_post_cap_rejects_oversized_form_before_gateway_access(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        self.assertEqual(client.get("/account/mailbox").status_code, 200)
        csrf_token = self._csrf_token(client)
        response = client.post(
            "/account/mailbox/connect",
            data={
                "csrf_token": csrf_token,
                "email_address": ACCOUNT_EMAIL,
                "authorization_code": "x" * (40 * 1024),
            },
        )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(harness.gateway.calls, [])

    def test_route_rejects_reused_mailbox_key_and_handles_non_ascii_forbidden_key(self) -> None:
        shared_key = Fernet.generate_key().decode("ascii")
        reused = self._build_harness(
            credential_key=shared_key,
            forbidden_credential_keys=(shared_key,),
        )
        reused_client = reused.app.test_client()
        reused_page = reused_client.get("/account/mailbox")
        self.assertEqual(reused_page.status_code, 200)
        self.assertIn("安全配置尚未完成", reused_page.get_data(as_text=True))
        self.assertFalse(reused.db_path.exists())

        independent = self._build_harness(
            forbidden_credential_keys=("非ASCII会话密钥",),
        )
        independent_page = independent.app.test_client().get("/account/mailbox")
        self.assertEqual(independent_page.status_code, 200)
        self.assertNotIn("安全配置尚未完成", independent_page.get_data(as_text=True))

    def test_owner_switch_invalidates_csrf_and_cannot_fetch_or_send_first_owner_data(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        first_token = self._connect(harness, client)
        draft = self._create_draft(harness, client, first_token)
        fetches_before = self._call_count(harness.gateway, "fetch")
        sends_before = self._call_count(harness.gateway, "send")

        harness.user_state["id"] = 2
        self.assertEqual(
            client.get(f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}").status_code,
            404,
        )
        self.assertEqual(
            client.get(f"/account/mailbox/drafts/{draft.draft_id}").status_code,
            404,
        )
        response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data=self._send_payload(first_token, draft),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._call_count(harness.gateway, "fetch"), fetches_before)
        self.assertEqual(self._call_count(harness.gateway, "send"), sends_before)

    def test_old_message_fetch_cannot_save_draft_after_account_switch(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)

        def switch_account_after_fetch() -> None:
            store = harness.store()
            store.configure_connection(
                owner_user_id=1,
                account_email="finance@orientgrow.com",
            )
            store.store_credentials(
                1,
                MailboxCredentials(
                    "finance@orientgrow.com",
                    AUTHORIZATION_CODE,
                ),
            )

        harness.gateway.after_fetch = switch_account_after_fetch
        response = client.post(
            f"/account/mailbox/messages/{UID_VALIDITY}/{MESSAGE_UID}/draft",
            data={
                "csrf_token": csrf_token,
                "confirm_ai": "1",
                "reply_requirements": "Reply to the fetched message",
            },
        )
        self.assertEqual(response.status_code, 302)
        store = harness.store()
        self.assertEqual(
            store.get_connection(1).account_email,
            "finance@orientgrow.com",
        )
        self.assertEqual(store.list_reply_drafts(1), [])
        self.assertEqual(len(harness.ai_calls), 0)

    def test_failed_connect_cleanup_cannot_delete_concurrent_success(self) -> None:
        harness = self._build_harness()
        stale_client = harness.app.test_client()
        winner_client = harness.app.test_client()
        self.assertEqual(stale_client.get("/account/mailbox").status_code, 200)
        stale_token = self._csrf_token(stale_client)
        self.assertEqual(winner_client.get("/account/mailbox").status_code, 200)
        winner_token = self._csrf_token(winner_client)
        stale_account = "stale@orientgrow.com"
        winner_account = "winner@orientgrow.com"
        stale_entered = threading.Event()
        winner_saved = threading.Event()
        first_status: list[int] = []
        original_store_credentials = MailboxStore.store_credentials

        def controlled_store_credentials(
            store: MailboxStore,
            owner_user_id: int,
            credentials: MailboxCredentials,
        ) -> None:
            if credentials.account_email == stale_account:
                stale_entered.set()
                if not winner_saved.wait(timeout=5):
                    raise RuntimeError("winner connect timed out")
                raise RuntimeError("simulated stale connect failure")
            original_store_credentials(store, owner_user_id, credentials)
            if credentials.account_email == winner_account:
                winner_saved.set()

        def run_stale_connect() -> None:
            response = stale_client.post(
                "/account/mailbox/connect",
                data={
                    "csrf_token": stale_token,
                    "email_address": stale_account,
                    "authorization_code": AUTHORIZATION_CODE,
                },
            )
            first_status.append(response.status_code)

        with mock.patch.object(
            MailboxStore,
            "store_credentials",
            new=controlled_store_credentials,
        ):
            stale_thread = threading.Thread(target=run_stale_connect)
            stale_thread.start()
            self.assertTrue(stale_entered.wait(timeout=5))
            winner_response = winner_client.post(
                "/account/mailbox/connect",
                data={
                    "csrf_token": winner_token,
                    "email_address": winner_account,
                    "authorization_code": AUTHORIZATION_CODE,
                },
            )
            self.assertEqual(winner_response.status_code, 302)
            stale_thread.join(timeout=5)
            self.assertFalse(stale_thread.is_alive())

        self.assertEqual(first_status, [302])
        store = harness.store()
        self.assertEqual(store.get_connection(1).account_email, winner_account)
        self.assertEqual(store.load_credentials(1).account_email, winner_account)

    def test_stale_confirmation_revision_never_reaches_smtp(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)
        draft = self._create_draft(harness, client, csrf_token)
        store = harness.store()
        store.update_reply_draft(
            1,
            draft.draft_id,
            subject="A newer edit",
            to_addresses=draft.to_addresses,
            cc_addresses=draft.cc_addresses,
            body_text=draft.body_text,
            expected_revision=draft.revision,
        )
        response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data=self._send_payload(csrf_token, draft),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._call_count(harness.gateway, "send"), 0)
        self.assertEqual(
            harness.store().get_reply_draft(1, draft.draft_id).send_state,
            SendState.DRAFT,
        )

    def test_invalid_outbound_control_character_is_rejected_before_send_claim(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)
        draft = self._create_draft(harness, client, csrf_token)

        response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data={
                **self._send_payload(csrf_token, draft),
                "body_text": "reviewed body\x00hidden data",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._call_count(harness.gateway, "send"), 0)
        self.assertEqual(
            harness.store().get_reply_draft(1, draft.draft_id).send_state,
            SendState.DRAFT,
        )

    def test_untrusted_send_exception_is_redacted_and_disconnect_cannot_erase_unknown(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)
        draft = self._create_draft(harness, client, csrf_token)
        sentinel = "SECRET_BODY_AND_AUTH_CODE_MUST_NOT_FLASH"
        harness.gateway.send_exception = ValueError(sentinel)
        response = client.post(
            f"/account/mailbox/drafts/{draft.draft_id}/send",
            data=self._send_payload(csrf_token, draft),
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(sentinel, response.get_data(as_text=True))
        unknown = harness.store().get_reply_draft(1, draft.draft_id)
        self.assertEqual(unknown.send_state, SendState.SEND_UNKNOWN)

        no_confirm = client.post(
            "/account/mailbox/disconnect",
            data={"csrf_token": csrf_token},
        )
        self.assertEqual(no_confirm.status_code, 302)
        self.assertIsNotNone(harness.store().get_connection(1))
        blocked = client.post(
            "/account/mailbox/disconnect",
            data={"csrf_token": csrf_token, "confirm_disconnect": "1"},
            follow_redirects=True,
        )
        self.assertEqual(blocked.status_code, 200)
        self.assertIn("不会断开或清除记录", blocked.get_data(as_text=True))
        self.assertEqual(
            harness.store().get_reply_draft(1, draft.draft_id).send_state,
            SendState.SEND_UNKNOWN,
        )

    def test_sensitive_dataclass_reprs_redact_bodies_and_route_key(self) -> None:
        harness = self._build_harness()
        client = harness.app.test_client()
        csrf_token = self._connect(harness, client)
        draft = self._create_draft(harness, client, csrf_token)
        message = harness.gateway.fetch_message(
            ACCOUNT_EMAIL,
            AUTHORIZATION_CODE,
            uid=MESSAGE_UID,
            expected_uid_validity=UID_VALIDITY,
        )
        self.assertNotIn(INCOMING_BODY, repr(message))
        self.assertNotIn(str(draft.body_text), repr(draft))
        generated = GeneratedMailboxReply("subject", "REPLY_BODY_SENTINEL")
        self.assertNotIn("REPLY_BODY_SENTINEL", repr(generated))

    @staticmethod
    def _call_count(gateway: FakeMailboxGateway, name: str) -> int:
        return sum(1 for call_name, _payload in gateway.calls if call_name == name)


if __name__ == "__main__":
    unittest.main()
