from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import deploy.run_packaging_email_reminders as email_reminder_runner
from portal_tools.packaging_approval.email_digests import PackagingEmailDigestRunResult
from portal_tools.packaging_approval.email_event_outbox import PackagingEmailEventOutboxRunResult


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class PackagingEmailReminderEntrypointTest(unittest.TestCase):
    def _invoke(
        self,
        result: PackagingEmailDigestRunResult,
        *,
        outbox_result: PackagingEmailEventOutboxRunResult | None = None,
        check: bool = False,
    ) -> tuple[int, str, list[str]]:
        calls: list[str] = []
        selected_outbox_result = outbox_result or PackagingEmailEventOutboxRunResult(
            enabled=result.enabled,
            ready=result.ready,
        )

        def run_packaging_email_digests():
            calls.append("run")
            return result

        def check_packaging_email_digest_readiness():
            calls.append("check")
            return result

        def replay_packaging_email_event_outbox():
            calls.append("outbox-run")
            return selected_outbox_result

        def check_packaging_email_event_outbox_readiness():
            calls.append("outbox-check")
            return selected_outbox_result

        fake_email_digests = SimpleNamespace(
            run_packaging_email_digests=run_packaging_email_digests,
            check_packaging_email_digest_readiness=check_packaging_email_digest_readiness,
        )
        fake_event_outbox = SimpleNamespace(
            replay_packaging_email_event_outbox=replay_packaging_email_event_outbox,
            check_packaging_email_event_outbox_readiness=check_packaging_email_event_outbox_readiness,
        )
        output = io.StringIO()
        with (
            patch.object(
                email_reminder_runner,
                "_load_digest_module",
                return_value=fake_email_digests,
            ),
            patch.object(
                email_reminder_runner,
                "_load_event_outbox_module",
                return_value=fake_event_outbox,
            ),
            redirect_stdout(output),
        ):
            exit_code = email_reminder_runner.main(["--check"] if check else [])
        return exit_code, output.getvalue(), calls

    def test_disabled_run_prints_complete_json_and_uses_hourly_worker(self) -> None:
        result = PackagingEmailDigestRunResult(enabled=False)

        exit_code, stdout, calls = self._invoke(result)

        expected_payload = {
            **PackagingEmailEventOutboxRunResult(enabled=False).as_payload(),
            **result.as_payload(),
        }
        expected_payload["email_digest_check_only"] = False
        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(stdout), expected_payload)
        self.assertEqual(
            stdout,
            json.dumps(expected_payload, ensure_ascii=False, sort_keys=True) + "\n",
        )
        self.assertEqual(calls, ["outbox-run", "run"])

    def test_check_mode_uses_readiness_only(self) -> None:
        result = PackagingEmailDigestRunResult(enabled=False, ready=True)

        exit_code, stdout, calls = self._invoke(result, check=True)

        self.assertEqual(exit_code, 0)
        self.assertTrue(json.loads(stdout)["email_digest_check_only"])
        self.assertEqual(calls, ["outbox-check", "check"])

    def test_failed_or_uncertain_delivery_returns_failure_exit_code(self) -> None:
        cases = {
            "failed": PackagingEmailDigestRunResult(enabled=True, ready=True, failed=1),
            "uncertain": PackagingEmailDigestRunResult(enabled=True, ready=True, uncertain=1),
            "recovered_unknown": PackagingEmailDigestRunResult(
                enabled=True,
                ready=True,
                recovered_unknown=1,
            ),
            "exhausted_failures": PackagingEmailDigestRunResult(
                enabled=True,
                ready=True,
                exhausted_failures=1,
            ),
            "unresolved_unknown": PackagingEmailDigestRunResult(
                enabled=True,
                ready=True,
                unresolved_unknown=1,
            ),
            "both": PackagingEmailDigestRunResult(
                enabled=True,
                ready=True,
                failed=1,
                uncertain=1,
            ),
        }
        for name, result in cases.items():
            with self.subTest(name=name):
                exit_code, stdout, calls = self._invoke(result)
                self.assertEqual(exit_code, 1)
                expected_payload = {
                    **PackagingEmailEventOutboxRunResult(
                        enabled=result.enabled,
                        ready=result.ready,
                    ).as_payload(),
                    **result.as_payload(),
                }
                expected_payload["email_digest_check_only"] = False
                self.assertEqual(json.loads(stdout), expected_payload)
                self.assertEqual(calls, ["outbox-run", "run"])

    def test_outbox_failure_returns_failure_but_does_not_skip_digest_worker(self) -> None:
        digest_result = PackagingEmailDigestRunResult(enabled=True, ready=True)
        outbox_result = PackagingEmailEventOutboxRunResult(
            enabled=True,
            ready=True,
            failed=1,
            error_code="event_outbox_materialization_failed",
        )

        exit_code, stdout, calls = self._invoke(
            digest_result,
            outbox_result=outbox_result,
        )

        self.assertEqual(exit_code, 1)
        self.assertEqual(calls, ["outbox-run", "run"])
        self.assertEqual(json.loads(stdout)["email_event_outbox_failed"], 1)

    def test_renderer_keeps_dingtalk_and_email_units_independent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-email-reminder-units-") as temp_dir:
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
                    "PORTAL_RUNTIME_DIR": "/var/lib/portal-test",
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

            dingtalk_service_path = output_dir / "portal-test-packaging-reminders.service"
            dingtalk_timer_path = output_dir / "portal-test-packaging-reminders.timer"
            email_service_path = output_dir / "portal-test-packaging-email-reminders.service"
            email_timer_path = output_dir / "portal-test-packaging-email-reminders.timer"
            for path in (
                dingtalk_service_path,
                dingtalk_timer_path,
                email_service_path,
                email_timer_path,
            ):
                self.assertTrue(path.is_file(), path)

            dingtalk_service = dingtalk_service_path.read_text(encoding="utf-8")
            dingtalk_timer = dingtalk_timer_path.read_text(encoding="utf-8")
            email_service = email_service_path.read_text(encoding="utf-8")
            email_timer = email_timer_path.read_text(encoding="utf-8")

            self.assertIn("deploy/run_packaging_reminders.py", dingtalk_service)
            self.assertNotIn("deploy/run_packaging_email_reminders.py", dingtalk_service)
            self.assertIn("Unit=portal-test-packaging-reminders.service", dingtalk_timer)
            self.assertNotIn("Unit=portal-test-packaging-email-reminders.service", dingtalk_timer)

            self.assertIn("deploy/run_packaging_email_reminders.py", email_service)
            self.assertNotIn("deploy/run_packaging_reminders.py", email_service)
            self.assertNotIn("--check", email_service)
            self.assertIn("Unit=portal-test-packaging-email-reminders.service", email_timer)
            self.assertNotIn("Unit=portal-test-packaging-reminders.service", email_timer)
            self.assertIn("OnUnitActiveSec=5min", email_timer)

            self.assertIn("ReadWritePaths=/var/lib/portal-test", dingtalk_service)
            self.assertIn("ReadWritePaths=/var/lib/portal-test", email_service)
            self.assertNotEqual(dingtalk_service, email_service)
            self.assertNotEqual(dingtalk_timer, email_timer)
            self.assertNotRegex(
                dingtalk_service + dingtalk_timer + email_service + email_timer,
                r"__[A-Z0-9_]+__",
            )


if __name__ == "__main__":
    unittest.main()
