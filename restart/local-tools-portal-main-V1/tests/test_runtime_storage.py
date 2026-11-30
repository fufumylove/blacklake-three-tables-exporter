from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from portal_tools.runtime_storage import application_runtime, require_data_mount


class RuntimeStorageTests(unittest.TestCase):
    def test_production_does_not_default_to_code_or_system_tmp(self):
        for value in ('', '/tmp/portal', '/opt/local-tools-portal/.runtime'):
            with patch.dict(os.environ, {'PORTAL_RUNTIME_DIR': value}):
                with self.assertRaises(RuntimeError):
                    application_runtime(Path('/opt/local-tools-portal.releases/release'))

    def test_temp_files_and_child_processes_use_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            code = '''
import os, sys, tempfile, subprocess
from pathlib import Path
from portal_tools.runtime_storage import configure_runtime_storage
root=Path(sys.argv[1]); target=configure_runtime_storage(root)
with tempfile.TemporaryFile() as f: f.write(b'upload-spool')
with tempfile.NamedTemporaryFile() as f: assert Path(f.name).parent == target
assert subprocess.check_output([sys.executable, '-c', 'import tempfile; print(tempfile.gettempdir())'], text=True).strip() == str(target)
assert os.environ['SQLITE_TMPDIR'] == str(target)
'''
            subprocess.run([sys.executable, '-c', code, directory], check=True)

    def test_missing_mount_is_rejected_without_creating_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'not-mounted'
            with self.assertRaises(RuntimeError):
                require_data_mount(path)
            self.assertFalse(path.exists())

    def test_temp_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'tmp').symlink_to('/tmp')
            code = 'from pathlib import Path; from portal_tools.runtime_storage import configure_runtime_storage; configure_runtime_storage(Path(__import__("sys").argv[1]))'
            result = subprocess.run([sys.executable, '-c', code, directory], capture_output=True)
            self.assertNotEqual(result.returncode, 0)



if __name__ == '__main__':
    unittest.main()
