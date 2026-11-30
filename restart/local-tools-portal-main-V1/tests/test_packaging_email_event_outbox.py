from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from packaging_approval_store import (
    add_comment,
    add_version,
    create_project,
    ensure_store,
    set_packaging_email_event_outbox_delivery_enabled,
    set_project_participants,
    soft_delete_project,
)
from portal_tools.mailbox.outbound import OutboundMailboxConfig
from portal_tools.packaging_approval.email_digests import (
    PackagingEmailDigestConfig,
    PackagingEmailDigestEnqueueResult,
)
from portal_tools.packaging_approval.email_event_outbox import (
    PackagingEmailEventOutboxConfig,
    check_packaging_email_event_outbox_readiness,
    replay_packaging_email_event_outbox,
)
from portal_tools.packaging_approval.email_recipients import (
    PackagingEmailRecipientDirectoryConfig,
)


class PackagingEmailEventOutboxTests(unittest.TestCase):
    """Business-DB durability tests for direct comment/reply/delete email events.

    The digest queue deliberately lives in a different SQLite database.  These
    tests lock down the small bridge between the two databases: business writes
    first record an immutable intent locally, and the independent worker can
    retry that intent without expanding its recipient scope or duplicating a
    downstream digest event.
    """

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="packaging-email-event-outbox-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.db_path = self.root / "packaging_approval.db"
        ensure_store(self.db_path)

        self.project = create_project(
            self.db_path,
            title="Target 226336-006_01",
            keycode="226336-006",
            customer="Target",
            created_by_user_id=700,
        )
        self.version = add_version(
            self.db_path,
            project_id=int(self.project["id"]),
            version_label="V2",
            original_name="target-v2.pdf",
            stored_relpath="target/v2.pdf",
            uploaded_by_user_id=701,
        )
        self._set_initial_participants()
        self.digest_config = PackagingEmailDigestConfig(
            enabled=True,
            database_path=self.root / "digest" / "email_hourly_digests.db",
            lock_path=self.root / "digest" / "email_hourly_digests.lock",
            recipients=PackagingEmailRecipientDirectoryConfig(
                directory_path=self.root / "digest" / "email_recipients.db",
                auth_db_path=self.root / "auth" / "users.db",
            ),
            outbound=OutboundMailboxConfig(
                db_path=self.root / "mailbox" / "mailbox.db",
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
            project_db_path=self.db_path,
        )
        self.config = PackagingEmailEventOutboxConfig(
            enabled=True,
            project_db_path=self.db_path,
            digest_config=self.digest_config,
            public_base_url="https://portal.example.test",
        )

    def _set_initial_participants(self) -> None:
        set_project_participants(
            self.db_path,
            project_id=int(self.project["id"]),
            participants=[
                {
                    "role_key": "qa",
                    "user_id": 702,
                    "username": "qa_702",
                    "display_name": "质检甲",
                },
                {
                    "role_key": "procurement",
                    "user_id": 703,
                    "username": "procurement_703",
                    "display_name": "采购乙",
                },
            ],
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

    def _enable_business_outbox(self) -> None:
        set_packaging_email_event_outbox_delivery_enabled(self.db_path, enabled=True)

    def _add_comment(self, *, parent_comment_id: int | None = None) -> dict[str, object]:
        return add_comment(
            self.db_path,
            project_id=int(self.project["id"]),
            version_id=int(self.version["id"]),
            parent_comment_id=parent_comment_id,
            role_key="qa",
            comment_text="请确认正面警示语与客户原稿是否一致。",
            marker_x=25,
            marker_y=40,
            created_by_user_id=702,
            created_by_name="质检甲",
        )

    def _outbox_rows(self) -> list[dict[str, object]]:
        with sqlite3.connect(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM packaging_email_event_outbox ORDER BY id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def _recipient_rows(self, outbox_id: int) -> list[dict[str, object]]:
        with sqlite3.connect(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT recipient_user_id, recipient_name
                FROM packaging_email_event_outbox_recipients
                WHERE outbox_id = ?
                ORDER BY recipient_user_id ASC
                """,
                (int(outbox_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def _outbox_row_for_comment(self, comment_id: int) -> dict[str, object]:
        for row in self._outbox_rows():
            if int(row["comment_id"] or 0) == int(comment_id):
                return row
        self.fail(f"missing outbox row for comment {comment_id}")

    @staticmethod
    def _accepted(event_id: int) -> PackagingEmailDigestEnqueueResult:
        return PackagingEmailDigestEnqueueResult(
            enabled=True,
            accepted=True,
            event_id=event_id,
        )

    @staticmethod
    def _duplicate(event_id: int) -> PackagingEmailDigestEnqueueResult:
        return PackagingEmailDigestEnqueueResult(
            enabled=True,
            duplicate=True,
            event_id=event_id,
        )

    @staticmethod
    def _failed() -> PackagingEmailDigestEnqueueResult:
        return PackagingEmailDigestEnqueueResult(
            enabled=True,
            error_code="digest_enqueue_failed",
        )

    def test_disabled_business_outbox_does_not_record_pre_enable_activity(self) -> None:
        comment = self._add_comment()
        deleted = soft_delete_project(self.db_path, project_id=int(self.project["id"]))

        self.assertTrue(comment["id"])
        self.assertIsNotNone(deleted["deleted_at"])
        self.assertEqual(self._outbox_rows(), [])

    def test_readiness_requires_an_explicit_business_delivery_switch(self) -> None:
        before = check_packaging_email_event_outbox_readiness(config=self.config)
        self.assertTrue(before.enabled)
        self.assertFalse(before.ready)

        self._enable_business_outbox()
        after = check_packaging_email_event_outbox_readiness(config=self.config)

        self.assertTrue(after.enabled)
        self.assertTrue(after.ready)

    def test_readiness_check_does_not_create_wal_sidecars(self) -> None:
        self._enable_business_outbox()
        self._make_clean_wal_database(self.db_path)
        before = sorted(path.name for path in self.root.iterdir())

        result = check_packaging_email_event_outbox_readiness(config=self.config)

        after = sorted(path.name for path in self.root.iterdir())
        self.assertTrue(result.ready)
        self.assertEqual(before, [self.db_path.name])
        self.assertEqual(after, before)

    def test_replay_uses_live_wal_while_strict_check_refuses_it(self) -> None:
        """The timer must not inherit ``--check``'s immutable-WAL policy."""

        self._enable_business_outbox()
        comment = self._add_comment()
        anchor = sqlite3.connect(self.db_path)
        try:
            anchor.execute("PRAGMA journal_mode = WAL").fetchone()
            anchor.execute(
                "UPDATE packaging_projects SET updated_at = ? WHERE id = ?",
                (time.time(), int(self.project["id"])),
            )
            anchor.commit()
            self.assertTrue(Path(f"{self.db_path}-wal").exists())

            strict_result = check_packaging_email_event_outbox_readiness(config=self.config)
            self.assertFalse(strict_result.ready)
            self.assertEqual(strict_result.error_code, "event_outbox_database_strict_read_failed")

            result = replay_packaging_email_event_outbox(
                config=self.config,
                now=time.time(),
                enqueue_event=lambda _event, *, config, now: self._accepted(2001),
            )
        finally:
            anchor.close()

        self.assertTrue(result.ready)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.materialized, 1)
        self.assertEqual(self._outbox_row_for_comment(int(comment["id"]))["status"], "materialized")

    def test_comment_reply_and_delete_write_immutable_intents_and_recipient_snapshots(self) -> None:
        self._enable_business_outbox()
        comment = self._add_comment()
        reply = self._add_comment(parent_comment_id=int(comment["id"]))
        deleted = soft_delete_project(self.db_path, project_id=int(self.project["id"]))

        rows = self._outbox_rows()
        self.assertEqual(len(rows), 3)
        comment_row = self._outbox_row_for_comment(int(comment["id"]))
        reply_row = self._outbox_row_for_comment(int(reply["id"]))
        delete_row = next(row for row in rows if row["event_key"] == "deleted")

        self.assertEqual(comment_row["source_event_key"], f"packaging-comment:{comment['id']}:comment_added")
        self.assertEqual(comment_row["event_key"], "comment_added")
        self.assertEqual(comment_row["notification_variant"], "")
        self.assertEqual(reply_row["source_event_key"], f"packaging-comment:{reply['id']}:reply_added")
        self.assertEqual(reply_row["event_key"], "comment_added")
        self.assertEqual(reply_row["notification_variant"], "reply_added")
        self.assertEqual(
            delete_row["source_event_key"],
            f"packaging-project:{self.project['id']}:deleted:{float(deleted['deleted_at']):.6f}",
        )
        self.assertEqual(delete_row["status"], "pending")

        expected_comment_recipients = {
            (700, ""),
            (701, ""),
            (702, "质检甲"),
            (703, "采购乙"),
        }
        comment_recipients = {
            (int(row["recipient_user_id"]), str(row["recipient_name"]))
            for row in self._recipient_rows(int(comment_row["id"]))
        }
        reply_recipients = {
            (int(row["recipient_user_id"]), str(row["recipient_name"]))
            for row in self._recipient_rows(int(reply_row["id"]))
        }
        delete_recipients = {
            (int(row["recipient_user_id"]), str(row["recipient_name"]))
            for row in self._recipient_rows(int(delete_row["id"]))
        }
        self.assertEqual(comment_recipients, expected_comment_recipients)
        self.assertEqual(reply_recipients, expected_comment_recipients)
        self.assertEqual(delete_recipients, expected_comment_recipients - {(701, "")})

    def test_snapshot_omits_nonpositive_participant_ids(self) -> None:
        self._enable_business_outbox()
        set_project_participants(
            self.db_path,
            project_id=int(self.project["id"]),
            participants=[
                {
                    "role_key": "invalid",
                    "user_id": 0,
                    "username": "placeholder",
                    "display_name": "占位账号",
                },
                {
                    "role_key": "qa",
                    "user_id": 702,
                    "username": "qa_702",
                    "display_name": "质检甲",
                },
            ],
        )

        comment = self._add_comment()
        row = self._outbox_row_for_comment(int(comment["id"]))
        recipient_ids = {
            int(recipient["recipient_user_id"])
            for recipient in self._recipient_rows(int(row["id"]))
        }

        self.assertEqual(recipient_ids, {700, 701, 702})
        self.assertNotIn(0, recipient_ids)

    def test_repeated_project_delete_records_one_durable_intent(self) -> None:
        self._enable_business_outbox()
        deleted = soft_delete_project(self.db_path, project_id=int(self.project["id"]))

        with self.assertRaisesRegex(ValueError, "已删除"):
            soft_delete_project(self.db_path, project_id=int(self.project["id"]))

        rows = [row for row in self._outbox_rows() if row["event_key"] == "deleted"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["source_event_key"],
            f"packaging-project:{self.project['id']}:deleted:{float(deleted['deleted_at']):.6f}",
        )

    def test_concurrent_project_delete_records_one_durable_intent(self) -> None:
        self._enable_business_outbox()
        gate = threading.Barrier(2)

        def delete_once() -> tuple[str, object]:
            gate.wait(timeout=5)
            try:
                return (
                    "deleted",
                    soft_delete_project(self.db_path, project_id=int(self.project["id"])),
                )
            except ValueError as exc:
                return ("rejected", str(exc))

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _index: delete_once(), range(2)))

        self.assertEqual([status for status, _value in results].count("deleted"), 1)
        self.assertEqual([status for status, _value in results].count("rejected"), 1)
        self.assertIn("已删除", str(next(value for status, value in results if status == "rejected")))
        self.assertEqual(
            len([row for row in self._outbox_rows() if row["event_key"] == "deleted"]),
            1,
        )

    def test_replay_uses_the_stored_recipient_snapshot_then_marks_intent_materialized(self) -> None:
        self._enable_business_outbox()
        comment = self._add_comment()
        outbox_row = self._outbox_row_for_comment(int(comment["id"]))

        # A later reviewer edit must not expand or replace the event's original
        # recipient set while the worker is recovering a pending write.
        set_project_participants(
            self.db_path,
            project_id=int(self.project["id"]),
            participants=[
                {
                    "role_key": "qa",
                    "user_id": 799,
                    "username": "later_799",
                    "display_name": "后补审核人",
                }
            ],
        )
        calls: list[tuple[str, int, str]] = []

        def enqueue_event(event: object, *, config: object, now: float) -> PackagingEmailDigestEnqueueResult:
            self.assertIs(config, self.digest_config)
            calls.append(
                (
                    str(getattr(event, "source_event_key")),
                    int(getattr(event, "recipient_user_id")),
                    str(getattr(event, "recipient_name")),
                )
            )
            return self._accepted(1000 + len(calls))

        result = replay_packaging_email_event_outbox(
            config=self.config,
            now=time.time(),
            enqueue_event=enqueue_event,
        )

        self.assertTrue(result.enabled)
        self.assertEqual(result.materialized, 1)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.pending, 0)
        self.assertEqual({user_id for _key, user_id, _name in calls}, {700, 701, 702, 703})
        self.assertNotIn(799, {user_id for _key, user_id, _name in calls})
        self.assertEqual({key for key, _user_id, _name in calls}, {str(outbox_row["source_event_key"])})
        self.assertEqual(self._outbox_row_for_comment(int(comment["id"]))["status"], "materialized")

    def test_replay_failure_keeps_intent_pending_for_later_recovery(self) -> None:
        self._enable_business_outbox()
        comment = self._add_comment()

        result = replay_packaging_email_event_outbox(
            config=self.config,
            now=time.time(),
            enqueue_event=lambda _event, *, config, now: self._failed(),
        )
        row = self._outbox_row_for_comment(int(comment["id"]))

        self.assertTrue(result.enabled)
        self.assertEqual(result.materialized, 0)
        self.assertEqual(result.failed, 1)
        self.assertEqual(result.pending, 1)
        self.assertEqual(row["status"], "pending")
        self.assertGreaterEqual(int(row["attempt_count"]), 1)
        self.assertIn("digest_enqueue_failed", str(row["last_error"]))

    def test_reclaim_after_post_enqueue_crash_uses_duplicate_as_the_materialization_ack(self) -> None:
        self._enable_business_outbox()
        comment = self._add_comment()
        row = self._outbox_row_for_comment(int(comment["id"]))
        recipients = self._recipient_rows(int(row["id"]))

        # This is the only ambiguous crash window: the digest DB has accepted
        # every recipient-specific event, but the process died before it could
        # mark the business intent materialized.  Model it directly as a stale
        # claim, then require recovery to accept only downstream duplicates.
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """
                UPDATE packaging_email_event_outbox
                SET status = 'materializing', claim_token = 'crashed-worker', claimed_at = ?
                WHERE id = ?
                """,
                (0.0, int(row["id"])),
            )
            connection.commit()

        existing_digest_keys = {
            (str(row["source_event_key"]), int(recipient["recipient_user_id"]))
            for recipient in recipients
        }
        accepted: list[tuple[str, int]] = []
        duplicates: list[tuple[str, int]] = []

        def enqueue_event(event: object, *, config: object, now: float) -> PackagingEmailDigestEnqueueResult:
            key = (str(getattr(event, "source_event_key")), int(getattr(event, "recipient_user_id")))
            if key in existing_digest_keys:
                duplicates.append(key)
                return self._duplicate(2000 + len(duplicates))
            accepted.append(key)
            return self._accepted(3000 + len(accepted))

        result = replay_packaging_email_event_outbox(
            config=self.config,
            now=time.time() + 3600,
            enqueue_event=enqueue_event,
        )

        self.assertTrue(result.enabled)
        self.assertEqual(result.materialized, 1)
        self.assertEqual(result.duplicate, len(existing_digest_keys))
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.pending, 0)
        self.assertEqual(set(duplicates), existing_digest_keys)
        self.assertEqual(accepted, [])
        self.assertEqual(self._outbox_row_for_comment(int(comment["id"]))["status"], "materialized")


if __name__ == "__main__":
    unittest.main()
