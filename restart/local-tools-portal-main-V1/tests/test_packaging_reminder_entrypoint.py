from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace


import deploy.run_packaging_reminders as reminder_runner  # noqa: E402


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class PackagingReminderEntrypointTest(unittest.TestCase):
    def test_legacy_web_worker_entrypoint_fails_closed_without_daemon_thread(self) -> None:
        from portal_tools.packaging_approval import notifications

        source = (PROJECT_ROOT / "portal_tools" / "packaging_approval" / "notifications.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn('name="packaging-approval-reminders"', source)
        self.assertNotIn("daemon=True", source)
        with self.assertRaisesRegex(RuntimeError, "systemd timer"):
            notifications._ensure_packaging_approval_reminder_scheduler_started()

    def test_entrypoint_uses_notification_module_for_private_helpers(self) -> None:
        source = (PROJECT_ROOT / "deploy" / "run_packaging_reminders.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        disallowed_attrs: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            if not isinstance(node.value, ast.Name) or node.value.id != "portal_app":
                continue
            if node.attr == "_dingtalk_bot_config" or node.attr.startswith("_packaging_approval_"):
                disallowed_attrs.append(node.attr)

        self.assertEqual([], disallowed_attrs)
        self.assertIn("packaging_notifications._packaging_approval_reminder_base_url", source)

    def test_main_smoke_with_dingtalk_disabled(self) -> None:
        class FakeApp:
            @contextmanager
            def test_request_context(self, path: str, *, base_url: str):
                self.path = path
                self.base_url = base_url
                yield

        fake_app = FakeApp()
        fake_notifications = SimpleNamespace(
            _packaging_approval_reminder_base_url=lambda: "http://portal.test",
            _dingtalk_bot_config=lambda channel="primary": SimpleNamespace(enabled=False, ready=False),
            _packaging_approval_pending_reviewer_reminder_items=lambda now: [],
            _packaging_approval_read_reminder_state=lambda: {"items": {}},
            _packaging_approval_reminder_item_due=lambda item, state_items, *, now: False,
            _packaging_approval_send_due_reviewer_reminders=lambda: {
                "sent": 0,
                "skipped": 0,
                "failed": 0,
            },
        )
        original_loader = reminder_runner._load_portal_context
        try:
            reminder_runner._load_portal_context = lambda: (fake_app, fake_notifications)

            output = io.StringIO()
            with redirect_stdout(output):
                result = reminder_runner.main()

            self.assertEqual(result, 0)
            payload = json.loads(output.getvalue())
            self.assertFalse(payload["bot_enabled"])
            self.assertFalse(payload["bot_ready"])
            self.assertEqual(payload["due_before_send"], 0)
            self.assertEqual(payload["pending"], 0)
            self.assertEqual(payload["sent"], 0)
            self.assertEqual(payload["skipped"], 0)
            self.assertEqual(payload["failed"], 0)
            self.assertEqual(fake_app.path, "/")
            self.assertEqual(fake_app.base_url, "http://portal.test")
        finally:
            reminder_runner._load_portal_context = original_loader

    def test_main_returns_failure_when_any_send_failed(self) -> None:
        class FakeApp:
            @contextmanager
            def test_request_context(self, _path: str, *, base_url: str):
                self.base_url = base_url
                yield

        fake_notifications = SimpleNamespace(
            _packaging_approval_reminder_base_url=lambda: "http://portal.test",
            _dingtalk_bot_config=lambda channel="primary": SimpleNamespace(enabled=True, ready=True),
            _packaging_approval_pending_reviewer_reminder_items=lambda now: [],
            _packaging_approval_read_reminder_state=lambda: {"items": {}},
            _packaging_approval_reminder_item_due=lambda item, state_items, *, now: False,
            _packaging_approval_send_due_reviewer_reminders=lambda: {
                "sent": 0,
                "skipped": 0,
                "failed": 1,
            },
        )
        original_loader = reminder_runner._load_portal_context
        try:
            reminder_runner._load_portal_context = lambda: (FakeApp(), fake_notifications)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(reminder_runner.main(), 1)
        finally:
            reminder_runner._load_portal_context = original_loader

    def test_renderer_emits_dedicated_service_and_timer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-reminder-units-") as temp_dir:
            output_dir = Path(temp_dir) / "generated"
            environment = os.environ.copy()
            environment.update(
                {
                    "APP_DIR": str(PROJECT_ROOT),
                    "SERVICE_NAME": "portal-test",
                    "SERVICE_TITLE": "Portal Test",
                    "APP_USER": "portal-user",
                    "APP_GROUP": "portal-group",
                    "ENV_FILE": "/etc/portal-test.env",
                    "NGINX_ENABLE_HTTPS": "false",
                    "SERVER_NAME": "_",
                }
            )
            completed = subprocess.run(
                ["bash", str(PROJECT_ROOT / "deploy" / "render_server_configs.sh"), str(output_dir)],
                cwd=PROJECT_ROOT,
                env=environment,
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            service = (output_dir / "portal-test-packaging-reminders.service").read_text(encoding="utf-8")
            timer = (output_dir / "portal-test-packaging-reminders.timer").read_text(encoding="utf-8")
            self.assertIn("User=portal-user", service)
            self.assertIn("Group=portal-group", service)
            self.assertIn("deploy/run_packaging_reminders.py", service)
            self.assertIn("NoNewPrivileges=true", service)
            self.assertIn("ProtectSystem=full", service)
            self.assertIn("ReadWritePaths=", service)
            self.assertIn("OnUnitActiveSec=5min", timer)
            self.assertIn("Unit=portal-test-packaging-reminders.service", timer)
            self.assertNotRegex(service + timer, r"__[A-Z0-9_]+__")
