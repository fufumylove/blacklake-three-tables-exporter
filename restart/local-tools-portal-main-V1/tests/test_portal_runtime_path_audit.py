from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.audit_portal_runtime_paths import audit_namespace, path_is_within


class PortalRuntimePathAuditTests(unittest.TestCase):
    def test_separate_changxiang_features_use_their_own_runtime_directories(self) -> None:
        runtime = Path('/var/lib/local-tools-portal')
        namespace = {
            'RUNTIME_DIR': runtime,
            'CHANGXIANG_STATE_DIR': runtime / 'changxiang_mirror',
            'CHANGXIANG_AI_CONVERSATION_DB_PATH': runtime / 'auth/conversations.db',
            'CHANGXIANG_SALES_IMPORT_STATE_DIR': runtime / 'changxiang_sales_import',
        }
        self.assertTrue(audit_namespace(namespace, expected_runtime_dir=runtime)['ok'])
        namespace['CHANGXIANG_AI_CONVERSATION_DB_PATH'] = Path('/tmp/conversations.db')
        self.assertFalse(audit_namespace(namespace, expected_runtime_dir=runtime)['ok'])

    def test_symlink_outside_runtime_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            runtime = parent / 'runtime'
            runtime.mkdir()
            outside = parent / 'system-disk'
            outside.mkdir()
            (runtime / 'images').symlink_to(outside, target_is_directory=True)
            self.assertFalse(path_is_within(runtime / 'images/new.png', runtime))
            self.assertTrue(path_is_within(runtime / 'auth/users.db', runtime))

    def test_all_persistent_paths_stay_in_runtime_and_changxiang_child(self) -> None:
        runtime = Path("/var/lib/local-tools-portal")
        result = audit_namespace(
            {
                "RUNTIME_DIR": runtime,
                "AUTH_DB_PATH": runtime / "auth/users.db",
                "CHANGXIANG_STATE_DIR": runtime / "changxiang_mirror",
                "CHANGXIANG_IMAGE_CACHE_DIR": (
                    runtime / "changxiang_mirror/images"
                ),
            },
            expected_runtime_dir=runtime,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(
            result["changxiang_root"],
            "/var/lib/local-tools-portal/changxiang_mirror",
        )

    def test_changxiang_path_directly_under_runtime_is_rejected(self) -> None:
        runtime = Path("/var/lib/local-tools-portal")
        result = audit_namespace(
            {
                "RUNTIME_DIR": runtime,
                "CHANGXIANG_STATE_DIR": runtime / "changxiang_mirror",
                "CHANGXIANG_IMAGE_CACHE_DIR": runtime / "wrong-images",
            },
            expected_runtime_dir=runtime,
        )
        self.assertFalse(result["ok"])
        self.assertIn(
            "CHANGXIANG_IMAGE_CACHE_DIR",
            {failure["name"] for failure in result["failures"]},
        )

    def test_general_persistent_path_outside_runtime_is_rejected(self) -> None:
        runtime = Path("/var/lib/local-tools-portal")
        result = audit_namespace(
            {
                "RUNTIME_DIR": runtime,
                "AUTH_DB_PATH": Path("/tmp/users.db"),
                "CHANGXIANG_STATE_DIR": runtime / "changxiang_mirror",
            },
            expected_runtime_dir=runtime,
        )
        self.assertFalse(result["ok"])
        self.assertIn(
            "AUTH_DB_PATH",
            {failure["name"] for failure in result["failures"]},
        )




if __name__ == "__main__":
    unittest.main()
