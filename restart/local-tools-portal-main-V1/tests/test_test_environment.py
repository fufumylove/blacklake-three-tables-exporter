import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deploy.test_environment import assert_test_runtime


class TestEnvironmentTests(unittest.TestCase):
    def test_settings_imported_before_app_cannot_select_operator_runtime(self):
        source = '''
import os, json
import tests
import portal_settings
from pathlib import Path
assert Path(portal_settings.PORTAL_RUNTIME_DIR).is_relative_to(tests.ISOLATED_ROOT)
assert os.environ['CHANGXIANG_NODE_ROLE'] == 'receiver'
assert 'OPENAI_API_KEY' not in os.environ
print(json.dumps({'isolated': True}))
'''
        with tempfile.TemporaryDirectory() as temporary:
            sentinel = Path(temporary) / "sync_status.json"
            sentinel.write_bytes(b"operator-state")
            env = {k: v for k, v in os.environ.items() if k != "PORTAL_TEST_ISOLATION_ROOT"}
            env.update(PORTAL_RUNTIME_DIR=temporary, OPENAI_API_KEY="test-sentinel", CHANGXIANG_NODE_ROLE="sender")
            result = subprocess.run([sys.executable, "-B", "-c", source], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["isolated"])
            self.assertEqual(sentinel.read_bytes(), b"operator-state")

    def test_runtime_outside_sandbox_is_rejected(self):
        with tempfile.TemporaryDirectory(dir=Path(os.environ["PORTAL_TEST_ISOLATION_ROOT"]).parent) as outside:
            with self.assertRaises(RuntimeError):
                assert_test_runtime(outside)

    def test_unisolated_unittest_import_fails_before_settings(self):
        env = {k: v for k, v in os.environ.items() if k not in {"PORTAL_TEST_ISOLATION_ROOT", "PORTAL_RUNTIME_DIR"}}
        result = subprocess.run([sys.executable, "-B", "-c", "import unittest; import portal_settings"], env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deploy/run_local_checks.py", result.stderr)
