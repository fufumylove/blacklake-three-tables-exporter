from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

from portal_tools.mailbox.outbound import OutboundMailboxConfig
from portal_tools.mailbox.provider_263 import (
    MailboxConnectionError,
    MailboxPartialSendError,
    MailboxSendUnknownError,
)
from portal_tools.packaging_approval import email_digests
from portal_tools.packaging_approval.email_recipients import (
    PackagingEmailRecipientDirectoryConfig,
)


class _FakeSenderFactory:
    def __init__(self, modes: list[str] | None = None) -> None:
        self.modes = list(modes or [])
        self.calls: list[dict[str, object]] = []
        self.factory_calls = 0

    def __call__(self, _config: OutboundMailboxConfig) -> _FakeSender:
        self.factory_calls += 1
        return _FakeSender(self)


class _FakeSender:
    sender_user_id = 900
    sender_email = "packaging@example.test"

    def __init__(self, factory: _FakeSenderFactory) -> None:
        self.factory = factory

    def message_id_for(self, idempotency_key: str) -> str:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
        return f"<digest-{digest}@example.test>"

    def send_plaintext(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        idempotency_key: str,
        message_id: str | None = None,
        bcc: tuple[str, ...] = (),
    ) -> object:
        self.factory.calls.append(
            {
                "recipient": recipient,
                "subject": subject,
                "body": body,
                "idempotency_key": idempotency_key,
                "message_id": message_id,
                "bcc": tuple(bcc),
            }
        )
        mode = self.factory.modes.pop(0) if self.factory.modes else "sent"
        if mode == "unknown":
            raise MailboxSendUnknownError(
                message_id=str(message_id or ""),
                message="test result unknown",
            )
        if mode == "failed":
            raise MailboxConnectionError("test connection failure")
        if mode in {"partial", "partial_primary"}:
            accepted = tuple(bcc) if mode == "partial_primary" else (recipient,)
            refused = (recipient,) if mode == "partial_primary" else tuple(bcc)
            raise MailboxPartialSendError(
                message_id=str(message_id or ""),
                accepted_recipients=accepted,
                refused_recipients=refused,
            )
        if mode == "interrupt":
            raise KeyboardInterrupt("simulated worker termination")
        return object()


class _FakeDirectoryFactory:
    def __init__(self, recipients: dict[int, str]) -> None:
        self.recipients = dict(recipients)
        self.factory_calls = 0
        self.ready_calls = 0
        self.lookup_calls: list[int] = []

    def __call__(
        self,
        _config: PackagingEmailRecipientDirectoryConfig,
    ) -> _FakeDirectory:
        self.factory_calls += 1
        return _FakeDirectory(self)


class _FakeDirectory:
    def __init__(self, factory: _FakeDirectoryFactory) -> None:
        self.factory = factory

    def ensure_ready(self, *, strict_read_only: bool = False) -> None:
        del strict_read_only
        self.factory.ready_calls += 1

    def recipient_address(self, owner_user_id: int) -> str | None:
        user_id = int(owner_user_id)
        self.factory.lookup_calls.append(user_id)
        return self.factory.recipients.get(user_id)


class _FakeProjectStateFactory:
    def __init__(self, states: dict[int, dict[str, object]]) -> None:
        self.states = states
        self.paths: list[Path] = []
        self.ready_calls = 0
        self.project_id_calls: list[tuple[int, list[int]]] = []

    def __call__(self, path: Path) -> _FakeProjectStateFactory:
        self.paths.append(Path(path))
        return self

    def ensure_ready(self, *, strict_read_only: bool = False) -> None:
        del strict_read_only
        self.ready_calls += 1

    def project_states(
        self,
        recipient_user_id: int,
        project_ids: list[int],
    ) -> dict[int, dict[str, object]]:
        self.project_id_calls.append((int(recipient_user_id), list(project_ids)))
        return {project_id: self.states[project_id] for project_id in project_ids if project_id in self.states}


class PackagingEmailDigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="packaging-email-digest-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.timezone = ZoneInfo("Asia/Shanghai")

    def _config(
        self,
        name: str = "default",
        *,
        enabled: bool = True,
        grace_seconds: float = 300,
        max_attempts: int = 3,
    ) -> email_digests.PackagingEmailDigestConfig:
        state = self.root / name
        return email_digests.PackagingEmailDigestConfig(
            enabled=enabled,
            database_path=state / "email_hourly_digests.db",
            lock_path=state / "email_hourly_digests.lock",
            recipients=PackagingEmailRecipientDirectoryConfig(
                directory_path=state / "email_recipients.db",
                auth_db_path=state / "users.db",
            ),
            outbound=OutboundMailboxConfig(
                db_path=state / "mailbox.db",
                mailbox_enabled=True,
                credential_key="test-key-never-used",
                allowed_domains=("example.test",),
                imap_host="imap.example.test",
                imap_port=993,
                smtp_host="smtp.example.test",
                smtp_port=465,
                timeout_seconds=3,
                max_message_bytes=1024 * 1024,
                sender_user_id=900,
            ),
            close_grace_seconds=grace_seconds,
            max_attempts=max_attempts,
            max_digests_per_run=100,
        )

    @staticmethod
    def _make_clean_wal_database(path: Path) -> None:
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

    def _at(self, hour: int, minute: int = 0, second: int = 0) -> float:
        return datetime(2026, 8, 28, hour, minute, second, tzinfo=self.timezone).timestamp()

    def _event(
        self,
        key: str,
        *,
        user_id: int = 13,
        project_id: int = 7,
        event_type: str = "version_uploaded",
        occurred_at: float | None = None,
        requires_action: bool = True,
        title: str = "午餐包十件套包装",
        version_label: str = "V3",
        summary: str = "已上传新版",
        current_state: str = "等待审核",
    ) -> email_digests.PackagingEmailDigestEvent:
        return email_digests.PackagingEmailDigestEvent(
            source_event_key=key,
            recipient_user_id=user_id,
            recipient_name=f"审核人{user_id}",
            project_id=project_id,
            project_title=title,
            version_id=30 + project_id,
            version_label=version_label,
            event_type=event_type,
            actor_name="设计部",
            summary=summary,
            detail_url=f"https://portal.example.test/packaging/{project_id}",
            requires_action=requires_action,
            action_text=(f"请直接审核当前版本 {version_label}。" if requires_action else ""),
            current_state=current_state,
            occurred_at=occurred_at if occurred_at is not None else self._at(10, 10),
        )

    def _enqueue(
        self,
        config: email_digests.PackagingEmailDigestConfig,
        event: email_digests.PackagingEmailDigestEvent,
        *,
        now: float | None = None,
    ) -> email_digests.PackagingEmailDigestEnqueueResult:
        return email_digests.enqueue_packaging_email_digest_event(
            event,
            config=config,
            now=self._at(10, 10) if now is None else now,
        )

    @staticmethod
    def _rows(path: Path, table: str) -> list[dict[str, object]]:
        with sqlite3.connect(path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def test_disabled_enqueue_and_run_create_no_state_or_dependencies(self) -> None:
        config = self._config("disabled", enabled=False)
        enqueue = self._enqueue(config, self._event("source-1"))
        sender = _FakeSenderFactory()
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        run = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertFalse(enqueue.enabled)
        self.assertFalse(enqueue.accepted)
        self.assertFalse(run.enabled)
        self.assertEqual(sender.factory_calls, 0)
        self.assertEqual(directory.factory_calls, 0)
        self.assertFalse(config.database_path.exists())
        self.assertFalse(config.lock_path.exists())

    def test_readiness_check_while_disabled_creates_no_digest_state_or_lock(self) -> None:
        config = self._config("readiness", enabled=False)
        config.database_path.parent.mkdir(parents=True)
        directory_factory = _FakeDirectoryFactory({})
        sender_checks: list[OutboundMailboxConfig] = []

        result = email_digests.check_packaging_email_digest_readiness(
            config=config,
            recipient_directory_factory=directory_factory,
            sender_readiness_checker=lambda outbound: sender_checks.append(outbound),
        )

        self.assertFalse(result.enabled)
        self.assertTrue(result.ready)
        self.assertEqual(result.failed, 0)
        self.assertEqual(directory_factory.ready_calls, 1)
        self.assertEqual(sender_checks, [config.outbound])
        self.assertFalse(config.database_path.exists())
        self.assertFalse(config.lock_path.exists())
        self.assertEqual(list(config.database_path.parent.iterdir()), [])

    def test_readiness_check_keeps_existing_clean_wal_digest_sidecar_free(self) -> None:
        config = self._config("readiness-existing-wal", enabled=False)
        queued = self._enqueue(
            replace(config, enabled=True),
            self._event("readiness-existing-wal-event"),
        )
        self.assertTrue(queued.accepted)
        self._make_clean_wal_database(config.database_path)
        before = sorted(path.name for path in config.database_path.parent.iterdir())
        directory_factory = _FakeDirectoryFactory({})

        result = email_digests.check_packaging_email_digest_readiness(
            config=config,
            recipient_directory_factory=directory_factory,
            sender_readiness_checker=lambda _outbound: None,
        )

        after = sorted(path.name for path in config.database_path.parent.iterdir())
        self.assertTrue(result.ready)
        self.assertEqual(directory_factory.ready_calls, 1)
        self.assertEqual(before, [config.database_path.name])
        self.assertEqual(after, before)
        self.assertFalse(config.lock_path.exists())

    def test_project_state_reader_checks_current_recipient_scope_and_decision(self) -> None:
        database_path = self.root / "project-state" / "packaging_approval.db"
        database_path.parent.mkdir(parents=True)
        with sqlite3.connect(database_path) as connection:
            connection.executescript(
                """
                CREATE TABLE packaging_projects (
                    id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    archived_at REAL,
                    deleted_at REAL,
                    current_version_id INTEGER,
                    created_by_user_id INTEGER
                );
                CREATE TABLE packaging_versions (
                    id INTEGER PRIMARY KEY,
                    version_label TEXT NOT NULL,
                    uploaded_by_user_id INTEGER
                );
                CREATE TABLE packaging_participants (
                    project_id INTEGER NOT NULL,
                    role_key TEXT NOT NULL,
                    user_id INTEGER
                );
                CREATE TABLE packaging_decisions (
                    project_id INTEGER NOT NULL,
                    version_id INTEGER NOT NULL,
                    role_key TEXT NOT NULL,
                    decision TEXT NOT NULL
                );
                INSERT INTO packaging_projects (
                    id, title, status, archived_at, deleted_at,
                    current_version_id, created_by_user_id
                ) VALUES (7, '午餐包', 'reviewing', NULL, NULL, 31, 21);
                INSERT INTO packaging_versions (id, version_label, uploaded_by_user_id)
                VALUES (31, 'V2', 21);
                INSERT INTO packaging_participants (project_id, role_key, user_id)
                VALUES (7, 'quality', 13);
                """
            )

        reader = email_digests.PackagingProjectStateReader(database_path)
        reader.ensure_ready()
        pending = reader.project_states(13, [7])[7]

        self.assertTrue(pending["recipient_active"])
        self.assertTrue(pending["recipient_pending_review"])
        self.assertFalse(pending["recipient_is_design_owner"])
        self.assertEqual(pending["version_label"], "V2")

        with sqlite3.connect(database_path) as connection:
            connection.execute(
                """
                INSERT INTO packaging_decisions (project_id, version_id, role_key, decision)
                VALUES (7, 31, 'quality', 'approved')
                """
            )
        approved = reader.project_states(13, [7])[7]
        removed = reader.project_states(14, [7])[7]

        self.assertFalse(approved["recipient_pending_review"])
        self.assertFalse(removed["recipient_active"])

        self._make_clean_wal_database(database_path)
        before = sorted(path.name for path in database_path.parent.iterdir())
        reader.ensure_ready(strict_read_only=True)
        after = sorted(path.name for path in database_path.parent.iterdir())

        self.assertEqual(before, [database_path.name])
        self.assertEqual(after, before)

    def test_default_config_uses_new_hourly_flag_not_legacy_reminder_flag(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "true",
                "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "false",
            },
            clear=False,
        ):
            legacy_only = email_digests.default_packaging_email_digest_config()
        with patch.dict(
            "os.environ",
            {
                "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "false",
                "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "true",
            },
            clear=False,
        ):
            hourly_enabled = email_digests.default_packaging_email_digest_config()

        self.assertFalse(legacy_only.enabled)
        self.assertTrue(hourly_enabled.enabled)
        self.assertEqual(
            hourly_enabled.database_path.name,
            "email_hourly_digests.db",
        )

    def test_natural_shanghai_hour_waits_for_five_minute_grace(self) -> None:
        config = self._config("hour-boundary")
        queued = self._enqueue(config, self._event("source-1"), now=self._at(10, 59, 59))
        sender = _FakeSenderFactory()
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        too_early = email_digests.run_packaging_email_digests(
            now=self._at(11, 4, 59),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )
        due = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertTrue(queued.accepted)
        self.assertEqual(
            (queued.window_start, queued.window_end),
            (self._at(10), self._at(11)),
        )
        self.assertEqual(too_early.due_groups, 0)
        self.assertEqual(too_early.sent, 0)
        self.assertEqual(due.due_groups, 1)
        self.assertEqual(due.sent, 1)
        self.assertEqual(len(sender.calls), 1)

    def test_same_recipient_hour_is_one_email_grouped_by_project(self) -> None:
        config = self._config("grouping")
        self._enqueue(
            config,
            self._event(
                "source-1",
                occurred_at=self._at(10, 4),
                event_type="project_created",
                version_label="V1",
                summary="新建确认流程",
            ),
        )
        self._enqueue(
            config,
            self._event(
                "source-2",
                occurred_at=self._at(10, 49),
                version_label="V2",
                summary="已调整尺寸单位和警示语",
            ),
        )
        self._enqueue(
            config,
            self._event(
                "source-3",
                project_id=8,
                occurred_at=self._at(10, 50),
                event_type="archived",
                requires_action=False,
                title="午餐包彩盒",
                version_label="V4",
                summary="存档校样",
                current_state="已存档",
            ),
        )
        sender = _FakeSenderFactory()

        result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        self.assertEqual(result.sent, 1)
        self.assertEqual(len(sender.calls), 1)
        subject = str(sender.calls[0]["subject"])
        body = str(sender.calls[0]["body"])
        self.assertIn("2个稿件有更新，1项待处理｜10:00–10:59", subject)
        self.assertIn("10:00–10:59 共收到 3 条包装设计稿更新", body)
        self.assertIn("需要您处理（1）", body)
        self.assertIn("午餐包十件套包装｜V2", body)
        self.assertIn("合并后的待办：", body)
        self.assertIn("V1 已被 V2 替代，请直接审核当前版本 V2。", body)
        self.assertNotIn("请直接审核当前版本 V1。", body)
        self.assertIn("【仅供知悉】", body)
        self.assertIn("午餐包彩盒｜V4", body)
        self.assertIn("当前无需您处理。", body)
        self.assertIn("此邮件由阿拉秀工作台自动发送，请勿直接回复。", body)
        self.assertNotIn("阿拉秀工具站", body)

    def test_comment_and_reply_updates_collapse_to_count_and_latest_message(self) -> None:
        events: list[dict[str, object]] = []
        for index, (event_type, summary) in enumerate(
            (
                ("comment_added", "请检查正面警示语"),
                ("reply_added", "已按客户原稿复核"),
                ("comment_added", "请确认正面警示语与客户原稿是否一致。"),
            ),
            start=1,
        ):
            events.append(
                {
                    "id": index,
                    "recipient_name": "审核人13",
                    "project_id": 7,
                    "project_title": "Target 226336-006_01",
                    "version_label": "V2",
                    "event_type": event_type,
                    "actor_name": "质检",
                    "summary": summary,
                    "detail_url": "https://portal.example.test/packaging/7",
                    "requires_action": 1,
                    "action_text": "请查看最新留言并按需处理。",
                    "current_state": "内部审核中",
                    "occurred_at": self._at(10, 10 + index),
                }
            )

        _subject, body = email_digests.render_packaging_email_digest(
            recipient_user_id=13,
            window_start=self._at(10),
            window_end=self._at(11),
            events=events,
        )

        self.assertIn("更新：新增评论及回复 3 条", body)
        self.assertIn("最新留言：请确认正面警示语与客户原稿是否一致。", body)
        self.assertNotIn("已按客户原稿复核", body)

    def test_latest_terminal_update_clears_earlier_action_for_same_project(self) -> None:
        terminal_cases = (
            ("archived", "已存档"),
            ("completed", "内部完成"),
            ("deleted", "已删除"),
        )
        for event_type, current_state in terminal_cases:
            with self.subTest(event_type=event_type):
                events = [
                    {
                        "id": 1,
                        "recipient_name": "审核人13",
                        "project_id": 7,
                        "project_title": "午餐包十件套包装",
                        "version_label": "V2",
                        "event_type": "version_uploaded",
                        "actor_name": "设计部",
                        "summary": "上传新版",
                        "detail_url": "https://portal.example.test/packaging/7",
                        "requires_action": 1,
                        "action_text": "请直接审核当前版本 V2。",
                        "current_state": "内部审核中",
                        "occurred_at": self._at(10, 10),
                    },
                    {
                        "id": 2,
                        "recipient_name": "审核人13",
                        "project_id": 7,
                        "project_title": "午餐包十件套包装",
                        "version_label": "V2",
                        "event_type": event_type,
                        "actor_name": "设计部",
                        "summary": current_state,
                        "detail_url": "https://portal.example.test/packaging/7",
                        "requires_action": 0,
                        "action_text": "",
                        "current_state": current_state,
                        "occurred_at": self._at(10, 50),
                    },
                ]

                subject, body = email_digests.render_packaging_email_digest(
                    recipient_user_id=13,
                    window_start=self._at(10),
                    window_end=self._at(11),
                    events=events,
                )

                self.assertIn("当前无需处理", subject)
                self.assertNotIn("需要您处理", body)
                self.assertIn("【仅供知悉】", body)
                self.assertIn(f"当前状态：{current_state}", body)
                self.assertIn("当前无需您处理。", body)

    def test_withdrawn_change_request_clears_the_superseded_action(self) -> None:
        events = [
            {
                "id": 1,
                "recipient_name": "设计部",
                "project_id": 7,
                "project_title": "午餐包十件套包装",
                "version_label": "V2",
                "event_type": "changes_requested",
                "actor_name": "质检",
                "summary": "条码位置需要右移",
                "detail_url": "https://portal.example.test/packaging/7",
                "requires_action": 1,
                "action_text": "请查看修改要求并安排更新稿件。",
                "current_state": "需修改",
                "occurred_at": self._at(10, 10),
            },
            {
                "id": 2,
                "recipient_name": "设计部",
                "project_id": 7,
                "project_title": "午餐包十件套包装",
                "version_label": "V2",
                "event_type": "decision_withdrawn",
                "actor_name": "质检",
                "summary": "质检已撤回确认",
                "detail_url": "https://portal.example.test/packaging/7",
                "requires_action": 0,
                "action_text": "",
                "current_state": "内部审核中",
                "occurred_at": self._at(10, 30),
            },
        ]

        subject, body = email_digests.render_packaging_email_digest(
            recipient_user_id=13,
            window_start=self._at(10),
            window_end=self._at(11),
            events=events,
        )

        self.assertIn("当前无需处理", subject)
        self.assertNotIn("请查看修改要求并安排更新稿件", body)
        self.assertIn("当前无需您处理。", body)

    def test_send_time_project_state_overrides_stale_cross_hour_snapshot(self) -> None:
        config = replace(
            self._config("authoritative-current"),
            project_db_path=self.root / "authoritative-current" / "packaging_approval.db",
        )
        self._enqueue(
            config,
            self._event(
                "source-v1",
                occurred_at=self._at(10, 59),
                version_label="V1",
                current_state="内部审核中",
            ),
            now=self._at(10, 59),
        )
        provider = _FakeProjectStateFactory(
            {
                7: {
                    "project_id": 7,
                    "project_title": "午餐包十件套包装",
                    "status": "reviewing",
                    "archived_at": None,
                    "deleted_at": None,
                    "version_id": 99,
                    "version_label": "V2",
                    "current_state": "内部审核中",
                }
            }
        )
        sender = _FakeSenderFactory()

        result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
            project_state_provider_factory=provider,
        )

        self.assertEqual(result.sent, 1)
        body = str(sender.calls[0]["body"])
        self.assertIn("午餐包十件套包装｜V2", body)
        self.assertIn("V1 已被 V2 替代，请直接审核当前版本 V2。", body)
        self.assertNotIn("请直接审核当前版本 V1。", body)
        self.assertEqual(provider.ready_calls, 1)
        self.assertEqual(provider.project_id_calls, [(13, [7])])

    def test_send_time_archived_state_moves_stale_action_to_information(self) -> None:
        config = replace(
            self._config("authoritative-archived"),
            project_db_path=self.root / "authoritative-archived" / "packaging_approval.db",
        )
        self._enqueue(
            config,
            self._event("source-v1", occurred_at=self._at(10, 59), version_label="V1"),
            now=self._at(10, 59),
        )
        provider = _FakeProjectStateFactory(
            {
                7: {
                    "project_id": 7,
                    "project_title": "午餐包十件套包装",
                    "status": "reviewing",
                    "archived_at": self._at(11, 2),
                    "deleted_at": None,
                    "version_id": 99,
                    "version_label": "V2",
                    "current_state": "已存档",
                }
            }
        )
        sender = _FakeSenderFactory()

        result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
            project_state_provider_factory=provider,
        )

        self.assertEqual(result.sent, 1)
        subject = str(sender.calls[0]["subject"])
        body = str(sender.calls[0]["body"])
        self.assertIn("当前无需处理", subject)
        self.assertIn("午餐包十件套包装｜V2", body)
        self.assertIn("当前状态：已存档", body)
        self.assertIn("当前无需您处理。", body)
        self.assertNotIn("需要您处理", body)

    def test_removed_recipient_is_skipped_before_smtp(self) -> None:
        config = replace(
            self._config("recipient-removed"),
            project_db_path=self.root / "recipient-removed" / "packaging_approval.db",
        )
        self._enqueue(config, self._event("source-v1"))
        provider = _FakeProjectStateFactory(
            {
                7: {
                    "project_id": 7,
                    "status": "reviewing",
                    "recipient_active": False,
                }
            }
        )
        sender = _FakeSenderFactory()

        result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
            project_state_provider_factory=provider,
        )

        self.assertEqual(result.skipped, 1)
        self.assertEqual(result.sent, 0)
        self.assertEqual(sender.calls, [])
        digests = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual(digests[0]["status"], "skipped")
        self.assertEqual(digests[0]["error_code"], "recipient_no_longer_active")

    def test_already_decided_recipient_gets_information_not_stale_review_action(self) -> None:
        config = replace(
            self._config("recipient-decided"),
            project_db_path=self.root / "recipient-decided" / "packaging_approval.db",
        )
        self._enqueue(config, self._event("source-v1"))
        provider = _FakeProjectStateFactory(
            {
                7: {
                    "project_id": 7,
                    "project_title": "午餐包十件套包装",
                    "status": "reviewing",
                    "archived_at": None,
                    "deleted_at": None,
                    "version_id": 37,
                    "version_label": "V3",
                    "current_state": "内部审核中",
                    "recipient_active": True,
                    "recipient_is_design_owner": False,
                    "recipient_pending_review": False,
                }
            }
        )
        sender = _FakeSenderFactory()

        result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
            project_state_provider_factory=provider,
        )

        self.assertEqual(result.sent, 1)
        self.assertIn("当前无需处理", str(sender.calls[0]["subject"]))
        self.assertIn("当前无需您处理。", str(sender.calls[0]["body"]))
        self.assertNotIn("请直接审核", str(sender.calls[0]["body"]))

    def test_same_event_is_idempotent_per_user_but_fans_out_to_two_users(self) -> None:
        config = self._config("dedupe")
        first = self._enqueue(config, self._event("source-1", user_id=13))
        duplicate = self._enqueue(config, self._event("source-1", user_id=13))
        other_user = self._enqueue(config, self._event("source-1", user_id=14))

        self.assertTrue(first.accepted)
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(duplicate.event_id, first.event_id)
        self.assertTrue(other_user.accepted)
        events = self._rows(config.database_path, "packaging_email_digest_events")
        self.assertEqual([row["recipient_user_id"] for row in events], [13, 14])

        sender = _FakeSenderFactory()
        result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test", 14: "reviewer14@example.test"}
            ),
        )
        self.assertEqual(result.sent, 2)
        self.assertEqual(len(sender.calls), 2)

    def test_bulk_notification_adapter_snapshots_user_ids_and_variant(self) -> None:
        config = self._config("bulk")
        contacts = [
            {"user_id": 13, "display_name": "王未"},
            {"user_id": 13, "display_name": "王未重复"},
            {"user_id": 14, "display_name": "小白"},
            {"user_id": None, "display_name": "无账号"},
        ]
        kwargs = {
            "event_key": "decision_updated",
            "project": {"id": 7, "title": "Target 226336-006_01"},
            "version": {"id": 11, "version_label": "V2"},
            "actor": {"display_name": "质检"},
            "detail_url": "https://portal.example.test/packaging/7",
            "note": "条码位置需要右移",
            "extra_fields": [("确认结果", "需修改"), ("审核状态", "待设计更新")],
            "contacts": contacts,
            "notification_variant": "changes_requested",
            "source_event_key": "decision:77",
            "occurred_at": self._at(10, 20),
            "config": config,
            "now": self._at(10, 20),
        }
        first = email_digests.enqueue_packaging_email_digest_notification(**kwargs)
        second = email_digests.enqueue_packaging_email_digest_notification(**kwargs)

        self.assertEqual(first.queued_recipient_count, 2)
        self.assertEqual(first.skipped_recipient_count, 2)
        self.assertEqual(first.failed_recipient_count, 0)
        self.assertEqual(second.duplicate_recipient_count, 2)
        events = self._rows(config.database_path, "packaging_email_digest_events")
        self.assertEqual({row["event_type"] for row in events}, {"changes_requested"})
        self.assertEqual({row["recipient_user_id"] for row in events}, {13, 14})
        self.assertTrue(all(row["requires_action"] == 1 for row in events))
        self.assertTrue(all("确认结果：需修改" in str(row["summary"]) for row in events))
        self.assertTrue(all(row["current_state"] == "待设计更新" for row in events))

    def test_bulk_adapter_requires_stable_source_event_key(self) -> None:
        result = email_digests.enqueue_packaging_email_digest_notification(
            event_key="version_uploaded",
            project={"id": 7, "title": "测试稿件"},
            version={"id": 11, "version_label": "V2"},
            actor="设计部",
            detail_url="https://portal.example.test/packaging/7",
            note="上传新版",
            extra_fields=[],
            contacts=[{"user_id": 13, "display_name": "审核人"}],
            config=self._config("missing-source"),
            now=self._at(10, 10),
        )

        self.assertEqual(result.error_code, "invalid_notification")
        self.assertEqual(result.queued_recipient_count, 0)

    def test_event_text_removes_bidi_controls_and_links_require_https(self) -> None:
        config = self._config("safe-text")
        safe = self._enqueue(
            config,
            replace(
                self._event("safe-1"),
                summary="正常\u202e伪装\n下一行",
            ),
        )
        unsafe = self._enqueue(
            config,
            replace(
                self._event("unsafe-1"),
                detail_url="http://portal.example.test/packaging/7",
            ),
        )

        self.assertTrue(safe.accepted)
        self.assertEqual(unsafe.error_code, "invalid_event")
        events = self._rows(config.database_path, "packaging_email_digest_events")
        self.assertEqual(events[0]["summary"], "正常伪装 下一行")

    def test_bulk_adapter_rolls_back_every_recipient_if_one_insert_fails(self) -> None:
        config = self._config("bulk-atomic")
        original_insert = email_digests._insert_event_in_transaction
        insert_calls = 0

        def fail_second_insert(*args: object, **kwargs: object):
            nonlocal insert_calls
            insert_calls += 1
            if insert_calls == 2:
                raise sqlite3.OperationalError("simulated second recipient failure")
            return original_insert(*args, **kwargs)

        with patch.object(
            email_digests,
            "_insert_event_in_transaction",
            side_effect=fail_second_insert,
        ):
            result = email_digests.enqueue_packaging_email_digest_notification(
                event_key="version_uploaded",
                project={"id": 7, "title": "测试稿件"},
                version={"id": 11, "version_label": "V2"},
                actor="设计部",
                detail_url="https://portal.example.test/packaging/7",
                note="上传新版",
                extra_fields=[],
                contacts=[
                    {"user_id": 13, "display_name": "审核人甲"},
                    {"user_id": 14, "display_name": "审核人乙"},
                ],
                source_event_key="packaging-version:11:version_uploaded",
                config=config,
                now=self._at(10, 10),
            )

        self.assertEqual(result.queued_recipient_count, 0)
        self.assertEqual(result.failed_recipient_count, 2)
        self.assertEqual(result.error_code, "digest_enqueue_failed")
        self.assertEqual(
            self._rows(config.database_path, "packaging_email_digest_events"),
            [],
        )

    def test_retained_dingtalk_variants_are_rejected_by_email_adapter(self) -> None:
        config = self._config("retained")
        common = {
            "project": {"id": 7, "title": "测试稿件"},
            "version": {"id": 11, "version_label": "V1"},
            "actor": "审核人",
            "detail_url": "https://portal.example.test/packaging/7",
            "note": "",
            "extra_fields": [],
            "contacts": [{"user_id": 13, "display_name": "审核人"}],
            "config": config,
            "now": self._at(10, 10),
        }
        all_approved = email_digests.enqueue_packaging_email_digest_notification(
            event_key="decision_updated",
            notification_variant="all_approved",
            **common,
        )
        participants = email_digests.enqueue_packaging_email_digest_notification(
            event_key="participants_updated",
            **common,
        )
        reminder = email_digests.enqueue_packaging_email_digest_notification(
            event_key="reviewer_daily_reminder",
            **common,
        )

        for outcome in (all_approved, participants, reminder):
            self.assertEqual(outcome.queued_recipient_count, 0)
            self.assertEqual(outcome.error_code, "event_not_routed_to_email")
        self.assertFalse(config.database_path.exists())

    def test_missing_directory_address_is_terminal_skip_without_fallback(self) -> None:
        config = self._config("missing-recipient")
        self._enqueue(config, self._event("source-1", user_id=13))
        self._enqueue(config, self._event("source-2", user_id=14))
        sender = _FakeSenderFactory()

        result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        self.assertEqual(result.sent, 1)
        self.assertEqual(result.skipped, 1)
        self.assertEqual([call["recipient"] for call in sender.calls], ["reviewer13@example.test"])
        digests = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual({row["status"] for row in digests}, {"sent", "skipped"})
        self.assertEqual(
            [row["error_code"] for row in digests if row["status"] == "skipped"],
            ["recipient_not_available"],
        )

    def test_unknown_send_is_persisted_and_never_retried(self) -> None:
        config = self._config("unknown")
        self._enqueue(config, self._event("source-1"))
        sender = _FakeSenderFactory(["unknown", "sent"])
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        first = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )
        second = email_digests.run_packaging_email_digests(
            now=self._at(11, 10),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertEqual(first.uncertain, 1)
        self.assertEqual(first.unresolved_unknown, 1)
        self.assertEqual(first.sent, 0)
        self.assertEqual(second.due_groups, 0)
        self.assertEqual(second.sent, 0)
        self.assertEqual(second.unresolved_unknown, 1)
        self.assertEqual(second.error_code, "unresolved_send_unknown")
        self.assertEqual(len(sender.calls), 1)
        digests = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual(digests[0]["status"], "send_unknown")

    def test_partial_primary_delivery_is_auditable_and_not_automatically_retried(self) -> None:
        config = self._config("partial-primary")
        self._enqueue(config, self._event("source-1"))
        sender = _FakeSenderFactory(["partial_primary", "sent"])
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        first = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )
        second = email_digests.run_packaging_email_digests(
            now=self._at(11, 10),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertEqual(first.uncertain, 1)
        self.assertEqual(first.error_code, "smtp_partial_primary_refused")
        self.assertEqual(second.due_groups, 0)
        self.assertEqual(len(sender.calls), 1)
        digests = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual(digests[0]["status"], "send_unknown")
        self.assertEqual(digests[0]["error_code"], "smtp_partial_primary_refused")

    def test_every_digest_uses_fixed_hidden_backup_unless_recipient_is_jack(self) -> None:
        regular_config = self._config("backup-regular")
        self._enqueue(regular_config, self._event("regular-source"))
        regular_sender = _FakeSenderFactory()
        regular_result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=regular_config,
            sender_factory=regular_sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "reviewer13@example.test"}
            ),
        )

        jack_config = self._config("backup-jack")
        self._enqueue(jack_config, self._event("jack-source"))
        jack_sender = _FakeSenderFactory()
        jack_result = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=jack_config,
            sender_factory=jack_sender,
            recipient_directory_factory=_FakeDirectoryFactory(
                {13: "IT@orientgrow.com"}
            ),
        )

        self.assertEqual(regular_result.sent, 1)
        self.assertEqual(
            regular_sender.calls[0]["bcc"],
            (email_digests.PACKAGING_EMAIL_DIGEST_BACKUP_ADDRESS,),
        )
        self.assertEqual(jack_result.sent, 1)
        self.assertEqual(jack_sender.calls[0]["bcc"], ())

    def test_partial_backup_delivery_is_unknown_and_not_automatically_retried(self) -> None:
        config = self._config("partial-backup")
        self._enqueue(config, self._event("source-1"))
        sender = _FakeSenderFactory(["partial", "sent"])
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        first = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )
        second = email_digests.run_packaging_email_digests(
            now=self._at(11, 10),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertEqual(first.uncertain, 1)
        self.assertEqual(first.sent, 0)
        self.assertEqual(first.error_code, "smtp_partial_backup_refused")
        self.assertEqual(second.due_groups, 0)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(
            sender.calls[0]["bcc"],
            (email_digests.PACKAGING_EMAIL_DIGEST_BACKUP_ADDRESS,),
        )
        digests = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual(digests[0]["status"], "send_unknown")
        self.assertEqual(digests[0]["error_code"], "smtp_partial_backup_refused")

    def test_known_failure_retries_same_message_snapshot_then_succeeds(self) -> None:
        config = self._config("retry")
        self._enqueue(config, self._event("source-1"))
        sender = _FakeSenderFactory(["failed", "sent"])
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        first = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )
        second = email_digests.run_packaging_email_digests(
            now=self._at(11, 10),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertEqual(first.failed, 1)
        self.assertEqual(second.retried, 1)
        self.assertEqual(second.sent, 1)
        self.assertEqual(len(sender.calls), 2)
        for key in ("recipient", "subject", "body", "idempotency_key", "message_id", "bcc"):
            self.assertEqual(sender.calls[0][key], sender.calls[1][key])
        digests = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual(digests[0]["status"], "sent")
        self.assertEqual(digests[0]["attempt_count"], 2)

    def test_known_failure_retry_renders_latest_authoritative_state(self) -> None:
        config = replace(
            self._config("retry-current"),
            project_db_path=self.root / "retry-current" / "packaging_approval.db",
        )
        event = replace(
            self._event(
                "change-1",
                event_type="changes_requested",
                version_label="V1",
                current_state="需修改",
                summary="条码位置需要右移",
            ),
            action_text="请查看修改要求并安排更新稿件。",
        )
        self._enqueue(config, event)
        provider = _FakeProjectStateFactory(
            {
                7: {
                    "project_id": 7,
                    "project_title": "午餐包十件套包装",
                    "status": "needs_revision",
                    "archived_at": None,
                    "deleted_at": None,
                    "version_id": 31,
                    "version_label": "V1",
                    "current_state": "需修改",
                    "recipient_active": True,
                    "recipient_is_design_owner": True,
                    "recipient_pending_review": False,
                }
            }
        )
        sender = _FakeSenderFactory(["failed", "sent"])
        directory = _FakeDirectoryFactory({13: "designer@example.test"})

        first = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
            project_state_provider_factory=provider,
        )
        provider.states[7].update(
            {
                "status": "reviewing",
                "version_id": 32,
                "version_label": "V2",
                "current_state": "内部审核中",
            }
        )
        second = email_digests.run_packaging_email_digests(
            now=self._at(11, 10),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
            project_state_provider_factory=provider,
        )

        self.assertEqual(first.failed, 1)
        self.assertEqual(second.sent, 1)
        self.assertIn("需要您处理", str(sender.calls[0]["body"]))
        self.assertIn("午餐包十件套包装｜V2", str(sender.calls[1]["body"]))
        self.assertIn("当前无需您处理", str(sender.calls[1]["body"]))
        self.assertNotIn("安排更新稿件", str(sender.calls[1]["body"]))
        self.assertEqual(sender.calls[0]["idempotency_key"], sender.calls[1]["idempotency_key"])
        self.assertEqual(sender.calls[0]["message_id"], sender.calls[1]["message_id"])

    def test_exhausted_failure_remains_visible_on_later_runs(self) -> None:
        config = self._config("retry-exhausted", max_attempts=1)
        self._enqueue(config, self._event("source-1"))
        sender = _FakeSenderFactory(["failed", "sent"])
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        first = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )
        second = email_digests.run_packaging_email_digests(
            now=self._at(11, 10),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertEqual(first.failed, 1)
        self.assertEqual(first.exhausted_failures, 1)
        self.assertEqual(second.due_groups, 0)
        self.assertEqual(second.exhausted_failures, 1)
        self.assertEqual(second.error_code, "digest_retries_exhausted")
        self.assertEqual(len(sender.calls), 1)

    def test_interrupted_presend_claim_recovers_unknown_without_resend(self) -> None:
        config = self._config("interrupted")
        self._enqueue(config, self._event("source-1"))
        sender = _FakeSenderFactory(["interrupt", "sent"])
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})

        with self.assertRaises(KeyboardInterrupt):
            email_digests.run_packaging_email_digests(
                now=self._at(11, 5),
                config=config,
                sender_factory=sender,
                recipient_directory_factory=directory,
            )
        after_interrupt = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual(after_interrupt[0]["status"], "sending")

        recovered = email_digests.run_packaging_email_digests(
            now=self._at(11, 10),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertEqual(recovered.recovered_unknown, 1)
        self.assertEqual(recovered.uncertain, 1)
        self.assertEqual(recovered.sent, 0)
        self.assertEqual(len(sender.calls), 1)
        digests = self._rows(config.database_path, "packaging_email_digests")
        self.assertEqual(digests[0]["status"], "send_unknown")
        self.assertEqual(digests[0]["error_code"], "worker_interrupted")

    def test_delayed_enqueue_uses_enqueue_hour_not_stale_occurrence_hour(self) -> None:
        config = self._config("delayed")
        outcome = self._enqueue(
            config,
            self._event("source-1", occurred_at=self._at(9, 30)),
            now=self._at(10, 10),
        )

        self.assertEqual((outcome.window_start, outcome.window_end), (self._at(10), self._at(11)))
        rows = self._rows(config.database_path, "packaging_email_digest_events")
        self.assertEqual(rows[0]["occurred_at"], self._at(9, 30))
        self.assertEqual(rows[0]["window_start"], self._at(10))

    def test_late_event_after_claim_rolls_into_next_open_hour(self) -> None:
        config = self._config("late-after-claim")
        self._enqueue(
            config,
            self._event("source-first", occurred_at=self._at(10, 10)),
            now=self._at(10, 10),
        )
        sender = _FakeSenderFactory()
        directory = _FakeDirectoryFactory({13: "reviewer13@example.test"})
        first_run = email_digests.run_packaging_email_digests(
            now=self._at(11, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        late = self._enqueue(
            config,
            self._event("source-late", occurred_at=self._at(10, 50)),
            now=self._at(10, 50),
        )
        second_run = email_digests.run_packaging_email_digests(
            now=self._at(12, 5),
            config=config,
            sender_factory=sender,
            recipient_directory_factory=directory,
        )

        self.assertEqual(first_run.sent, 1)
        self.assertTrue(late.accepted)
        self.assertEqual((late.window_start, late.window_end), (self._at(11), self._at(12)))
        self.assertEqual(second_run.sent, 1)
        self.assertEqual(len(sender.calls), 2)


if __name__ == "__main__":
    unittest.main()
