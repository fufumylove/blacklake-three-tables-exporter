from __future__ import annotations

import fcntl
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from portal_tools.packaging_approval import notifications


class PackagingReminderDurabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="packaging-reminder-state-")
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = Path(self.temp_dir.name) / "state" / "reminders.json"
        self.path_patch = patch.object(
            notifications,
            "PACKAGING_APPROVAL_DINGTALK_REMINDER_STATE_PATH",
            self.state_path,
            create=True,
        )
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    @staticmethod
    def _item() -> dict[str, object]:
        return {
            "key": "7:11:13",
            "project_id": 7,
            "version_id": 11,
            "user_id": 13,
            "user_name": "审核人",
            "project_title": "测试包装",
            "version_label": "V1",
            "role_label": "业务审核",
            "detail_url": "https://portal.test/packaging/7",
            "deadline": {"due_at": 200.0, "label": "已到期"},
            "deadline_label": "已到期",
            "due_label": "今天",
            "started_at": 1.0,
            "contact": {},
        }

    def test_missing_state_is_empty_and_roundtrip_is_durable(self) -> None:
        self.assertEqual(notifications._packaging_approval_read_reminder_state(), {"items": {}})
        payload = {"items": {"key": {"last_slot_index": 2}}, "updated_at": 123.0}
        notifications._packaging_approval_write_reminder_state(payload)
        self.assertEqual(notifications._packaging_approval_read_reminder_state(), payload)
        self.assertFalse(self.state_path.with_suffix(".tmp").exists())

    def test_corrupt_or_structurally_invalid_state_fails_closed(self) -> None:
        self.state_path.parent.mkdir(parents=True)
        for content in (
            b"{",
            b"[]",
            b'{"items": []}',
            b'{"items": {"key": []}}',
            b'{"items": {"key": {}}}',
            b'{"items": {"key": {"last_slot_index": true}}}',
            b"\xff",
        ):
            with self.subTest(content=content):
                self.state_path.write_bytes(content)
                with self.assertRaises(notifications.PackagingReminderStateError):
                    notifications._packaging_approval_read_reminder_state()

    def test_corrupt_state_prevents_any_network_send(self) -> None:
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text('{"items":{"bad":[]}}', encoding="utf-8")
        with (
            patch.object(
                notifications,
                "_dingtalk_bot_config",
                return_value=SimpleNamespace(ready=True, enabled=True, webhook="configured"),
            ),
            patch.object(
                notifications,
                "_portal_datetime_from_timestamp",
                side_effect=lambda value: value,
                create=True,
            ),
            patch.object(notifications, "_portal_is_weekend", return_value=False, create=True),
            patch.object(notifications, "send_text_message") as send_message,
        ):
            with self.assertRaises(notifications.PackagingReminderStateError):
                notifications._packaging_approval_send_due_reviewer_reminders()
        send_message.assert_not_called()

    def test_fifo_state_is_rejected_without_blocking(self) -> None:
        self.state_path.parent.mkdir(parents=True)
        os.mkfifo(self.state_path)
        started_at = time.monotonic()
        with self.assertRaises(notifications.PackagingReminderStateError):
            notifications._packaging_approval_read_reminder_state()
        self.assertLess(time.monotonic() - started_at, 0.5)

    def test_state_symlink_and_hardlink_fail_closed_without_touching_target(self) -> None:
        self.state_path.parent.mkdir(parents=True)
        external = Path(self.temp_dir.name) / "external.json"
        original = b'{"items":{"keep":{}}}'
        external.write_bytes(original)
        self.state_path.symlink_to(external)
        with self.assertRaises(notifications.PackagingReminderStateError):
            notifications._packaging_approval_read_reminder_state()
        with self.assertRaises(notifications.PackagingReminderStateError):
            notifications._packaging_approval_write_reminder_state({"items": {}})
        self.assertEqual(external.read_bytes(), original)

        self.state_path.unlink()
        os.link(external, self.state_path)
        with self.assertRaises(notifications.PackagingReminderStateError):
            notifications._packaging_approval_read_reminder_state()
        with self.assertRaises(notifications.PackagingReminderStateError):
            notifications._packaging_approval_write_reminder_state({"items": {}})
        self.assertEqual(external.read_bytes(), original)

    def test_intermediate_directory_symlink_fails_closed_before_creating_state(self) -> None:
        external_dir = Path(self.temp_dir.name) / "external-state"
        external_dir.mkdir()
        linked_parent = Path(self.temp_dir.name) / "linked-state"
        linked_parent.symlink_to(external_dir, target_is_directory=True)
        unsafe_state_path = linked_parent / "nested" / "reminders.json"

        with patch.object(
            notifications,
            "PACKAGING_APPROVAL_DINGTALK_REMINDER_STATE_PATH",
            unsafe_state_path,
        ):
            with self.assertRaises(notifications.PackagingReminderStateError):
                notifications._packaging_approval_write_reminder_state({"items": {}})

        self.assertFalse((external_dir / "nested").exists())

    def test_missing_nofollow_support_fails_before_creating_state_directory(self) -> None:
        self.assertFalse(self.state_path.parent.exists())
        with patch.object(notifications.os, "O_NOFOLLOW", None):
            with self.assertRaises(notifications.PackagingReminderStateError):
                notifications._packaging_approval_write_reminder_state({"items": {}})
        self.assertFalse(self.state_path.parent.exists())

    def test_lock_symlink_and_hardlink_fail_closed(self) -> None:
        self.state_path.parent.mkdir(parents=True)
        lock_path = self.state_path.with_suffix(".lock")
        external = Path(self.temp_dir.name) / "external.lock"
        external.write_text("keep", encoding="utf-8")
        lock_path.symlink_to(external)
        with self.assertRaises(notifications.PackagingReminderStateError):
            with notifications._packaging_approval_reminder_process_lock():
                pass

        lock_path.unlink()
        os.link(external, lock_path)
        with self.assertRaises(notifications.PackagingReminderStateError):
            with notifications._packaging_approval_reminder_process_lock():
                pass
        self.assertEqual(external.read_text(encoding="utf-8"), "keep")

    def test_lock_entry_replacement_after_flock_fails_closed(self) -> None:
        original_flock = fcntl.flock
        lock_path = self.state_path.with_suffix(".lock")
        replaced = False
        exclusive_count = 0

        def replace_after_lock(file_fd: int, operation: int) -> None:
            nonlocal exclusive_count, replaced
            original_flock(file_fd, operation)
            if operation & fcntl.LOCK_EX and not operation & fcntl.LOCK_UN:
                exclusive_count += 1
            if exclusive_count == 2 and not replaced:
                replaced = True
                lock_path.unlink()
                lock_path.write_text("replacement", encoding="utf-8")

        with patch.object(notifications.fcntl, "flock", side_effect=replace_after_lock):
            with self.assertRaises(notifications.PackagingReminderStateError):
                with notifications._packaging_approval_reminder_process_lock():
                    pass

    def test_lock_and_directory_replacement_inside_critical_section_fail_closed(self) -> None:
        lock_path = self.state_path.with_suffix(".lock")
        with self.assertRaises(notifications.PackagingReminderStateError):
            with notifications._packaging_approval_reminder_process_lock() as acquired:
                self.assertIsNot(acquired, False)
                lock_path.unlink()
                lock_path.write_text("replacement", encoding="utf-8")

        lock_path.unlink()
        state_dir = self.state_path.parent
        moved_dir = Path(self.temp_dir.name) / "moved-state"
        with self.assertRaises(notifications.PackagingReminderStateError):
            with notifications._packaging_approval_reminder_process_lock() as acquired:
                self.assertIsNot(acquired, False)
                state_dir.rename(moved_dir)
                state_dir.mkdir()

    def test_guard_serializes_lock_and_state_directory_aba(self) -> None:
        lock_path = self.state_path.with_suffix(".lock")
        displaced_lock = Path(self.temp_dir.name) / "displaced-reminder.lock"
        with self.assertRaisesRegex(notifications.PackagingReminderStateError, "替换或改写"):
            with notifications._packaging_approval_reminder_process_lock() as acquired:
                self.assertIsNot(acquired, False)
                lock_path.rename(displaced_lock)
                lock_path.write_text("replacement", encoding="utf-8")
                with notifications._packaging_approval_reminder_process_lock() as contender:
                    self.assertIs(contender, False)
                lock_path.unlink()
                displaced_lock.rename(lock_path)

        state_dir = self.state_path.parent
        displaced_dir = Path(self.temp_dir.name) / "displaced-state"
        with self.assertRaises(notifications.PackagingReminderStateError):
            with notifications._packaging_approval_reminder_process_lock() as acquired:
                self.assertIsNot(acquired, False)
                state_dir.rename(displaced_dir)
                state_dir.mkdir()
                with notifications._packaging_approval_reminder_process_lock() as contender:
                    self.assertIs(contender, False)
                state_dir.rmdir()
                displaced_dir.rename(state_dir)

    def test_directory_fence_allows_trusted_state_writes(self) -> None:
        payload = {"items": {"key": {"last_slot_index": 1}}}
        with notifications._packaging_approval_reminder_process_lock() as directory_fd:
            self.assertIsNot(directory_fd, False)
            before = notifications._packaging_approval_reminder_directory_signature(directory_fd)
            notifications._packaging_approval_write_reminder_state(
                payload,
                directory_fd=directory_fd,
            )
            after = notifications._packaging_approval_reminder_directory_signature(directory_fd)
            self.assertNotEqual(after, before)

        self.assertEqual(notifications._packaging_approval_read_reminder_state(), payload)

    def test_pre_send_claim_is_persisted_before_network_and_finalized_afterward(self) -> None:
        item = self._item()

        def assert_claim_then_send(*_args, **_kwargs):
            record = notifications._packaging_approval_read_reminder_state()["items"][item["key"]]
            self.assertEqual(record["last_status"], "claimed")
            self.assertEqual(record["last_slot_index"], 1)
            return SimpleNamespace(status="sent", message="ok", errcode=0)

        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_item_due", return_value=True),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications, "_packaging_approval_dingtalk_log"),
            patch.object(notifications, "send_text_message", side_effect=assert_claim_then_send),
        ):
            counts = notifications._packaging_approval_send_due_reviewer_reminders_locked(
                current_time=100.0,
                counts={"sent": 0, "skipped": 0, "failed": 0},
                config=SimpleNamespace(enabled=True, webhook="configured"),
                force=False,
            )

        self.assertEqual(counts, {"sent": 1, "skipped": 0, "failed": 0})
        record = notifications._packaging_approval_read_reminder_state()["items"][item["key"]]
        self.assertEqual(record["last_status"], "sent")
        self.assertEqual(record["last_reminded_at"], 100.0)

    def test_manual_send_holds_automatic_lock_and_persists_claim_first(self) -> None:
        item = self._item()

        def assert_locked_claim_then_send(eligible_user_ids: list[int]) -> dict[str, int]:
            self.assertEqual(eligible_user_ids, [13])
            with notifications._packaging_approval_reminder_process_lock() as contender:
                self.assertIs(contender, False)
            record = notifications._packaging_approval_read_reminder_state()["items"][item["key"]]
            self.assertEqual(record["last_status"], "claimed")
            self.assertEqual(record["last_slot_index"], 1)
            return {"sent": 1, "skipped": 0, "failed": 0}

        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications.time, "time", return_value=100.0),
        ):
            counts, marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual",
                send_callback=assert_locked_claim_then_send,
            )

        self.assertEqual(counts, {"sent": 1, "skipped": 0, "failed": 0})
        self.assertEqual(marked, 1)
        record = notifications._packaging_approval_read_reminder_state()["items"][item["key"]]
        self.assertEqual(record["last_status"], "sent")
        self.assertEqual(record["last_reminded_at"], 100.0)

    def test_automatic_send_first_makes_same_slot_manual_send_a_noop(self) -> None:
        item = self._item()
        notifications._packaging_approval_write_reminder_state(
            {
                "items": {
                    item["key"]: {
                        "last_attempted_at": 100.0,
                        "last_reminded_at": 100.0,
                        "last_slot_index": 1,
                        "last_status": "sent",
                    }
                }
            }
        )

        callback_calls: list[list[int]] = []

        def should_not_send(eligible_user_ids: list[int]) -> dict[str, int]:
            callback_calls.append(eligible_user_ids)
            return {"sent": 1, "skipped": 0, "failed": 0}

        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications.time, "time", return_value=101.0),
            patch.object(notifications, "_portal_work_seconds_between", return_value=1.0, create=True),
            patch.object(
                notifications,
                "PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS",
                86_400,
                create=True,
            ),
        ):
            counts, marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual",
                send_callback=should_not_send,
            )

        self.assertEqual(counts, {"sent": 0, "skipped": 1, "failed": 0})
        self.assertEqual(marked, 0)
        self.assertEqual(callback_calls, [])

    def test_pre_slot_manual_send_suppresses_nearby_first_automatic_slot(self) -> None:
        item = self._item()

        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=0),
            patch.object(notifications.time, "time", return_value=100.0),
        ):
            counts, marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual",
                send_callback=lambda user_ids: {"sent": 1, "skipped": 0, "failed": 0},
            )

        self.assertEqual(counts, {"sent": 1, "skipped": 0, "failed": 0})
        self.assertEqual(marked, 1)
        state_items = notifications._packaging_approval_read_reminder_state()["items"]
        record = state_items[item["key"]]
        self.assertNotIn("last_slot_index", record)
        self.assertEqual(record["last_reminded_at"], 100.0)

        with (
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(
                notifications,
                "_packaging_approval_timestamp",
                side_effect=lambda value: float(value or 0),
                create=True,
            ),
            patch.object(notifications, "_portal_is_weekend", return_value=False, create=True),
            patch.object(
                notifications,
                "_portal_datetime_from_timestamp",
                side_effect=lambda value: value,
                create=True,
            ),
            patch.object(notifications, "_portal_work_seconds_between", return_value=1.0, create=True),
            patch.object(
                notifications,
                "PACKAGING_APPROVAL_REVIEW_REMINDER_INTERVAL_SECONDS",
                86_400,
                create=True,
            ),
        ):
            self.assertFalse(
                notifications._packaging_approval_reminder_item_due(
                    item,
                    state_items,
                    now=101.0,
                )
            )

    def test_manual_retry_after_unknown_network_outcome_is_deduplicated(self) -> None:
        item = self._item()

        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications.time, "time", return_value=100.0),
        ):
            with self.assertRaisesRegex(ConnectionError, "unknown"):
                notifications._packaging_approval_send_manual_reviewer_reminder(
                    project_id=7,
                    user_ids=[13],
                    message="admin_manual",
                    send_callback=lambda user_ids: (_ for _ in ()).throw(
                        ConnectionError("unknown")
                    ),
                )

        claimed = notifications._packaging_approval_read_reminder_state()["items"][item["key"]]
        self.assertEqual(claimed["last_status"], "claimed")
        retry_calls: list[list[int]] = []
        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications.time, "time", return_value=101.0),
        ):
            counts, marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual_retry",
                send_callback=lambda user_ids: retry_calls.append(user_ids) or {
                    "sent": 1,
                    "skipped": 0,
                    "failed": 0,
                },
            )

        self.assertEqual(counts, {"sent": 0, "skipped": 1, "failed": 0})
        self.assertEqual(marked, 0)
        self.assertEqual(retry_calls, [])

    def test_manual_returned_uncertain_outcome_keeps_claim_and_deduplicates_retry(self) -> None:
        item = self._item()
        callback_calls: list[list[int]] = []

        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications.time, "time", side_effect=[100.0, 101.0]),
        ):
            first_counts, first_marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual",
                send_callback=lambda user_ids: callback_calls.append(user_ids) or {
                    "sent": 0,
                    "skipped": 0,
                    "failed": 1,
                    "uncertain": 1,
                },
            )
            second_counts, second_marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual_retry",
                send_callback=lambda user_ids: callback_calls.append(user_ids) or {
                    "sent": 1,
                    "skipped": 0,
                    "failed": 0,
                },
            )

        self.assertEqual(
            first_counts,
            {"sent": 0, "skipped": 0, "failed": 1, "uncertain": 1},
        )
        self.assertEqual(first_marked, 0)
        self.assertEqual(second_counts, {"sent": 0, "skipped": 1, "failed": 0})
        self.assertEqual(second_marked, 0)
        self.assertEqual(callback_calls, [[13]])
        record = notifications._packaging_approval_read_reminder_state()["items"][item["key"]]
        self.assertEqual(record["last_status"], "claimed")

    def test_delivery_result_distinguishes_business_failure_from_unknown_transport(self) -> None:
        self.assertEqual(
            notifications._packaging_approval_delivery_result(
                SimpleNamespace(status="sent", errcode=0)
            ),
            ("sent", False),
        )
        self.assertEqual(
            notifications._packaging_approval_delivery_result(
                SimpleNamespace(status="failed", errcode=310000)
            ),
            ("failed", False),
        )
        self.assertEqual(
            notifications._packaging_approval_delivery_result(
                SimpleNamespace(status="failed", errcode=None)
            ),
            ("failed", True),
        )

    def test_manual_notification_exposes_transport_uncertainty_to_claim_helper(self) -> None:
        def bot_config(channel: str) -> SimpleNamespace:
            if channel == "test":
                return SimpleNamespace(enabled=False, webhook="", secret="", at_all=False)
            return SimpleNamespace(enabled=True, webhook="configured", secret="", at_all=False)

        def notify_with(result: SimpleNamespace) -> dict[str, int]:
            with (
                patch.object(
                    notifications,
                    "get_packaging_approval_project",
                    return_value={"title": "测试包装", "current_version_id": None},
                ),
                patch.object(notifications, "_ensure_packaging_approval_db", return_value=object(), create=True),
                patch.object(notifications, "_packaging_approval_dingtalk_contacts", return_value=[]),
                patch.object(
                    notifications,
                    "_packaging_approval_dingtalk_targets",
                    return_value=([], [], [], []),
                ),
                patch.object(
                    notifications,
                    "_packaging_approval_dingtalk_fallback_mention_names",
                    return_value=[],
                ),
                patch.object(notifications, "_external_url_for", return_value="https://portal.test/packaging/7", create=True),
                patch.object(notifications, "_display_name", return_value="系统", create=True),
                patch.object(notifications, "_dingtalk_bot_config", side_effect=bot_config),
                patch.object(notifications, "send_markdown_message", return_value=result),
                patch.object(notifications, "_packaging_approval_dingtalk_log"),
                patch.object(notifications, "g", SimpleNamespace(auth_user=None)),
            ):
                return notifications._packaging_approval_notify_dingtalk(
                    "reviewer_daily_reminder",
                    project_id=7,
                    include_participants=False,
                    include_delivery_outcome=True,
                )

        self.assertEqual(
            notify_with(SimpleNamespace(status="failed", message="timed out", errcode=None)),
            {"sent": 0, "skipped": 0, "failed": 1, "uncertain": 1},
        )
        self.assertEqual(
            notify_with(SimpleNamespace(status="failed", message="bad request", errcode=310000)),
            {"sent": 0, "skipped": 0, "failed": 1, "uncertain": 0},
        )
        self.assertEqual(
            notifications._packaging_approval_delivery_result(
                SimpleNamespace(status="sent", errcode=None)
            ),
            ("failed", True),
        )

    def test_manual_known_failure_releases_claim_and_allows_retry(self) -> None:
        item = self._item()
        callback_results = [
            {"sent": 0, "skipped": 0, "failed": 1},
            {"sent": 1, "skipped": 0, "failed": 0},
        ]
        callback_calls: list[list[int]] = []

        def send(eligible_user_ids: list[int]) -> dict[str, int]:
            callback_calls.append(eligible_user_ids)
            return callback_results.pop(0)

        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications.time, "time", side_effect=[100.0, 101.0]),
        ):
            first_counts, first_marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual",
                send_callback=send,
            )
            self.assertEqual(
                notifications._packaging_approval_read_reminder_state()["items"],
                {},
            )
            second_counts, second_marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13],
                message="admin_manual_retry",
                send_callback=send,
            )

        self.assertEqual(first_counts, {"sent": 0, "skipped": 0, "failed": 1})
        self.assertEqual(first_marked, 0)
        self.assertEqual(second_counts, {"sent": 1, "skipped": 0, "failed": 0})
        self.assertEqual(second_marked, 1)
        self.assertEqual(callback_calls, [[13], [13]])
        final_record = notifications._packaging_approval_read_reminder_state()["items"][item["key"]]
        self.assertEqual(final_record["last_status"], "sent")
        self.assertEqual(final_record["last_reminded_at"], 101.0)

    def test_manual_send_filters_recipients_whose_current_slot_is_consumed(self) -> None:
        first = self._item()
        second = {**first, "key": "7:11:14", "user_id": 14, "user_name": "审核人二"}
        notifications._packaging_approval_write_reminder_state(
            {
                "items": {
                    first["key"]: {
                        "last_attempted_at": 100.0,
                        "last_reminded_at": 100.0,
                        "last_slot_index": 1,
                        "last_status": "sent",
                    }
                }
            }
        )
        callback_users: list[list[int]] = []

        with (
            patch.object(
                notifications,
                "_packaging_approval_pending_reviewer_reminder_items",
                return_value=[first, second],
            ),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications.time, "time", return_value=101.0),
        ):
            counts, marked = notifications._packaging_approval_send_manual_reviewer_reminder(
                project_id=7,
                user_ids=[13, 14],
                message="admin_manual",
                send_callback=lambda user_ids: callback_users.append(user_ids) or {
                    "sent": 1,
                    "skipped": 0,
                    "failed": 0,
                },
            )

        self.assertEqual(counts, {"sent": 1, "skipped": 0, "failed": 0})
        self.assertEqual(marked, 1)
        self.assertEqual(callback_users, [[14]])
        state_items = notifications._packaging_approval_read_reminder_state()["items"]
        self.assertEqual(state_items[first["key"]]["last_reminded_at"], 100.0)
        self.assertEqual(state_items[second["key"]]["last_reminded_at"], 101.0)

    def test_state_persist_failure_prevents_network_send(self) -> None:
        item = self._item()
        with (
            patch.object(notifications, "_packaging_approval_read_reminder_state", return_value={"items": {}}),
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_item_due", return_value=True),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(
                notifications,
                "_packaging_approval_write_reminder_state",
                side_effect=notifications.PackagingReminderStateError("disk full"),
            ),
            patch.object(notifications, "send_text_message") as send_message,
        ):
            with self.assertRaises(notifications.PackagingReminderStateError):
                notifications._packaging_approval_send_due_reviewer_reminders_locked(
                    current_time=100.0,
                    counts={"sent": 0, "skipped": 0, "failed": 0},
                    config=SimpleNamespace(enabled=True, webhook="configured"),
                    force=False,
                )
        send_message.assert_not_called()

    def test_network_crash_leaves_claim_that_consumes_current_slot(self) -> None:
        item = self._item()
        with (
            patch.object(notifications, "_packaging_approval_pending_reviewer_reminder_items", return_value=[item]),
            patch.object(notifications, "_packaging_approval_reminder_item_due", return_value=True),
            patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1),
            patch.object(notifications, "send_text_message", side_effect=ConnectionError("unknown outcome")),
        ):
            with self.assertRaises(ConnectionError):
                notifications._packaging_approval_send_due_reviewer_reminders_locked(
                    current_time=100.0,
                    counts={"sent": 0, "skipped": 0, "failed": 0},
                    config=SimpleNamespace(enabled=True, webhook="configured"),
                    force=False,
                )

        state_items = notifications._packaging_approval_read_reminder_state()["items"]
        self.assertEqual(state_items[item["key"]]["last_status"], "claimed")
        with patch.object(notifications, "_packaging_approval_reminder_slot_index", return_value=1):
            self.assertFalse(
                notifications._packaging_approval_reminder_item_due(
                    item,
                    state_items,
                    now=101.0,
                )
            )


if __name__ == "__main__":
    unittest.main()
