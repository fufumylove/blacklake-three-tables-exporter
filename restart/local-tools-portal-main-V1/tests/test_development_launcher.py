import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.run_development import development_environment


class DevelopmentLauncherTests(unittest.TestCase):
    def test_operator_settings_are_replaced_and_session_persists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict(os.environ, {
                "PORTAL_RUNTIME_DIR": "/var/lib/local-tools-portal",
                "PORTAL_HOST": "0.0.0.0", "PORTAL_DINGTALK_BOT_ENABLED": "true",
                "OPENAI_API_KEY": "synthetic", "PORTAL_SECRET_KEY": "synthetic",
            }):
                first = development_environment(root, 8876)
                second = development_environment(root, 8877)
            self.assertEqual(first["PORTAL_RUNTIME_DIR"], str(root / ".runtime/development"))
            self.assertEqual(first["PORTAL_HOST"], "127.0.0.1")
            self.assertEqual(first["PORTAL_DINGTALK_BOT_ENABLED"], "false")
            self.assertNotIn("OPENAI_API_KEY", first)
            self.assertNotEqual(first["PORTAL_SECRET_KEY"], "synthetic")
            self.assertEqual(first["PORTAL_SECRET_KEY"], second["PORTAL_SECRET_KEY"])
            self.assertEqual(second["PORTAL_PORT"], "8877")
            key = root / ".runtime/development/.session-key"
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)

    def test_existing_unmarked_data_is_not_taken_over(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            runtime = root / ".runtime/development"
            runtime.mkdir(parents=True)
            data = runtime / "existing.txt"
            data.write_text("preserve")
            with self.assertRaises(RuntimeError):
                development_environment(root, 8876)
            self.assertEqual(data.read_text(), "preserve")
            self.assertFalse((runtime / ".portal-development").exists())

    def test_linked_runtime_is_rejected_before_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "checkout"
            root.mkdir()
            outside = base / "outside"
            outside.mkdir()
            (root / ".runtime").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(RuntimeError):
                development_environment(root, 8876)
            self.assertEqual(list(outside.iterdir()), [])
