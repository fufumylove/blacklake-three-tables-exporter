from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

from auth_store import (
    ACCOUNT_TYPE_GUEST,
    ACCOUNT_TYPE_INTERNAL,
    ROLE_ADMIN,
    ROLE_USER,
    active_admin_count,
    create_user,
    delete_user,
    ensure_store,
    get_user_by_id,
    is_user_expired,
    update_user_access_policy,
    update_user_role,
    update_user_status,
)


ROOT = Path(__file__).resolve().parents[1]


_APP_PROBE_PREAMBLE = """
import json
import re
import sqlite3
import time
from unittest.mock import Mock, patch

import auth_store
import app as portal_app
from auth_store import (
    ACCOUNT_TYPE_GUEST,
    ROLE_USER,
    create_user,
    get_user_by_id,
)

portal_app.app.testing = True
"""


def _run_app_probe(source: str) -> dict[str, object]:
    """Run a real app integration probe without sharing runtime or module state."""

    with tempfile.TemporaryDirectory(prefix="local-tools-portal-guest-access-") as runtime_dir:
        environment = os.environ.copy()
        environment.update(
            {
                "PORTAL_RUNTIME_DIR": runtime_dir,
                "PORTAL_SECRET_KEY": "local-tools-portal-guest-access-test-key",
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
            [
                sys.executable,
                "-c",
                textwrap.dedent(_APP_PROBE_PREAMBLE) + "\n" + textwrap.dedent(source),
            ],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )

    if completed.returncode != 0:
        raise AssertionError(
            f"guest app probe failed ({completed.returncode})\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

    for line in reversed(completed.stdout.splitlines()):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    raise AssertionError(
        "guest app probe produced no JSON result\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )


class GuestAuthStoreTests(unittest.TestCase):
    def test_blank_persisted_account_type_is_invalid_instead_of_internal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guest-auth-blank-type-") as tmpdir:
            db_path = Path(tmpdir) / "users.db"
            user = create_user(
                db_path,
                username="blank-account-type",
                password="internal-password",
                role=ROLE_USER,
            )
            with sqlite3.connect(db_path) as connection:
                connection.execute(
                    "UPDATE users SET account_type = '' WHERE id = ?",
                    (int(user["id"]),),
                )

            corrupted = get_user_by_id(db_path, int(user["id"]))

            self.assertEqual(corrupted["account_type"], "")
            self.assertTrue(is_user_expired(corrupted))

    def test_concurrent_admin_deactivation_cannot_remove_every_active_admin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guest-auth-admin-race-") as tmpdir:
            db_path = Path(tmpdir) / "users.db"
            admins = [
                create_user(
                    db_path,
                    username=f"race-admin-{index}",
                    password="admin-password",
                    role=ROLE_ADMIN,
                )
                for index in range(2)
            ]
            barrier = threading.Barrier(3)
            failures: list[str] = []

            def deactivate(user_id: int) -> None:
                barrier.wait()
                try:
                    update_user_status(db_path, user_id, False)
                except ValueError as exc:
                    failures.append(str(exc))

            threads = [
                threading.Thread(target=deactivate, args=(int(user["id"]),))
                for user in admins
            ]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=10)

            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(active_admin_count(db_path), 1)
            self.assertEqual(len(failures), 1)
            self.assertIn("至少需要保留一个启用状态的管理员账号", failures[0])

    def test_role_and_guest_policy_race_cannot_persist_guest_admin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guest-auth-role-race-") as tmpdir:
            db_path = Path(tmpdir) / "users.db"
            create_user(
                db_path,
                username="race-keeper-admin",
                password="admin-password",
                role=ROLE_ADMIN,
            )
            target = create_user(
                db_path,
                username="race-policy-target",
                password="internal-password",
                role=ROLE_USER,
            )
            barrier = threading.Barrier(3)
            failures: list[str] = []

            def promote() -> None:
                barrier.wait()
                try:
                    update_user_role(db_path, int(target["id"]), ROLE_ADMIN)
                except ValueError as exc:
                    failures.append(str(exc))

            def convert_to_guest() -> None:
                barrier.wait()
                try:
                    update_user_access_policy(
                        db_path,
                        int(target["id"]),
                        role=ROLE_USER,
                        account_type=ACCOUNT_TYPE_GUEST,
                        expires_at=time.time() + 3600,
                        allowed_tool_keys=("official:customs",),
                    )
                except ValueError as exc:
                    failures.append(str(exc))

            threads = [threading.Thread(target=promote), threading.Thread(target=convert_to_guest)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=10)

            self.assertTrue(all(not thread.is_alive() for thread in threads))
            stored = get_user_by_id(db_path, int(target["id"]))
            self.assertFalse(
                stored["account_type"] == ACCOUNT_TYPE_GUEST
                and stored["role"] == ROLE_ADMIN
            )

    def test_store_mutations_cannot_remove_the_last_active_admin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guest-auth-last-admin-") as tmpdir:
            db_path = Path(tmpdir) / "users.db"
            admin = create_user(
                db_path,
                username="last-admin",
                password="admin-password",
                role=ROLE_ADMIN,
            )

            with self.assertRaisesRegex(ValueError, "至少需要保留一个"):
                update_user_status(db_path, int(admin["id"]), False)
            with self.assertRaisesRegex(ValueError, "至少需要保留一个"):
                update_user_role(db_path, int(admin["id"]), ROLE_USER)
            with self.assertRaisesRegex(ValueError, "至少需要保留一个"):
                update_user_access_policy(
                    db_path,
                    int(admin["id"]),
                    role=ROLE_USER,
                    account_type=ACCOUNT_TYPE_INTERNAL,
                )
            with self.assertRaisesRegex(ValueError, "至少需要保留一个"):
                delete_user(db_path, int(admin["id"]))

            self.assertEqual(active_admin_count(db_path), 1)

    def test_legacy_database_migration_preserves_existing_user_as_internal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guest-auth-legacy-") as tmpdir:
            db_path = Path(tmpdir) / "users.db"
            now = time.time()
            with sqlite3.connect(db_path) as connection:
                connection.execute(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        display_name TEXT NOT NULL DEFAULT '',
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'user',
                        is_active INTEGER NOT NULL DEFAULT 1,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        last_login_at REAL
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO users (
                        username, display_name, password_hash, role, is_active,
                        created_at, updated_at, last_login_at
                    )
                    VALUES (?, ?, ?, ?, 1, ?, ?, NULL)
                    """,
                    ("legacy-user", "Legacy User", "unused-hash", ROLE_USER, now, now),
                )

            ensure_store(db_path)
            migrated = get_user_by_id(db_path, 1)

            self.assertIsNotNone(migrated)
            self.assertEqual(migrated["username"], "legacy-user")
            self.assertEqual(migrated["role"], ROLE_USER)
            self.assertEqual(migrated["account_type"], ACCOUNT_TYPE_INTERNAL)
            self.assertIsNone(migrated["expires_at"])
            self.assertEqual(migrated["allowed_tool_keys"], [])
            with sqlite3.connect(db_path) as connection:
                columns = {
                    str(row[1])
                    for row in connection.execute("PRAGMA table_info(users)").fetchall()
                }
                permission_count = connection.execute(
                    "SELECT COUNT(*) FROM guest_tool_permissions"
                ).fetchone()[0]
            self.assertTrue({"account_type", "expires_at"}.issubset(columns))
            self.assertEqual(permission_count, 0)

    def test_guest_create_update_and_convert_to_internal_are_persisted_atomically(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guest-auth-policy-") as tmpdir:
            db_path = Path(tmpdir) / "users.db"
            first_expiry = time.time() + 3600
            created = create_user(
                db_path,
                username="guest-policy",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=first_expiry,
                allowed_tool_keys=("official:customs", "script:demo", "official:customs"),
            )

            self.assertEqual(created["account_type"], ACCOUNT_TYPE_GUEST)
            self.assertEqual(created["expires_at"], first_expiry)
            self.assertEqual(
                created["allowed_tool_keys"],
                ["official:customs", "script:demo"],
            )

            second_expiry = time.time() + 7200
            updated = update_user_access_policy(
                db_path,
                int(created["id"]),
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=second_expiry,
                allowed_tool_keys=("official:domestic", "script:second"),
            )
            self.assertEqual(updated["account_type"], ACCOUNT_TYPE_GUEST)
            self.assertEqual(updated["expires_at"], second_expiry)
            self.assertEqual(
                updated["allowed_tool_keys"],
                ["official:domestic", "script:second"],
            )

            internal = update_user_access_policy(
                db_path,
                int(created["id"]),
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_INTERNAL,
                expires_at=time.time() + 10_000,
                allowed_tool_keys=("official:assistant",),
            )
            self.assertEqual(internal["account_type"], ACCOUNT_TYPE_INTERNAL)
            self.assertIsNone(internal["expires_at"])
            self.assertEqual(internal["allowed_tool_keys"], [])
            with sqlite3.connect(db_path) as connection:
                permission_count = connection.execute(
                    "SELECT COUNT(*) FROM guest_tool_permissions WHERE user_id = ?",
                    (int(created["id"]),),
                ).fetchone()[0]
            self.assertEqual(permission_count, 0)

    def test_invalid_guest_policies_are_rejected_for_create_and_update(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guest-auth-invalid-") as tmpdir:
            db_path = Path(tmpdir) / "users.db"
            valid_expiry = time.time() + 3600
            invalid_cases = (
                ("nan", ROLE_USER, float("nan"), ("official:customs",)),
                ("inf", ROLE_USER, float("inf"), ("official:customs",)),
                ("past", ROLE_USER, time.time() - 1, ("official:customs",)),
                ("admin", ROLE_ADMIN, valid_expiry, ("official:customs",)),
                ("empty", ROLE_USER, valid_expiry, ()),
            )

            for label, role, expires_at, keys in invalid_cases:
                with self.subTest(operation="create", case=label):
                    with self.assertRaises(ValueError):
                        create_user(
                            db_path,
                            username=f"invalid-{label}",
                            password="guest-password",
                            role=role,
                            account_type=ACCOUNT_TYPE_GUEST,
                            expires_at=expires_at,
                            allowed_tool_keys=keys,
                        )

            valid = create_user(
                db_path,
                username="valid-before-invalid-update",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=valid_expiry,
                allowed_tool_keys=("official:customs",),
            )
            for label, role, expires_at, keys in invalid_cases:
                with self.subTest(operation="update", case=label):
                    with self.assertRaises(ValueError):
                        update_user_access_policy(
                            db_path,
                            int(valid["id"]),
                            role=role,
                            account_type=ACCOUNT_TYPE_GUEST,
                            expires_at=expires_at,
                            allowed_tool_keys=keys,
                        )
                    unchanged = get_user_by_id(db_path, int(valid["id"]))
                    self.assertEqual(unchanged["account_type"], ACCOUNT_TYPE_GUEST)
                    self.assertEqual(unchanged["expires_at"], valid_expiry)
                    self.assertEqual(unchanged["allowed_tool_keys"], ["official:customs"])

    def test_guest_expiration_is_fail_closed_at_the_exact_boundary(self) -> None:
        expires_at = time.time() + 60
        guest = {
            "account_type": ACCOUNT_TYPE_GUEST,
            "expires_at": expires_at,
        }

        self.assertFalse(is_user_expired(guest, now=expires_at - 0.001))
        self.assertTrue(is_user_expired(guest, now=expires_at))
        self.assertTrue(is_user_expired(guest, now=expires_at + 0.001))
        self.assertTrue(
            is_user_expired(
                {"account_type": ACCOUNT_TYPE_GUEST, "expires_at": float("nan")},
                now=expires_at,
            )
        )


class GuestPortalIntegrationTests(unittest.TestCase):
    def test_admin_can_create_guest_with_expiry_and_validated_fixed_tools(self) -> None:
        result = _run_app_probe(
            """
            from datetime import datetime
            from zoneinfo import ZoneInfo

            admin = create_user(
                portal_app.AUTH_DB_PATH,
                username="guest-manager",
                password="admin-password",
                role="admin",
            )
            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(admin["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

            expiry = time.time() + 7200
            expiry_input = datetime.fromtimestamp(
                expiry,
                tz=ZoneInfo("Asia/Shanghai"),
            ).strftime("%Y-%m-%dT%H:%M")
            admin_url = f"{portal_app.ADMIN_CONSOLE_PATH}/users"
            created_response = client.post(
                admin_url,
                data={
                    "action": "create_user",
                    "username": "managed-guest",
                    "password": "guest-password",
                    "password_confirm": "guest-password",
                    "account_type": "guest",
                    "role": "admin",
                    "expires_at": expiry_input,
                    "allowed_tool_keys": ["official:customs"],
                },
            )
            forged_response = client.post(
                admin_url,
                data={
                    "action": "create_user",
                    "username": "forged-guest",
                    "password": "guest-password",
                    "password_confirm": "guest-password",
                    "account_type": "guest",
                    "role": "user",
                    "expires_at": expiry_input,
                    "allowed_tool_keys": ["official:not-a-real-tool"],
                },
            )
            managed = auth_store.get_user_by_username(
                portal_app.AUTH_DB_PATH,
                "managed-guest",
            )
            forged = auth_store.get_user_by_username(
                portal_app.AUTH_DB_PATH,
                "forged-guest",
            )
            page = client.get(admin_url)
            print(json.dumps({
                "created_status": created_response.status_code,
                "forged_status": forged_response.status_code,
                "managed_type": managed.get("account_type") if managed else None,
                "managed_role": managed.get("role") if managed else None,
                "managed_tools": managed.get("allowed_tool_keys") if managed else None,
                "managed_expiry_future": bool(managed and float(managed.get("expires_at") or 0) > time.time()),
                "forged_exists": forged is not None,
                "page_status": page.status_code,
                "page_has_guest_controls": "游客到期时间（上海时间）" in page.get_data(as_text=True),
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["created_status"], 302)
        self.assertEqual(result["forged_status"], 302)
        self.assertEqual(result["managed_type"], ACCOUNT_TYPE_GUEST)
        self.assertEqual(result["managed_role"], ROLE_USER)
        self.assertEqual(result["managed_tools"], ["official:customs"])
        self.assertTrue(result["managed_expiry_future"])
        self.assertFalse(result["forged_exists"])
        self.assertEqual(result["page_status"], 200)
        self.assertTrue(result["page_has_guest_controls"])

    def test_companion_route_inventory_has_explicit_tool_ownership(self) -> None:
        result = _run_app_probe(
            """
            from portal_tools.guest_endpoint_owners import (
                EXTRA_TOOL_ENDPOINTS,
                TOOL_ROUTE_REVIEW_PREFIXES,
            )

            def path_matches_prefix(path, prefix):
                normalized = str(prefix).rstrip("/") or "/"
                return path == normalized or path.startswith(f"{normalized}/")

            ownership = portal_app._guest_endpoint_catalog_keys()
            # Finance and source-sync review routes intentionally have no guest grant.
            # Record that decision without broadening access to payment data.
            internal_only = {
                "materials_erp_q8_sync": "/materials-erp/v2/q8-sync",
                "materials_erp_v2_purchase_plans": "/materials-erp/v2/purchase/plans",
                "materials_erp_v2_payments": "/materials-erp/v2/purchase/payments",
                "materials_erp_v2_payment_create": "/materials-erp/v2/purchase/payments/new",
                "materials_erp_v2_payment_detail": "/materials-erp/v2/purchase/payments/1",
            }
            guest = create_user(
                portal_app.AUTH_DB_PATH, username="payment-denial-probe",
                password="guest-test-password", role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST, expires_at=time.time() + 3600,
                allowed_tool_keys=("official:materials_erp",),
            )
            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(guest["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
            internal_denials = {
                endpoint: client.get(path, content_type="application/json").status_code
                for endpoint, path in internal_only.items()
            }
            registered_endpoints = {
                rule.endpoint for rule in portal_app.app.url_map.iter_rules()
            }
            dead_endpoints = sorted(
                endpoint
                for endpoints in EXTRA_TOOL_ENDPOINTS.values()
                for endpoint in endpoints
                if endpoint not in registered_endpoints
            )
            review_prefixes = sorted(
                (
                    (prefix, f"official:{tool_id}")
                    for tool_id, prefixes in TOOL_ROUTE_REVIEW_PREFIXES.items()
                    for prefix in prefixes
                ),
                key=lambda item: len(item[0]),
                reverse=True,
            )
            failures = []
            for rule in portal_app.app.url_map.iter_rules():
                if rule.endpoint in internal_only:
                    if rule.endpoint in ownership:
                        failures.append({"unexpected_guest_grant": rule.endpoint})
                    continue
                if (
                    rule.endpoint in portal_app.AUTH_EXEMPT_ENDPOINTS
                    or rule.endpoint in portal_app.MACHINE_AUTH_ENDPOINTS
                ):
                    continue
                for prefix, expected_key in review_prefixes:
                    if path_matches_prefix(rule.rule, prefix):
                        actual_key = ownership.get(rule.endpoint, "")
                        if actual_key != expected_key:
                            failures.append({
                                "endpoint": rule.endpoint,
                                "rule": rule.rule,
                                "expected": expected_key,
                                "actual": actual_key,
                            })
                        break
            print(json.dumps({
                "failures": failures,
                "dead_endpoints": dead_endpoints,
                "internal_denials": internal_denials,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["failures"], [])
        self.assertEqual(result["dead_endpoints"], [])
        self.assertEqual(result["internal_denials"], {
            "materials_erp_q8_sync": 403,
            "materials_erp_v2_purchase_plans": 403,
            "materials_erp_v2_payments": 403,
            "materials_erp_v2_payment_create": 403,
            "materials_erp_v2_payment_detail": 403,
        })


    def test_new_route_inside_known_tool_prefix_is_denied_until_explicitly_registered(self) -> None:
        result = _run_app_probe(
            """
            guest = create_user(
                portal_app.AUTH_DB_PATH,
                username="future-route-guest",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=time.time() + 3600,
                allowed_tool_keys=("official:product_library",),
            )
            calls = {"future_route": 0}
            def future_route():
                calls["future_route"] += 1
                return "future export"
            portal_app.app.add_url_rule(
                "/product-library/red-team-future-admin-export",
                endpoint="red_team_future_product_export",
                view_func=future_route,
                methods=["GET"],
            )

            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(guest["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
            response = client.get("/product-library/red-team-future-admin-export")
            print(json.dumps({
                "status": response.status_code,
                "location": response.headers.get("Location", ""),
                "calls": calls,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["status"], 302)
        self.assertEqual(result["location"], "/")
        self.assertEqual(result["calls"], {"future_route": 0})

    def test_corrupted_guest_admin_configuration_cannot_start_a_session(self) -> None:
        result = _run_app_probe(
            """
            guest = create_user(
                portal_app.AUTH_DB_PATH,
                username="corrupted-guest-admin",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=time.time() + 3600,
                allowed_tool_keys=("official:customs",),
            )
            with sqlite3.connect(portal_app.AUTH_DB_PATH) as connection:
                connection.execute(
                    "UPDATE users SET role = 'admin' WHERE id = ?",
                    (int(guest["id"]),),
                )

            client = portal_app.app.test_client()
            response = client.post(
                "/login",
                data={"username": "corrupted-guest-admin", "password": "guest-password"},
            )
            with client.session_transaction() as browser_session:
                has_user_id = portal_app.AUTH_SESSION_USER_ID_KEY in browser_session
                has_login_at = portal_app.AUTH_SESSION_LOGIN_AT_KEY in browser_session
            print(json.dumps({
                "status": response.status_code,
                "has_message": "这个账号的访问配置无效，请联系管理员。" in response.get_data(as_text=True),
                "has_user_id": has_user_id,
                "has_login_at": has_login_at,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["status"], 200)
        self.assertTrue(result["has_message"])
        self.assertFalse(result["has_user_id"])
        self.assertFalse(result["has_login_at"])

    def test_expired_guest_login_shows_message_without_writing_auth_session(self) -> None:
        result = _run_app_probe(
            """
            guest = create_user(
                portal_app.AUTH_DB_PATH,
                username="expired-login-guest",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=time.time() + 3600,
                allowed_tool_keys=("official:customs",),
            )
            with sqlite3.connect(portal_app.AUTH_DB_PATH) as connection:
                connection.execute(
                    "UPDATE users SET expires_at = ? WHERE id = ?",
                    (time.time() - 1, int(guest["id"])),
                )

            client = portal_app.app.test_client()
            response = client.post(
                "/login",
                data={"username": "expired-login-guest", "password": "guest-password"},
            )
            with client.session_transaction() as browser_session:
                has_user_id = portal_app.AUTH_SESSION_USER_ID_KEY in browser_session
                has_login_at = portal_app.AUTH_SESSION_LOGIN_AT_KEY in browser_session
            stored = get_user_by_id(portal_app.AUTH_DB_PATH, int(guest["id"]))
            print(json.dumps({
                "status": response.status_code,
                "has_message": "这个游客账号已过期，请联系管理员。" in response.get_data(as_text=True),
                "has_user_id": has_user_id,
                "has_login_at": has_login_at,
                "last_login_at": stored.get("last_login_at"),
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["status"], 200)
        self.assertTrue(result["has_message"])
        self.assertFalse(result["has_user_id"])
        self.assertFalse(result["has_login_at"])
        self.assertIsNone(result["last_login_at"])

    def test_logged_in_guest_is_cleared_on_the_first_request_at_expiry(self) -> None:
        result = _run_app_probe(
            """
            expires_at = time.time() + 3600
            guest = create_user(
                portal_app.AUTH_DB_PATH,
                username="boundary-session-guest",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=expires_at,
                allowed_tool_keys=("official:customs",),
            )
            calls = {"tool_page": 0}
            def tool_page(tool_id):
                calls["tool_page"] += 1
                return f"tool:{tool_id}"
            portal_app.app.view_functions["tool_page"] = tool_page

            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(guest["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
                browser_session[portal_app.SALARY_RECONCILE_SESSION_KEY] = "a" * 24

            with patch.object(
                portal_app,
                "is_user_expired",
                side_effect=lambda user: auth_store.is_user_expired(user, now=expires_at - 0.001),
            ):
                before = client.get("/tools/customs")
            with patch.object(
                portal_app,
                "is_user_expired",
                side_effect=lambda user: auth_store.is_user_expired(user, now=expires_at),
            ):
                boundary = client.get("/tools/customs")

            with client.session_transaction() as browser_session:
                has_user_id = portal_app.AUTH_SESSION_USER_ID_KEY in browser_session
                has_login_at = portal_app.AUTH_SESSION_LOGIN_AT_KEY in browser_session
                has_salary_job = portal_app.SALARY_RECONCILE_SESSION_KEY in browser_session
            print(json.dumps({
                "before_status": before.status_code,
                "boundary_status": boundary.status_code,
                "boundary_location": boundary.headers.get("Location", ""),
                "has_user_id": has_user_id,
                "has_login_at": has_login_at,
                "has_salary_job": has_salary_job,
                "calls": calls,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["before_status"], 200)
        self.assertEqual(result["boundary_status"], 302)
        self.assertTrue(str(result["boundary_location"]).startswith("/login"))
        self.assertFalse(result["has_user_id"])
        self.assertFalse(result["has_login_at"])
        self.assertFalse(result["has_salary_job"])
        self.assertEqual(result["calls"], {"tool_page": 1})

    def test_guest_home_only_renders_granted_tool_and_hides_employee_surfaces(self) -> None:
        result = _run_app_probe(
            """
            guest = create_user(
                portal_app.AUTH_DB_PATH,
                username="home-guest",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=time.time() + 3600,
                allowed_tool_keys=("official:customs",),
            )
            portal_app._script_directory = lambda: {
                "entries": [],
                "groups": [],
                "summary": {"total": 0, "ready": 0, "host": 0, "support": 0},
                "by_id": {},
                "manifest_errors": [],
            }
            assistant_view = Mock(side_effect=AssertionError("assistant view must stay hidden"))
            packaging_view = Mock(side_effect=AssertionError("packaging todo must stay hidden"))
            portal_app._assistant_view_model = assistant_view
            portal_app._packaging_approval_personal_todo_home_view = packaging_view

            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(guest["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()
            response = client.get("/")
            html = response.get_data(as_text=True)
            catalog_keys = sorted(set(re.findall(r'data-catalog-key="([^"]+)"', html)))
            print(json.dumps({
                "status": response.status_code,
                "catalog_keys": catalog_keys,
                "has_customs": "海关单汇总" in html,
                "has_domestic": "国内发票汇总" in html,
                "has_assistant_form": "portal-ai-entry-form" in html or "portal-ai-form" in html,
                "has_assistant_route": "/tools/assistant" in html,
                "has_packaging_todo": "portal-rail-card-todo" in html or "包装待办" in html,
                "has_packaging_route": "/packaging-approval" in html,
                "has_workbench_route": "/account/workbench" in html,
                "assistant_calls": assistant_view.call_count,
                "packaging_calls": packaging_view.call_count,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["status"], 200)
        self.assertEqual(result["catalog_keys"], ["official:customs"])
        self.assertTrue(result["has_customs"])
        self.assertFalse(result["has_domestic"])
        self.assertFalse(result["has_assistant_form"])
        self.assertFalse(result["has_assistant_route"])
        self.assertFalse(result["has_packaging_todo"])
        self.assertFalse(result["has_packaging_route"])
        self.assertFalse(result["has_workbench_route"])
        self.assertEqual(result["assistant_calls"], 0)
        self.assertEqual(result["packaging_calls"], 0)

    def test_guest_allowed_routes_reach_views_and_denied_routes_stop_before_business(self) -> None:
        result = _run_app_probe(
            """
            guest = create_user(
                portal_app.AUTH_DB_PATH,
                username="route-guest",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=time.time() + 3600,
                allowed_tool_keys=("official:customs",),
            )
            calls = {
                "allowed_page": 0,
                "allowed_run": 0,
                "denied_page": 0,
                "denied_run": 0,
                "denied_api": 0,
                "unknown_api": 0,
            }

            def tool_page(tool_id):
                label = "allowed_page" if tool_id == "customs" else "denied_page"
                calls[label] += 1
                return f"page:{tool_id}"
            def allowed_run():
                calls["allowed_run"] += 1
                return "customs-run"
            def denied_run():
                calls["denied_run"] += 1
                return "domestic-run"
            def denied_api():
                calls["denied_api"] += 1
                return {"ok": True}
            def unknown_api():
                calls["unknown_api"] += 1
                return {"ok": True}

            portal_app.app.view_functions["tool_page"] = tool_page
            portal_app.app.view_functions["run_customs"] = allowed_run
            portal_app.app.view_functions["run_domestic"] = denied_run
            portal_app.app.view_functions["label_split_index"] = denied_api
            portal_app.app.add_url_rule(
                "/api/guest-unknown",
                endpoint="guest_unknown_api",
                view_func=unknown_api,
                methods=["POST"],
            )

            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(guest["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

            allowed_page = client.get("/tools/customs")
            allowed_run_response = client.post("/run/customs")
            denied_page = client.get("/tools/domestic")
            denied_run_response = client.post("/run/domestic")
            denied_api_response = client.post("/api/label-split/index", json={})
            unknown_api_response = client.post("/api/guest-unknown", json={})
            print(json.dumps({
                "allowed_page": allowed_page.status_code,
                "allowed_run": allowed_run_response.status_code,
                "denied_page": denied_page.status_code,
                "denied_page_location": denied_page.headers.get("Location", ""),
                "denied_run": denied_run_response.status_code,
                "denied_api": denied_api_response.status_code,
                "denied_api_payload": denied_api_response.get_json(),
                "unknown_api": unknown_api_response.status_code,
                "unknown_api_payload": unknown_api_response.get_json(),
                "calls": calls,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["allowed_page"], 200)
        self.assertEqual(result["allowed_run"], 200)
        self.assertEqual(result["denied_page"], 302)
        self.assertEqual(result["denied_page_location"], "/")
        self.assertEqual(result["denied_run"], 403)
        self.assertEqual(result["denied_api"], 403)
        self.assertFalse(result["denied_api_payload"]["ok"])
        self.assertEqual(result["unknown_api"], 403)
        self.assertFalse(result["unknown_api_payload"]["ok"])
        self.assertEqual(
            result["calls"],
            {
                "allowed_page": 1,
                "allowed_run": 1,
                "denied_page": 0,
                "denied_run": 0,
                "denied_api": 0,
                "unknown_api": 0,
            },
        )

    def test_internal_user_is_not_restricted_by_guest_route_policy(self) -> None:
        result = _run_app_probe(
            """
            user = create_user(
                portal_app.AUTH_DB_PATH,
                username="internal-route-user",
                password="internal-password",
                role=ROLE_USER,
            )
            calls = {"tool_page": 0, "run": 0, "unknown": 0}
            def tool_page(tool_id):
                calls["tool_page"] += 1
                return f"page:{tool_id}"
            def run():
                calls["run"] += 1
                return "run"
            def unknown():
                calls["unknown"] += 1
                return {"ok": True}

            portal_app.app.view_functions["tool_page"] = tool_page
            portal_app.app.view_functions["run_domestic"] = run
            portal_app.app.add_url_rule(
                "/api/internal-unknown",
                endpoint="internal_unknown_api",
                view_func=unknown,
                methods=["POST"],
            )
            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(user["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

            page_response = client.get("/tools/domestic")
            run_response = client.post("/run/domestic")
            unknown_response = client.post("/api/internal-unknown", json={})
            print(json.dumps({
                "page": page_response.status_code,
                "run": run_response.status_code,
                "unknown": unknown_response.status_code,
                "calls": calls,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["page"], 200)
        self.assertEqual(result["run"], 200)
        self.assertEqual(result["unknown"], 200)
        self.assertEqual(result["calls"], {"tool_page": 1, "run": 1, "unknown": 1})

    def test_dynamic_script_grant_controls_catalog_page_and_run_route(self) -> None:
        result = _run_app_probe(
            """
            script_id = "dynamic-demo"
            guest = create_user(
                portal_app.AUTH_DB_PATH,
                username="dynamic-script-guest",
                password="guest-password",
                role=ROLE_USER,
                account_type=ACCOUNT_TYPE_GUEST,
                expires_at=time.time() + 3600,
                allowed_tool_keys=(f"script:{script_id}",),
            )
            script = {
                "id": script_id,
                "name": "动态游客脚本",
                "status_key": "ready",
                "tool_id": "",
                "department_id": "finance",
                "department_name": "财务",
                "subsection_id": "",
                "subsection_name": "",
                "relative_path": "dynamic-demo.py",
                "filename": "dynamic-demo.py",
                "note": "游客动态脚本测试",
                "adapter": {
                    "runnable": True,
                    "kind": "python",
                    "summary": "动态脚本摘要",
                    "fields": [],
                    "mode_label": "网页运行",
                    "action_label": "开始运行",
                },
            }
            script_directory = {
                "entries": [script],
                "groups": [{
                    "name": "根目录",
                    "count": 1,
                    "online_count": 1,
                    "scripts": [script],
                }],
                "summary": {"total": 1, "ready": 1, "host": 0, "support": 0},
                "by_id": {script_id: script},
                "manifest_errors": [],
            }
            portal_app._script_directory = lambda: script_directory
            calls = {"allowed_page": 0, "allowed_run": 0, "denied_page": 0, "denied_run": 0}
            def script_page(script_id):
                label = "allowed_page" if script_id == "dynamic-demo" else "denied_page"
                calls[label] += 1
                return f"script:{script_id}"
            def script_run(script_id):
                label = "allowed_run" if script_id == "dynamic-demo" else "denied_run"
                calls[label] += 1
                return f"run:{script_id}"
            portal_app.app.view_functions["script_tool_page"] = script_page
            portal_app.app.view_functions["run_script_tool"] = script_run

            client = portal_app.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session[portal_app.AUTH_SESSION_USER_ID_KEY] = int(guest["id"])
                browser_session[portal_app.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

            home = client.get("/")
            html = home.get_data(as_text=True)
            catalog_keys = sorted(set(re.findall(r'data-catalog-key="([^"]+)"', html)))
            allowed_page = client.get(f"/script-tools/{script_id}")
            allowed_run = client.post(f"/script-tools/{script_id}/run")
            denied_page = client.get("/script-tools/other-script")
            denied_run = client.post("/script-tools/other-script/run")
            print(json.dumps({
                "home": home.status_code,
                "catalog_keys": catalog_keys,
                "has_script_name": "动态游客脚本" in html,
                "allowed_page": allowed_page.status_code,
                "allowed_run": allowed_run.status_code,
                "denied_page": denied_page.status_code,
                "denied_run": denied_run.status_code,
                "calls": calls,
            }, ensure_ascii=False))
            """
        )

        self.assertEqual(result["home"], 200)
        self.assertEqual(result["catalog_keys"], ["script:dynamic-demo"])
        self.assertTrue(result["has_script_name"])
        self.assertEqual(result["allowed_page"], 200)
        self.assertEqual(result["allowed_run"], 200)
        self.assertEqual(result["denied_page"], 302)
        self.assertEqual(result["denied_run"], 403)
        self.assertEqual(
            result["calls"],
            {"allowed_page": 1, "allowed_run": 1, "denied_page": 0, "denied_run": 0},
        )


if __name__ == "__main__":
    unittest.main()
