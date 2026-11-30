import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from portal_tools.admin_console.storage import StorageMonitor, StoragePaths, sanitize_storage_snapshot


class BackgroundStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = StoragePaths(runtime_dir=self.root)
        self.started = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.monitor = StorageMonitor(self.paths)
        self.calls = 0

    def tearDown(self):
        self.release.set()
        if self.started.is_set():
            self.done.wait(3)
        # Wait for the worker's atomic persistence and lock release.
        deadline = time.monotonic() + 3
        while any(t.name == 'storage-scan' for t in threading.enumerate()) and time.monotonic() < deadline:
            time.sleep(.01)
        self.tmp.cleanup()

    def scan(self):
        self.calls += 1
        self.started.set()
        self.release.wait(3)
        self.done.set()
        return {'runtime_total_label': '12 GB', 'checked_at_label': 'test', 'scan_status_label': '扫描完成'}

    def finish(self):
        self.release.set()
        self.done.wait(3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            result = self.monitor.background_snapshot()
            if not result['refreshing']:
                return result
            time.sleep(.01)
        self.fail('scan did not finish')

    def test_cold_request_returns_without_waiting_and_coalesces_across_monitors(self):
        with patch.object(self.monitor, '_build_snapshot', side_effect=self.scan):
            start = time.monotonic()
            first = self.monitor.background_snapshot()
            self.assertLess(time.monotonic() - start, .5)
            self.assertFalse(first['has_snapshot'])
            self.assertTrue(first['refreshing'])
            self.assertEqual(first['runtime_total_label'], '统计中…')
            self.started.wait(1)
            other = StorageMonitor(self.paths)
            with patch.object(other, '_build_snapshot', side_effect=AssertionError('duplicate scan')):
                self.assertTrue(other.background_snapshot(force=True)['refreshing'])
            result = self.finish()
            self.assertEqual(self.calls, 1)
            self.assertEqual(result['runtime_total_label'], '12 GB')
            # A new process/monitor can read the same persisted result.
            with patch.object(other, '_build_snapshot', side_effect=AssertionError('duplicate scan')):
                self.assertTrue(other.background_snapshot()['has_snapshot'])
            safe = sanitize_storage_snapshot(result)
            self.assertFalse(safe['refreshing'])
            self.assertTrue(safe['has_snapshot'])

    def seed(self):
        folder = self.root / 'cache/storage-monitor'
        folder.mkdir(parents=True)
        (folder / 'snapshot.json').write_text(json.dumps({'snapshot': {'runtime_total_label': 'old'}, 'updated_at': 0}))

    def test_stale_result_stays_visible_during_refresh(self):
        self.seed()
        with patch.object(self.monitor, '_build_snapshot', side_effect=self.scan):
            first = self.monitor.background_snapshot()
            self.assertEqual(first['runtime_total_label'], 'old')
            self.assertTrue(first['has_snapshot'])
            self.assertTrue(first['refreshing'])
            self.assertEqual(self.finish()['runtime_total_label'], '12 GB')

    def test_failure_preserves_snapshot_and_throttles_retries(self):
        self.seed()
        with patch.object(self.monitor, '_build_snapshot', side_effect=RuntimeError('scan failed')) as scan:
            self.monitor.background_snapshot()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                result = self.monitor.background_snapshot()
                if result['refresh_error']:
                    break
                time.sleep(.01)
            self.assertTrue(result['refresh_error'])
            self.assertFalse(result['refreshing'])
            self.assertEqual(result['runtime_total_label'], 'old')
            self.monitor.background_snapshot()
            self.assertEqual(scan.call_count, 1)

    def test_storage_context_uses_nonblocking_monitor(self):
        import ast
        source = (Path(__file__).resolve().parents[1] / 'app.py').read_text()
        node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == '_storage_status_context')
        from types import SimpleNamespace
        namespace = {'_STORAGE_MONITOR': None, '_STORAGE_MONITOR_PATHS': None,
                     '_STORAGE_MONITOR_LOCK': threading.Lock(), '_storage_monitor_paths': lambda: self.paths,
                     'StorageMonitor': lambda *a, **kw: SimpleNamespace(background_snapshot=lambda **kw: {'refreshing': True})}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<context>', 'exec'), namespace)
        self.assertTrue(namespace['_storage_status_context']()['refreshing'])
