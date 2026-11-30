from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from auth_store import count_users, get_user_by_id


ROOT = Path(__file__).resolve().parents[1]


def _run_app_probe(source: str) -> dict[str, object]:
    """Import the global Flask app in a child process to avoid suite pollution."""

    with tempfile.TemporaryDirectory(prefix="local-tools-portal-startup-probe-") as runtime_dir:
        environment = os.environ.copy()
        environment.update(
            {
                "PORTAL_RUNTIME_DIR": runtime_dir,
                "PORTAL_SECRET_KEY": "local-tools-portal-test-key",
                "PORTAL_DINGTALK_BOT_ENABLED": "0",
                "PORTAL_DINGTALK_TEST_BOT_ENABLED": "0",
                "PORTAL_DINGTALK_USAGE_BOT_ENABLED": "0",
                "PORTAL_DINGTALK_TODO_ENABLED": "0",
                "CHANGXIANG_NODE_ROLE": "receiver",
                "CHANGXIANG_AUTO_SYNC": "false",
                "CHANGXIANG_SYNC_PUSH_TOKEN": "",
                "CHANGXIANG_SYNC_PUSH_HMAC_SECRET": "",
            }
        )
        completed = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(source)],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    if completed.returncode != 0:
        raise AssertionError(
            f"startup probe failed ({completed.returncode})\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError("startup probe produced no JSON result")
    return json.loads(lines[-1])


class ApplicationStartupBoundaryIntegrationTests(unittest.TestCase):



    def test_request_guard_contains_no_bootstrap_side_effects(self) -> None:
        result = _run_app_probe(
            """
            import json
            import app as portal_app

            referenced_names = set(portal_app._apply_auth_guard.__code__.co_names)
            forbidden_names = {
                "_ensure_auth_store",
                "_ensure_analytics_db",
                "_ensure_preferences_db",
                "_ensure_changxiang_detail_job_runner_started",
                "_ensure_changxiang_scheduler_started",
                "_ensure_packaging_approval_reminder_scheduler_started",
                "_packaging_approval_maybe_send_due_reviewer_reminders",
            }
            response = portal_app.app.test_client().get("/health")
            print(json.dumps({
                "guard_clean": referenced_names.isdisjoint(forbidden_names),
                "auth_has_users_clean": "_ensure_auth_store" not in portal_app._auth_has_users.__code__.co_names,
                "load_user_clean": "_ensure_auth_store" not in portal_app._load_request_user.__code__.co_names,
                "health_status": response.status_code,
                "worker_health_present": "quality_jobs" in response.get_json().get("workers", {}),
            }))
            """
        )
        self.assertTrue(result["guard_clean"])
        self.assertTrue(result["auth_has_users_clean"])
        self.assertTrue(result["load_user_clean"])
        # Receiver work is configured but bootstrap has intentionally not run;
        # readiness must fail instead of claiming a healthy worker.
        self.assertEqual(result["health_status"], 503)
        self.assertTrue(result["worker_health_present"])

    def test_manual_packaging_reminder_claims_sends_and_finishes_under_one_lock(self) -> None:
        result = _run_app_probe(
            """
            import json
            from contextlib import contextmanager
            from unittest.mock import patch
            import app as portal_app
            from portal_tools.packaging_approval import notifications as reminder_notifications

            calls = {"events": []}

            @contextmanager
            def fake_lock(*, blocking=False):
                calls["blocking"] = blocking
                calls["events"].append("lock_enter")
                try:
                    yield 91
                finally:
                    calls["events"].append("lock_exit")

            def fake_read(*, directory_fd=None):
                calls["read_fd"] = directory_fd
                calls["events"].append("read")
                return {"items": {}}

            def fake_write(state, *, directory_fd=None):
                calls["write_fd"] = directory_fd
                calls["written_items"] = len(state.get("items") or {})
                status = next(iter((state.get("items") or {}).values())).get("last_status")
                calls["events"].append(f"write:{status}")

            def fake_send(eligible_user_ids):
                calls["eligible_user_ids"] = eligible_user_ids
                calls["events"].append("send")
                return {"sent": 1, "skipped": 0, "failed": 0}

            item = {
                "key": "7:11:13",
                "project_id": 7,
                "version_id": 11,
                "user_id": 13,
                "started_at": 1.0,
            }
            with (
                patch.object(reminder_notifications, "_packaging_approval_reminder_process_lock", fake_lock),
                patch.object(reminder_notifications, "_packaging_approval_read_reminder_state", fake_read),
                patch.object(reminder_notifications, "_packaging_approval_write_reminder_state", fake_write),
                patch.object(
                    reminder_notifications,
                    "_packaging_approval_pending_reviewer_reminder_items",
                    return_value=[item],
                ),
                patch.object(reminder_notifications, "_packaging_approval_reminder_slot_index", return_value=3),
                patch.object(reminder_notifications.time, "time", return_value=100.0),
            ):
                counts, marked = portal_app._packaging_approval_send_manual_reviewer_reminder(
                    project_id=7,
                    user_ids=[13],
                    message="manual-test",
                    send_callback=fake_send,
                )
            print(json.dumps({"counts": counts, "marked": marked, **calls}))
            """
        )
        self.assertEqual(result["counts"], {"sent": 1, "skipped": 0, "failed": 0})
        self.assertEqual(result["marked"], 1)
        self.assertTrue(result["blocking"])
        self.assertEqual(result["read_fd"], 91)
        self.assertEqual(result["write_fd"], 91)
        self.assertEqual(result["written_items"], 1)
        self.assertEqual(result["eligible_user_ids"], [13])
        self.assertEqual(
            result["events"],
            ["lock_enter", "read", "write:claimed", "send", "write:sent", "lock_exit"],
        )

    def test_health_worker_identity_is_stable_per_process_and_fork_safe(self) -> None:
        result = _run_app_probe(
            """
            import json
            from unittest.mock import patch
            import app as portal_app

            portal_app.PORTAL_WORKER_INSTANCE_ID = ""
            portal_app.PORTAL_WORKER_INSTANCE_PID = 0
            with (
                patch.object(portal_app.os, "getpid", side_effect=[100, 100, 101]),
                patch.object(portal_app.secrets, "token_hex", side_effect=["worker-a", "worker-b"]),
            ):
                first = portal_app._portal_worker_instance_id()
                repeated = portal_app._portal_worker_instance_id()
                forked = portal_app._portal_worker_instance_id()
            print(json.dumps({"first": first, "repeated": repeated, "forked": forked}))
            """
        )

        self.assertEqual(result["first"], "worker-a")
        self.assertEqual(result["repeated"], "worker-a")
        self.assertEqual(result["forked"], "worker-b")






    def test_uninitialized_auth_reads_do_not_create_or_migrate_a_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "auth" / "users.db"

            self.assertEqual(count_users(db_path, initialize=False), 0)
            self.assertIsNone(get_user_by_id(db_path, 1, initialize=False))

            self.assertFalse(db_path.exists())

    def test_bootstrap_wires_expected_storage_and_worker_steps(self) -> None:
        result = _run_app_probe(
            """
            import json
            import app as portal_app

            print(json.dumps({
                "lock_name": portal_app._APPLICATION_BOOTSTRAP._storage_lock_path.name,
                "storage_names": [step.name for step in portal_app._APPLICATION_BOOTSTRAP._storage_steps],
                "worker_names": [step.name for step in portal_app._APPLICATION_BOOTSTRAP._worker_steps],
            }))
            """
        )
        self.assertEqual(result["lock_name"], ".application-bootstrap.lock")
        self.assertEqual(
            result["storage_names"],
            [
                "purchase_contract_store",
                "ai_images_store",
                "website_content_store",
                "product_workflow_store",
                "shared_files_store",
                "auth_store",
                "analytics_store",
                "site_analytics_store",
                "corporate_analytics_store",
                "preferences_store",
                "changxiang_ai_conversation_store",
                "mailbox_store",
                "ai_sales_development_store",
                "product_matcher_store",
                "packaging_approval_store",
            ],
        )
        self.assertEqual(
            result["worker_names"],
            [
                "product_workflow_notifications",
                "quality_jobs",
                "product_matcher",
            ],
        )

    def test_bootstrap_initializes_packaging_storage_and_directories(self) -> None:
        result = _run_app_probe(
            """
            from contextlib import closing
            import json
            import sqlite3
            import app as portal_app

            portal_app.initialize_application_runtime()
            with closing(sqlite3.connect(portal_app.PACKAGING_APPROVAL_DB_PATH)) as connection:
                tables = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
            print(json.dumps({
                "db_exists": portal_app.PACKAGING_APPROVAL_DB_PATH.exists(),
                "file_dir_exists": portal_app.PACKAGING_APPROVAL_FILE_DIR.is_dir(),
                "attachment_dir_exists": portal_app.PACKAGING_APPROVAL_ATTACHMENT_DIR.is_dir(),
                "preview_dir_exists": portal_app.PACKAGING_APPROVAL_PREVIEW_DIR.is_dir(),
                "projects_table_exists": "packaging_projects" in tables,
                "versions_table_exists": "packaging_versions" in tables,
            }))
            """
        )
        self.assertTrue(result["db_exists"])
        self.assertTrue(result["file_dir_exists"])
        self.assertTrue(result["attachment_dir_exists"])
        self.assertTrue(result["preview_dir_exists"])
        self.assertTrue(result["projects_table_exists"])
        self.assertTrue(result["versions_table_exists"])

    def test_wsgi_initializes_storage_without_starting_worker_services(self) -> None:
        result = _run_app_probe(
            """
            import importlib
            import json
            import sys
            from unittest.mock import patch
            import app as portal_app

            sys.modules.pop("wsgi", None)
            with (
                patch.object(portal_app, "initialize_application_runtime") as initialize_runtime,
                patch.object(portal_app, "start_application_worker_services") as start_workers,
            ):
                importlib.import_module("wsgi")
            print(json.dumps({
                "initialize_calls": initialize_runtime.call_count,
                "worker_calls": start_workers.call_count,
            }))
            """
        )
        self.assertEqual(result["initialize_calls"], 1)
        self.assertEqual(result["worker_calls"], 0)

    def test_gunicorn_worker_hook_uses_unified_worker_startup(self) -> None:
        result = _run_app_probe(
            """
            import importlib.util
            import json
            from pathlib import Path
            from unittest.mock import patch
            import app as portal_app

            config_path = Path("deploy/gunicorn.conf.py")
            spec = importlib.util.spec_from_file_location("portal_gunicorn_test_config", config_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            with patch.object(portal_app, "start_application_worker_services") as start_workers:
                module.post_worker_init(None)
            print(json.dumps({"worker_calls": start_workers.call_count}))
            """
        )
        self.assertEqual(result["worker_calls"], 1)










if __name__ == "__main__":
    unittest.main()
