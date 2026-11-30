from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from portal_tools.mailbox.outbound import OutboundMailboxConfig
from portal_tools.mailbox.provider_263 import MailboxSendUnknownError
from portal_tools.packaging_approval import email_reminders
from portal_tools.packaging_approval.email_recipients import (
    PackagingEmailRecipientDirectoryConfig,
)


class _FakeNotifications:
    def __init__(self, items: list[dict[str, object]]) -> None:
        self.items = [dict(item) for item in items]
        self.pending_calls: list[float] = []

    @staticmethod
    def _portal_datetime_from_timestamp(value: float) -> float:
        return value

    @staticmethod
    def _portal_is_weekend(_value: object) -> bool:
        return False

    def _packaging_approval_pending_reviewer_reminder_items(
        self,
        now: float,
    ) -> list[dict[str, object]]:
        self.pending_calls.append(now)
        return [dict(item) for item in self.items]

    @staticmethod
    def _packaging_approval_reminder_slot_index(
        item: dict[str, object],
        _now: float,
    ) -> int:
        return int(item.get("test_slot_index") or 0)

    def _packaging_approval_reminder_item_due(
        self,
        item: dict[str, object],
        state_items: dict[str, object],
        *,
        now: float,
    ) -> bool:
        current_slot = self._packaging_approval_reminder_slot_index(item, now)
        record = state_items.get(str(item.get("key") or ""))
        if not isinstance(record, dict):
            return current_slot > 0
        return current_slot > int(record.get("last_slot_index") or 0)


class _SendRecorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.message_id_keys: list[str] = []
        self.factory_calls = 0
        self._lock = threading.Lock()

    def record_factory_call(self) -> None:
        with self._lock:
            self.factory_calls += 1

    def record_message_id_key(self, key: str) -> None:
        with self._lock:
            self.message_id_keys.append(key)

    def record_send(self, payload: dict[str, object]) -> None:
        with self._lock:
            self.calls.append(payload)


class _FakeSenderFactory:
    def __init__(
        self,
        *,
        recorder: _SendRecorder | None = None,
        mode: str = "sent",
        send_entered: threading.Event | None = None,
        release_send: threading.Event | None = None,
    ) -> None:
        self.recorder = recorder or _SendRecorder()
        self.mode = mode
        self.send_entered = send_entered
        self.release_send = release_send

    def __call__(self, _config: OutboundMailboxConfig) -> _FakeSender:
        self.recorder.record_factory_call()
        return _FakeSender(self)


class _FakeSender:
    sender_user_id = 900
    sender_email = "packaging-sender@example.test"

    def __init__(self, factory: _FakeSenderFactory) -> None:
        self.factory = factory

    def message_id_for(self, idempotency_key: str) -> str:
        self.factory.recorder.record_message_id_key(idempotency_key)
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:32]
        return f"<packaging-{digest}@example.test>"

    def send_plaintext(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        idempotency_key: str,
        message_id: str | None = None,
    ) -> object:
        payload = {
            "recipient": recipient,
            "subject": subject,
            "body": body,
            "idempotency_key": idempotency_key,
            "message_id": message_id,
        }
        self.factory.recorder.record_send(payload)
        if self.factory.send_entered is not None:
            self.factory.send_entered.set()
        if self.factory.release_send is not None:
            if not self.factory.release_send.wait(timeout=5):
                raise AssertionError("fake email send was not released")
        if self.factory.mode == "unknown":
            raise MailboxSendUnknownError(
                message_id=str(message_id or ""),
                message="test SMTP result is unknown",
            )
        return object()


class _FakeRecipientDirectoryFactory:
    def __init__(self, recipients: dict[int, str], *, ready: bool = True) -> None:
        self.recipients = dict(recipients)
        self.ready = ready
        self.factory_calls = 0
        self.ready_calls = 0
        self.lookup_calls: list[int] = []

    def __call__(
        self,
        _config: PackagingEmailRecipientDirectoryConfig,
    ) -> _FakeRecipientDirectory:
        self.factory_calls += 1
        return _FakeRecipientDirectory(self)


class _FakeRecipientDirectory:
    def __init__(self, factory: _FakeRecipientDirectoryFactory) -> None:
        self.factory = factory

    def ensure_ready(self) -> None:
        self.factory.ready_calls += 1
        if not self.factory.ready:
            raise email_reminders.PackagingEmailRecipientDirectoryNotReady("test directory disabled")

    def recipient_address(self, owner_user_id: int) -> str | None:
        user_id = int(owner_user_id)
        self.factory.lookup_calls.append(user_id)
        return self.factory.recipients.get(user_id)


class PackagingEmailReminderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(
            prefix="packaging-email-reminders-"
        )
        self.addCleanup(self._temporary_directory.cleanup)
        self.root = Path(self._temporary_directory.name)

    def _config(
        self,
        name: str = "default",
        *,
        enabled: bool = True,
    ) -> email_reminders.PackagingEmailReminderConfig:
        state_dir = self.root / name
        ledger_path = state_dir / "email_reviewer_reminders.db"
        return email_reminders.PackagingEmailReminderConfig(
            enabled=enabled,
            ledger_path=ledger_path,
            lock_path=state_dir / "email_reviewer_reminders.lock",
            recipients=PackagingEmailRecipientDirectoryConfig(
                directory_path=state_dir / "email_recipients.db",
                auth_db_path=state_dir / "users.db",
            ),
            outbound=OutboundMailboxConfig(
                db_path=self.root / "unused-mailbox.db",
                mailbox_enabled=True,
                credential_key="fake-test-key-never-used",
                allowed_domains=("example.test",),
                imap_host="imap.example.test",
                imap_port=993,
                smtp_host="smtp.example.test",
                smtp_port=465,
                timeout_seconds=3,
                max_message_bytes=1024 * 1024,
                sender_user_id=900,
            ),
        )

    @staticmethod
    def _item(
        *,
        project_id: int = 7,
        version_id: int = 11,
        user_id: int = 13,
        slot_index: int = 1,
        due_at: float = 200.0,
        title: str = "测试包装",
    ) -> dict[str, object]:
        return {
            "key": f"{project_id}:{version_id}:{user_id}",
            "project_id": project_id,
            "version_id": version_id,
            "user_id": user_id,
            "user_name": f"审核人{user_id}",
            "project_title": title,
            "version_label": f"V{version_id}",
            "role_label": "业务审核",
            "detail_url": f"https://portal.example.test/packaging/{project_id}",
            "deadline": {"due_at": due_at, "label": "已到期", "due_label": "今天"},
            "deadline_label": "已到期",
            "due_label": "今天",
            "started_at": 1.0,
            "test_slot_index": slot_index,
        }

    @staticmethod
    def _attempt_rows(path: Path) -> list[dict[str, object]]:
        with sqlite3.connect(path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT item_key, slot_index, claim_id, status, attempted_at,
                       finished_at, sent_at, project_id, version_id, user_id,
                       recipient_email, message_id, body_sha256, error_code
                FROM packaging_email_reminder_attempts
                ORDER BY item_key, slot_index
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _seed_sending_attempt(
        self,
        config: email_reminders.PackagingEmailReminderConfig,
        item: dict[str, object],
        *,
        attempted_at: float,
    ) -> None:
        with email_reminders._connect_ledger(config.ledger_path) as connection:
            email_reminders._ensure_ledger_schema(connection)
            email_reminders._claim_items(
                connection,
                claim_id="preexisting-test-claim",
                attempted_at=attempted_at,
                user_id=int(item["user_id"]),
                recipient="reviewer13@example.test",
                message_id="<preexisting@example.test>",
                body_sha256="0" * 64,
                items=[item],
                slots=[int(item["test_slot_index"])],
            )

    def test_disabled_by_default_does_not_create_state_or_sender(self) -> None:
        config = self._config("disabled", enabled=False)
        sender_factory = Mock(side_effect=AssertionError("sender must not be created"))
        recipient_directory_factory = Mock(
            side_effect=AssertionError("recipient directory must not be accessed")
        )

        result = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=object(),
            sender_factory=sender_factory,
            recipient_directory_factory=recipient_directory_factory,
        )

        self.assertFalse(result.enabled)
        self.assertFalse(result.ready)
        self.assertEqual(result.sent, 0)
        sender_factory.assert_not_called()
        recipient_directory_factory.assert_not_called()
        self.assertFalse(config.ledger_path.exists())
        self.assertFalse(config.lock_path.exists())
        self.assertFalse(config.ledger_path.parent.exists())

    def test_enabled_channel_requires_enabled_directory_before_sender_or_ledger(self) -> None:
        config = self._config("directory-disabled", enabled=True)
        sender_factory = Mock(side_effect=AssertionError("sender must not be created"))
        recipient_directory_factory = _FakeRecipientDirectoryFactory({}, ready=False)

        result = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=object(),
            sender_factory=sender_factory,
            recipient_directory_factory=recipient_directory_factory,
        )

        self.assertTrue(result.enabled)
        self.assertFalse(result.ready)
        self.assertEqual(result.failed, 1)
        self.assertEqual(result.error_code, "recipient_directory_not_ready")
        self.assertEqual(recipient_directory_factory.factory_calls, 1)
        self.assertEqual(recipient_directory_factory.ready_calls, 1)
        sender_factory.assert_not_called()
        self.assertFalse(config.ledger_path.exists())
        self.assertFalse(config.lock_path.exists())

    def test_success_is_not_resent_after_fresh_sender_restart_in_same_slot(self) -> None:
        config = self._config("restart-success")
        item = self._item()
        notifications = _FakeNotifications([item])
        recorder = _SendRecorder()

        first = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=notifications,
            sender_factory=_FakeSenderFactory(
                recorder=recorder,
            ),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )
        second = email_reminders.run_packaging_email_reminders(
            now=101.0,
            config=config,
            notifications_module=notifications,
            sender_factory=_FakeSenderFactory(
                recorder=recorder,
            ),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        self.assertEqual(first.sent, 1)
        self.assertEqual(first.due_before_send, 1)
        self.assertEqual(second.sent, 0)
        self.assertEqual(second.due_before_send, 0)
        self.assertEqual(len(recorder.calls), 1)
        self.assertEqual(recorder.factory_calls, 2)
        rows = self._attempt_rows(config.ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(rows[0]["slot_index"], 1)

    def test_missing_recipient_directory_entry_skips_only_that_user(self) -> None:
        config = self._config("missing-recipient")
        items = [
            self._item(user_id=13, project_id=7, version_id=11),
            self._item(user_id=14, project_id=8, version_id=12),
        ]
        recorder = _SendRecorder()

        result = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=_FakeNotifications(items),
            sender_factory=_FakeSenderFactory(
                recorder=recorder,
            ),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        self.assertEqual(result.pending, 2)
        self.assertEqual(result.due_before_send, 2)
        self.assertEqual(result.sent, 1)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(result.failed, 0)
        self.assertEqual([call["recipient"] for call in recorder.calls], ["reviewer13@example.test"])
        rows = self._attempt_rows(config.ledger_path)
        self.assertEqual([row["user_id"] for row in rows], [13])

    def test_duplicate_roles_for_same_reviewer_are_merged_before_claim(self) -> None:
        config = self._config("duplicate-reviewer-roles")
        first = self._item()
        first["role_label"] = "采购审核"
        second = dict(first)
        second["role_label"] = "业务审核"
        recorder = _SendRecorder()

        result = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=_FakeNotifications([first, second]),
            sender_factory=_FakeSenderFactory(
                recorder=recorder,
            ),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        self.assertEqual(result.pending, 2)
        self.assertEqual(result.due_before_send, 1)
        self.assertEqual(result.sent, 1)
        self.assertEqual(result.failed, 0)
        self.assertEqual(len(recorder.calls), 1)
        self.assertIn("业务审核、采购审核", str(recorder.calls[0]["body"]))
        self.assertEqual(len(self._attempt_rows(config.ledger_path)), 1)

    def test_unknown_send_is_persisted_and_never_retried(self) -> None:
        config = self._config("unknown")
        item = self._item()
        notifications = _FakeNotifications([item])
        recorder = _SendRecorder()

        first = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=notifications,
            sender_factory=_FakeSenderFactory(
                recorder=recorder,
                mode="unknown",
            ),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )
        second = email_reminders.run_packaging_email_reminders(
            now=101.0,
            config=config,
            notifications_module=notifications,
            sender_factory=_FakeSenderFactory(
                recorder=recorder,
            ),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        self.assertEqual(first.uncertain, 1)
        self.assertEqual(first.sent, 0)
        self.assertEqual(second.due_before_send, 0)
        self.assertEqual(second.sent, 0)
        self.assertEqual(len(recorder.calls), 1)
        rows = self._attempt_rows(config.ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "send_unknown")
        self.assertEqual(rows[0]["error_code"], "smtp_result_unknown")

    def test_preexisting_sending_is_recovered_to_unknown_before_scan(self) -> None:
        config = self._config("preexisting-sending")
        item = self._item()
        self._seed_sending_attempt(config, item, attempted_at=99.0)
        recorder = _SendRecorder()

        result = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=_FakeNotifications([item]),
            sender_factory=_FakeSenderFactory(
                recorder=recorder,
            ),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        self.assertEqual(result.recovered_unknown, 1)
        self.assertEqual(result.uncertain, 1)
        self.assertEqual(result.error_code, "worker_interrupted")
        self.assertEqual(result.due_before_send, 0)
        self.assertEqual(recorder.calls, [])
        rows = self._attempt_rows(config.ledger_path)
        self.assertEqual(rows[0]["status"], "send_unknown")
        self.assertEqual(rows[0]["error_code"], "worker_interrupted")

    def test_finalize_interruption_is_recovered_next_run_without_resend(self) -> None:
        config = self._config("finalize-interrupted")
        item = self._item()
        notifications = _FakeNotifications([item])
        recorder = _SendRecorder()
        sender_factory = _FakeSenderFactory(
            recorder=recorder,
        )
        recipient_directory_factory = _FakeRecipientDirectoryFactory(
            {13: "reviewer13@example.test"}
        )

        with patch.object(
            email_reminders,
            "_finish_claim",
            side_effect=email_reminders.PackagingEmailReminderStateError("test finalize failure"),
        ):
            first = email_reminders.run_packaging_email_reminders(
                now=100.0,
                config=config,
                notifications_module=notifications,
                sender_factory=sender_factory,
                recipient_directory_factory=recipient_directory_factory,
            )

        self.assertEqual(first.uncertain, 1)
        self.assertEqual(first.error_code, "claim_finalize_failed")
        self.assertEqual(self._attempt_rows(config.ledger_path)[0]["status"], "sending")

        second = email_reminders.run_packaging_email_reminders(
            now=101.0,
            config=config,
            notifications_module=notifications,
            sender_factory=sender_factory,
            recipient_directory_factory=recipient_directory_factory,
        )

        self.assertEqual(second.recovered_unknown, 1)
        self.assertEqual(second.uncertain, 1)
        self.assertEqual(second.due_before_send, 0)
        self.assertEqual(len(recorder.calls), 1)
        rows = self._attempt_rows(config.ledger_path)
        self.assertEqual(rows[0]["status"], "send_unknown")
        self.assertEqual(rows[0]["error_code"], "worker_interrupted")

    def test_claim_persist_failure_happens_before_transport_send(self) -> None:
        config = self._config("claim-failure")
        recorder = _SendRecorder()

        with patch.object(
            email_reminders,
            "_claim_items",
            side_effect=email_reminders.PackagingEmailReminderStateError("test disk failure"),
        ):
            result = email_reminders.run_packaging_email_reminders(
                now=100.0,
                config=config,
                notifications_module=_FakeNotifications([self._item()]),
                sender_factory=_FakeSenderFactory(
                    recorder=recorder,
                ),
                recipient_directory_factory=_FakeRecipientDirectoryFactory(
                    {13: "reviewer13@example.test"}
                ),
            )

        self.assertGreaterEqual(result.failed, 1)
        self.assertEqual(result.error_code, "email_ledger_failed")
        self.assertEqual(recorder.calls, [])

    def test_same_process_concurrent_runs_send_only_once(self) -> None:
        config = self._config("concurrent")
        notifications = _FakeNotifications([self._item()])
        recorder = _SendRecorder()
        send_entered = threading.Event()
        release_send = threading.Event()
        sender_factory = _FakeSenderFactory(
            recorder=recorder,
            send_entered=send_entered,
            release_send=release_send,
        )
        recipient_directory_factory = _FakeRecipientDirectoryFactory(
            {13: "reviewer13@example.test"}
        )
        results: list[email_reminders.PackagingEmailReminderRunResult] = []

        def run_once() -> None:
            results.append(
                email_reminders.run_packaging_email_reminders(
                    now=100.0,
                    config=config,
                    notifications_module=notifications,
                    sender_factory=sender_factory,
                    recipient_directory_factory=recipient_directory_factory,
                )
            )

        first_thread = threading.Thread(target=run_once, name="email-reminder-first")
        second_thread = threading.Thread(target=run_once, name="email-reminder-second")
        first_thread.start()
        try:
            self.assertTrue(send_entered.wait(timeout=5))
            second_thread.start()
            second_thread.join(timeout=5)
            self.assertFalse(second_thread.is_alive())
        finally:
            release_send.set()
        first_thread.join(timeout=5)
        self.assertFalse(first_thread.is_alive())

        self.assertEqual(len(results), 2)
        self.assertEqual(sum(result.sent for result in results), 1)
        self.assertEqual(sum(result.busy for result in results), 1)
        self.assertEqual(len(recorder.calls), 1)
        self.assertEqual(len(self._attempt_rows(config.ledger_path)), 1)

    def test_pending_item_order_does_not_change_idempotency_key(self) -> None:
        first_item = self._item(
            project_id=7,
            version_id=11,
            user_id=13,
            due_at=300.0,
            title="后排序项目",
        )
        second_item = self._item(
            project_id=8,
            version_id=12,
            user_id=13,
            due_at=100.0,
            title="先排序项目",
        )
        recorder = _SendRecorder()

        for name, items in (
            ("ordered-a", [first_item, second_item]),
            ("ordered-b", [second_item, first_item]),
        ):
            result = email_reminders.run_packaging_email_reminders(
                now=100.0,
                config=self._config(name),
                notifications_module=_FakeNotifications(items),
                sender_factory=_FakeSenderFactory(
                    recorder=recorder,
                ),
                recipient_directory_factory=_FakeRecipientDirectoryFactory(
                    {13: "reviewer13@example.test"}
                ),
            )
            self.assertEqual(result.sent, 1)

        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual(
            recorder.calls[0]["idempotency_key"],
            recorder.calls[1]["idempotency_key"],
        )
        self.assertEqual(recorder.calls[0]["message_id"], recorder.calls[1]["message_id"])
        self.assertEqual(recorder.calls[0]["subject"], recorder.calls[1]["subject"])
        self.assertEqual(recorder.calls[0]["body"], recorder.calls[1]["body"])

    def test_email_run_does_not_touch_independent_dingtalk_state_file(self) -> None:
        config = self._config("channel-isolation")
        dingtalk_state_path = self.root / "dingtalk" / "dingtalk_reviewer_reminders.json"
        dingtalk_state_path.parent.mkdir(parents=True)
        sentinel = b'{"items":{"keep":{"last_status":"sent"}}}\n'
        dingtalk_state_path.write_bytes(sentinel)
        before_stat = os.stat(dingtalk_state_path)

        result = email_reminders.run_packaging_email_reminders(
            now=100.0,
            config=config,
            notifications_module=_FakeNotifications([self._item()]),
            sender_factory=_FakeSenderFactory(),
            recipient_directory_factory=_FakeRecipientDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        after_stat = os.stat(dingtalk_state_path)
        self.assertEqual(result.sent, 1)
        self.assertEqual(dingtalk_state_path.read_bytes(), sentinel)
        self.assertEqual(
            (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns),
            (before_stat.st_dev, before_stat.st_ino, before_stat.st_size, before_stat.st_mtime_ns),
        )

    def test_invalid_email_enabled_flag_fails_without_building_sender(self) -> None:
        sender_factory = Mock(side_effect=AssertionError("sender must not be created"))
        recipient_directory_factory = Mock(
            side_effect=AssertionError("recipient directory must not be accessed")
        )
        with patch.dict(
            os.environ,
            {"PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "treu"},
        ):
            result = email_reminders.run_packaging_email_reminders(
                now=100.0,
                notifications_module=object(),
                sender_factory=sender_factory,
                recipient_directory_factory=recipient_directory_factory,
            )

        self.assertFalse(result.enabled)
        self.assertEqual(result.failed, 1)
        self.assertEqual(result.error_code, "invalid_enabled_flag")
        sender_factory.assert_not_called()
        recipient_directory_factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
