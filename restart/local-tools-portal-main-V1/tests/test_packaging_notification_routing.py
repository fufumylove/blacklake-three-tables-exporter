from __future__ import annotations

import ast
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, g

from portal_tools.packaging_approval import notifications


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _function_node(path: Path, function_name: str) -> ast.FunctionDef:
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(module):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
            return node
    raise AssertionError(f"function not found: {function_name} in {path}")


def _notify_calls(function: ast.FunctionDef) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if isinstance(target, ast.Name) and target.id == "_packaging_approval_notify_dingtalk":
            calls.append(node)
        elif isinstance(target, ast.Attribute) and target.attr == "notify_dingtalk":
            calls.append(node)
    return calls


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


class PackagingNotificationChannelPolicyTests(unittest.TestCase):
    def test_disabled_switch_preserves_the_existing_dingtalk_path(self) -> None:
        cases = [
            ("project_created", "", ""),
            ("version_uploaded", "", ""),
            ("decision_updated", "changes_requested", ""),
            ("decision_updated", "all_approved", ""),
            ("participants_updated", "participants_changed", ""),
            ("comment_added", "", ""),
            ("comment_added", "reply_added", ""),
            ("decision_withdrawn", "", ""),
            ("completed", "", ""),
            ("archived", "", ""),
            ("deleted", "", ""),
            ("restored", "", ""),
            ("project_created", "", "admin_manual"),
        ]
        with patch.object(notifications, "PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED", False):
            for event_key, variant, source in cases:
                with self.subTest(event_key=event_key, variant=variant, source=source):
                    self.assertEqual(
                        notifications._packaging_approval_notification_channel(
                            event_key,
                            notification_variant=variant,
                            trigger_source=source,
                        ),
                        "dingtalk",
                    )

    def test_enabled_switch_keeps_only_the_approved_dingtalk_routes(self) -> None:
        retained = [
            ("reviewer_daily_reminder", "", ""),
            ("participants_updated", "participants_changed", ""),
            ("decision_updated", "all_approved", ""),
        ]
        with patch.object(notifications, "PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED", True):
            for event_key, variant, source in retained:
                with self.subTest(event_key=event_key, variant=variant):
                    self.assertEqual(
                        notifications._packaging_approval_notification_channel(
                            event_key,
                            notification_variant=variant,
                            trigger_source=source,
                        ),
                        "dingtalk",
                    )

            # The existing daily-reminder route renders overdue status itself;
            # there must not be a second, independently deliverable overdue event.
            self.assertEqual(
                notifications._packaging_approval_notification_channel("deadline_overdue"),
                "silent",
            )

    def test_enabled_switch_routes_all_existing_non_whitelisted_reminders_to_email(self) -> None:
        email_cases = [
            ("project_created", ""),
            ("version_uploaded", ""),
            ("decision_updated", "changes_requested"),
            ("decision_withdrawn", ""),
            ("comment_added", ""),
            ("comment_added", "reply_added"),
            ("completed", ""),
            ("archived", ""),
            ("deleted", ""),
        ]
        with patch.object(notifications, "PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED", True):
            for event_key, variant in email_cases:
                with self.subTest(event_key=event_key, variant=variant):
                    self.assertEqual(
                        notifications._packaging_approval_notification_channel(
                            event_key,
                            notification_variant=variant,
                        ),
                        "email",
                    )

    def test_admin_manual_synthetic_events_are_silent_but_daily_reminder_stays_available(self) -> None:
        with patch.object(notifications, "PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED", True):
            for event_key in ("project_created", "version_uploaded", "comment_added", "archived"):
                with self.subTest(event_key=event_key):
                    self.assertEqual(
                        notifications._packaging_approval_notification_channel(
                            event_key,
                            trigger_source="admin_manual",
                        ),
                        "silent",
                    )
            self.assertEqual(
                notifications._packaging_approval_notification_channel(
                    "reviewer_daily_reminder",
                    trigger_source="admin_manual",
                ),
                "dingtalk",
            )

    def test_unqualified_or_nonexistent_events_do_not_gain_a_new_delivery_path(self) -> None:
        with patch.object(notifications, "PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED", True):
            for event_key, variant in (
                ("decision_updated", ""),
                ("participants_updated", ""),
                ("restored", ""),
                ("unknown_event", ""),
            ):
                with self.subTest(event_key=event_key, variant=variant):
                    self.assertEqual(
                        notifications._packaging_approval_notification_channel(
                            event_key,
                            notification_variant=variant,
                        ),
                        "silent",
                    )


class PackagingNotificationGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.project = {
            "id": 7,
            "title": "午餐包十件套包装",
            "status": "needs_revision",
            "current_version_id": 11,
        }
        self.version = {"id": 11, "version_label": "V3", "uploaded_by_user_id": 21}
        self.contacts = [{"user_id": 13, "display_name": "审核人"}]

    def _gateway_patches(self, *, enabled: bool, digest_result: object | None = None) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(
            patch.object(notifications, "PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED", enabled)
        )
        stack.enter_context(
            patch.object(notifications, "_ensure_packaging_approval_db", return_value=Path("unused.db"), create=True)
        )
        stack.enter_context(
            patch.object(notifications, "get_packaging_approval_project", return_value=dict(self.project))
        )
        stack.enter_context(
            patch.object(notifications, "_packaging_approval_dingtalk_contacts", return_value=list(self.contacts))
        )
        stack.enter_context(
            patch.object(
                notifications,
                "_packaging_approval_dingtalk_targets",
                return_value=([], [], ["审核人"], []),
            )
        )
        stack.enter_context(
            patch.object(
                notifications,
                "_packaging_approval_dingtalk_fallback_mention_names",
                return_value=[],
            )
        )
        stack.enter_context(
            patch.object(
                notifications,
                "_external_url_for",
                return_value="https://portal.example.test/packaging-approval/projects/7",
                create=True,
            )
        )
        stack.enter_context(
            patch.object(
                notifications,
                "_display_name",
                side_effect=lambda user: str((user or {}).get("display_name") or ""),
                create=True,
            )
        )
        stack.enter_context(patch.object(notifications, "_packaging_approval_dingtalk_log"))
        self.dingtalk_config = stack.enter_context(
            patch.object(
                notifications,
                "_dingtalk_bot_config",
                side_effect=lambda channel: SimpleNamespace(
                    enabled=channel == "primary",
                    webhook="configured" if channel == "primary" else "",
                ),
            )
        )
        self.dingtalk_send = stack.enter_context(
            patch.object(
                notifications,
                "send_markdown_message",
                return_value=SimpleNamespace(status="sent", errcode=0, message="ok"),
            )
        )
        self.dingtalk_text_send = stack.enter_context(
            patch.object(notifications, "send_text_message")
        )
        self.digest_enqueue = stack.enter_context(
            patch.object(
                notifications,
                "enqueue_packaging_email_digest_notification",
                return_value=digest_result
                or SimpleNamespace(
                    queued_recipient_count=1,
                    duplicate_recipient_count=0,
                    skipped_recipient_count=0,
                    failed_recipient_count=0,
                    error_code="",
                ),
            )
        )
        self.todo_sync = stack.enter_context(
            patch.object(notifications, "_packaging_approval_sync_dingtalk_todos")
        )
        return stack

    def test_gateway_uses_dingtalk_while_switch_is_disabled_and_never_touches_todo(self) -> None:
        with self.app.test_request_context("/"):
            g.auth_user = {"id": 1, "display_name": "设计部"}
            with self._gateway_patches(enabled=False):
                counts = notifications._packaging_approval_notify_dingtalk(
                    "version_uploaded",
                    project_id=7,
                    version=self.version,
                )

        self.assertEqual(counts, {"sent": 1, "skipped": 0, "failed": 0})
        self.dingtalk_send.assert_called_once()
        self.digest_enqueue.assert_not_called()
        self.todo_sync.assert_not_called()

    def test_gateway_queues_email_without_calling_dingtalk_or_todo(self) -> None:
        with self.app.test_request_context("/"):
            g.auth_user = {"id": 1, "display_name": "设计部"}
            with self._gateway_patches(enabled=True):
                counts = notifications._packaging_approval_notify_dingtalk(
                    "decision_updated",
                    project_id=7,
                    version=self.version,
                    note="条码位置需要右移",
                    notification_variant="changes_requested",
                    source_event_key="packaging-decision:77:changes_requested:1234",
                )

        self.assertEqual(
            counts,
            {"sent": 0, "skipped": 0, "failed": 0, "queued": 1, "duplicates": 0},
        )
        self.digest_enqueue.assert_called_once()
        self.assertEqual(
            self.digest_enqueue.call_args.kwargs["notification_variant"],
            "changes_requested",
        )
        self.assertEqual(
            self.digest_enqueue.call_args.kwargs["source_event_key"],
            "packaging-decision:77:changes_requested:1234",
        )
        self.dingtalk_config.assert_not_called()
        self.dingtalk_send.assert_not_called()
        self.dingtalk_text_send.assert_not_called()
        self.todo_sync.assert_not_called()

    def test_gateway_silences_admin_synthetic_event_without_email_dingtalk_or_todo(self) -> None:
        with self.app.test_request_context("/"):
            g.auth_user = {"id": 1, "display_name": "管理员"}
            with self._gateway_patches(enabled=True):
                counts = notifications._packaging_approval_notify_dingtalk(
                    "version_uploaded",
                    project_id=7,
                    version=self.version,
                    trigger_source="admin_manual",
                )

        self.assertEqual(counts, {"sent": 0, "skipped": 1, "failed": 0})
        self.digest_enqueue.assert_not_called()
        self.dingtalk_config.assert_not_called()
        self.dingtalk_send.assert_not_called()
        self.dingtalk_text_send.assert_not_called()
        self.todo_sync.assert_not_called()


class PackagingNotificationWiringTests(unittest.TestCase):
    def test_reply_route_marks_comment_notification_as_reply_added(self) -> None:
        function = _function_node(PROJECT_ROOT / "app.py", "reply_packaging_approval_comment_route")
        calls = _notify_calls(function)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0].args[0], ast.Constant)
        self.assertEqual(calls[0].args[0].value, "comment_added")
        variant = _keyword(calls[0], "notification_variant")
        self.assertIsInstance(variant, ast.Constant)
        self.assertEqual(variant.value, "reply_added")

    def test_workflow_wires_decision_and_participant_variants(self) -> None:
        workflow_path = PROJECT_ROOT / "portal_tools" / "packaging_approval" / "workflow.py"
        decision_calls = _notify_calls(_function_node(workflow_path, "_set_decision_locked"))
        self.assertEqual(len(decision_calls), 1)
        decision_variant = _keyword(decision_calls[0], "notification_variant")
        self.assertIsNotNone(decision_variant)
        decision_source = ast.unparse(decision_variant)
        self.assertIn("all_approved", decision_source)
        self.assertIn("changes_requested", decision_source)

        participant_calls = _notify_calls(_function_node(workflow_path, "update_participants"))
        self.assertEqual(len(participant_calls), 1)
        participant_variant = _keyword(participant_calls[0], "notification_variant")
        self.assertIsInstance(participant_variant, ast.Constant)
        self.assertEqual(participant_variant.value, "participants_changed")

    def test_every_automatic_email_call_has_a_stable_source_event_key(self) -> None:
        app_functions = (
            "add_packaging_approval_comment_route",
            "reply_packaging_approval_comment_route",
            "delete_packaging_approval_project_route",
        )
        for function_name in app_functions:
            function = _function_node(PROJECT_ROOT / "app.py", function_name)
            calls = _notify_calls(function)
            self.assertTrue(calls, function_name)
            for call in calls:
                self.assertIsNotNone(_keyword(call, "source_event_key"), function_name)

        workflow_functions = (
            "_commit_home_upload",
            "add_version",
            "_set_decision_locked",
            "withdraw_decision",
            "mark_internal_complete",
            "archive_project",
        )
        for function_name in workflow_functions:
            function = _function_node(
                PROJECT_ROOT / "portal_tools" / "packaging_approval" / "workflow.py",
                function_name,
            )
            calls = _notify_calls(function)
            self.assertTrue(calls, function_name)
            for call in calls:
                self.assertIsNotNone(_keyword(call, "source_event_key"), function_name)


if __name__ == "__main__":
    unittest.main()
