from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from deploy import validate_server_env


class ServerEnvContractTests(unittest.TestCase):
    def _write_env(self, root: Path, **overrides: str) -> Path:
        values = {
            "PORTAL_RUNTIME_DIR": "/var/lib/local-tools-portal",
            "PORTAL_SECRET_KEY": "portal-secret-abcdefghijklmnopqrstuvwxyz-123456",
            "PORTAL_PUBLIC_BASE_URL": "https://tools.example.test",
            "PORTAL_TRUST_PROXY": "true",
            "GUNICORN_BIND": "127.0.0.1:8765",
            "GUNICORN_WORKERS": "2",
            "CHANGXIANG_NODE_ROLE": "receiver",
            "CHANGXIANG_AUTO_SYNC": "false",
            "CHANGXIANG_SYNC_YEAR": "",
            "CHANGXIANG_SYNC_PUSH_AUTH_MODE": "hmac",
            "CHANGXIANG_SYNC_PUSH_TOKEN": "",
            "CHANGXIANG_SYNC_PUSH_HMAC_SECRET": "push-secret-abcdefghijklmnopqrstuvwxyz-123456",
            "CHANGXIANG_DOCUMENT_HMAC_KEY": "document-secret-abcdefghijklmnopqrstuvwxyz-123456",
            "PORTAL_MAILBOX_ENABLED": "false",
            "PORTAL_MAILBOX_CREDENTIAL_KEY": "",
            "PORTAL_MAILBOX_ALLOWED_DOMAINS": "orientgrow.com",
            "PORTAL_MAILBOX_IMAP_HOST": "imap.263.net",
            "PORTAL_MAILBOX_IMAP_PORT": "993",
            "PORTAL_MAILBOX_SMTP_HOST": "smtp.263.net",
            "PORTAL_MAILBOX_SMTP_PORT": "465",
            "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "false",
            "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "false",
            "PORTAL_PACKAGING_EMAIL_SENDER_USER_ID": "0",
        }
        values.update(overrides)
        env_file = root / "server.env"
        env_file.write_text(
            "".join(f"{key}={value}\n" for key, value in values.items()),
            encoding="utf-8",
        )
        return env_file

    def test_valid_receiver_environment_passes_without_printing_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = self._write_env(Path(tmpdir))
            self.assertEqual(validate_server_env.validate_server_env(env_file), [])
            self.assertEqual(validate_server_env.main([str(env_file)]), 0)

    def test_receiver_security_contract_fails_closed(self) -> None:
        cases = {
            "wrong_runtime": {"PORTAL_RUNTIME_DIR": "/tmp/runtime"},
            "sender": {"CHANGXIANG_NODE_ROLE": "sender"},
            "auto_sync": {"CHANGXIANG_AUTO_SYNC": "true"},
            "bearer": {"CHANGXIANG_SYNC_PUSH_AUTH_MODE": "bearer"},
            "legacy_token": {"CHANGXIANG_SYNC_PUSH_TOKEN": "legacy-token"},
            "year_filter": {"CHANGXIANG_SYNC_YEAR": "2026"},
            "short_push_key": {"CHANGXIANG_SYNC_PUSH_HMAC_SECRET": "short"},
            "short_document_key": {"CHANGXIANG_DOCUMENT_HMAC_KEY": "short"},
            "shared_hmac_key": {
                "CHANGXIANG_DOCUMENT_HMAC_KEY": "push-secret-abcdefghijklmnopqrstuvwxyz-123456"
            },
            "shared_portal_push_key": {
                "PORTAL_SECRET_KEY": "push-secret-abcdefghijklmnopqrstuvwxyz-123456"
            },
            "mailbox_flag_missing": {"PORTAL_MAILBOX_ENABLED": ""},
            "mailbox_flag_invalid": {"PORTAL_MAILBOX_ENABLED": "sometimes"},
            "mailbox_enabled_without_key": {"PORTAL_MAILBOX_ENABLED": "true"},
            "mailbox_enabled_invalid_key": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "not-a-fernet-key",
            },
            "mailbox_key_reuses_session": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_SECRET_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
            },
            "mailbox_wrong_domain": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "PORTAL_MAILBOX_ALLOWED_DOMAINS": "example.com",
            },
            "mailbox_wrong_imap_host": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "PORTAL_MAILBOX_IMAP_HOST": "imap.example.com",
            },
            "mailbox_wrong_smtp_port": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "PORTAL_MAILBOX_SMTP_PORT": "587",
            },
            "mailbox_without_trusted_proxy": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "PORTAL_TRUST_PROXY": "false",
            },
            "mailbox_with_public_gunicorn_bind": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "GUNICORN_BIND": "0.0.0.0:8765",
            },
            "mailbox_with_multiple_gunicorn_binds": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "GUNICORN_BIND": "127.0.0.1:8765,0.0.0.0:8766",
            },
            "packaging_email_flag_invalid": {
                "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "sometimes",
            },
            "packaging_legacy_email_flag_missing": {
                "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "",
            },
            "packaging_legacy_email_flag_true": {
                "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED": "true",
            },
            "packaging_hourly_email_flag_missing": {
                "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "",
            },
            "packaging_hourly_email_flag_invalid": {
                "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "sometimes",
            },
            "packaging_email_without_mailbox": {
                "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "true",
                "PORTAL_PACKAGING_EMAIL_SENDER_USER_ID": "12",
            },
            "packaging_email_without_sender": {
                "PORTAL_MAILBOX_ENABLED": "true",
                "PORTAL_MAILBOX_CREDENTIAL_KEY": "bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED": "true",
            },
            "packaging_email_invalid_sender": {
                "PORTAL_PACKAGING_EMAIL_SENDER_USER_ID": "not-a-user-id",
            },
            "http_public_url": {"PORTAL_PUBLIC_BASE_URL": "http://tools.example.test"},
            "single_worker": {"GUNICORN_WORKERS": "1"},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            for name, overrides in cases.items():
                with self.subTest(name=name):
                    env_file = self._write_env(root, **overrides)
                    self.assertTrue(validate_server_env.validate_server_env(env_file))

    def test_mailbox_enabled_accepts_an_independent_fernet_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = self._write_env(
                Path(tmpdir),
                PORTAL_MAILBOX_ENABLED="true",
                PORTAL_MAILBOX_CREDENTIAL_KEY="bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
            )
            self.assertEqual(validate_server_env.validate_server_env(env_file), [])

    def test_packaging_hourly_email_accepts_an_explicit_connected_sender_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = self._write_env(
                Path(tmpdir),
                PORTAL_MAILBOX_ENABLED="true",
                PORTAL_MAILBOX_CREDENTIAL_KEY="bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED="true",
                PORTAL_PACKAGING_EMAIL_SENDER_USER_ID="12",
            )
            self.assertEqual(validate_server_env.validate_server_env(env_file), [])

    def test_mailbox_enabled_accepts_ipv6_loopback_bind(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = self._write_env(
                Path(tmpdir),
                PORTAL_MAILBOX_ENABLED="true",
                PORTAL_MAILBOX_CREDENTIAL_KEY="bW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW1tbW0=",
                GUNICORN_BIND="[::1]:8765",
            )
            self.assertEqual(validate_server_env.validate_server_env(env_file), [])

    def test_promotion_checks_actual_environment_before_and_after_switch(self) -> None:
        root = Path(__file__).resolve().parents[1]
        promotion = (root / "deploy" / "promote_release.sh").read_text(encoding="utf-8")
        marker = '"$RELEASE_DIR/deploy/validate_server_env.py" "$ENV_FILE"'
        switched_marker = '"$APP_LINK/deploy/validate_server_env.py" "$ENV_FILE"'
        self.assertIn(marker, promotion)
        self.assertIn(switched_marker, promotion)
        self.assertLess(promotion.index(marker), promotion.index("rm -rf \"$RELEASE_DIR/.venv\""))
        self.assertGreater(promotion.index(switched_marker), promotion.index("systemctl restart"))


if __name__ == "__main__":
    unittest.main()
