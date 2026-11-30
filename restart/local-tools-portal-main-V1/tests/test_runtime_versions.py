from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy import runtime_versions
from deploy.check_runtime_dependencies import check_installation_lock


class RuntimeVersionTests(unittest.TestCase):
    def test_versioned_runtime_wins_over_old_system_and_wrong_version_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".node-version").write_text("24.21.0\n")
            node = root / ".runtime/runtimes/node-24.21.0/bin/node"
            node.parent.mkdir(parents=True)
            node.touch()
            with mock.patch.object(runtime_versions.subprocess, "check_output", return_value="v24.21.0\n") as probe:
                self.assertEqual(runtime_versions.resolve_runtime(root, "node", "/wrong/node"), node)
                self.assertEqual(probe.call_args.args[0][0], str(node))
            with mock.patch.object(runtime_versions.subprocess, "check_output", return_value="v20.20.2\n"):
                with self.assertRaisesRegex(RuntimeError, "requires v24.21.0"):
                    runtime_versions.resolve_runtime(root, "node")

    def test_unsafe_version_pin_is_rejected_before_probe(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".python-version").write_text("../../outside")
            with mock.patch.object(runtime_versions.subprocess, "check_output") as probe:
                with self.assertRaisesRegex(RuntimeError, "Invalid python"):
                    runtime_versions.resolve_runtime(root, "python")
                probe.assert_not_called()

    def test_hash_lock_requires_same_complete_versions_and_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "requirements.txt").write_text("Flask==3.1.3\n")
            lock = root / "requirements-hashed.txt"
            valid = "Flask==3.1.3 --hash=sha256:" + "a" * 64 + "\n"
            lock.write_text(valid)
            self.assertEqual(check_installation_lock(root), [])
            for invalid in [valid.replace("3.1.3", "3.1.2"), "Flask==3.1.3\n", valid + valid, "", valid.replace("a" * 64, "bad")]:
                lock.write_text(invalid)
                self.assertTrue(check_installation_lock(root), invalid)
