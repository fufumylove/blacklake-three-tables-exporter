"""Execute the shipped client through loading, partial data, and retry states."""
from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "static/admin_maintenance.js"


class AdminMaintenanceFrontendTests(unittest.TestCase):
    def run_js(self, assertions: str) -> None:
        setup = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = require('node:fs').readFileSync(process.argv[1], 'utf8');
const element = dataset => ({dataset, textContent: '统计中…', hidden: true, attrs: {},
  style: {setProperty(key, value) {this[key] = value;}},
  setAttribute(key, value) {this.attrs[key] = value;},
  addEventListener(key, value) {this[key] = value;}});
const card = element({}), status = element({}), retry = element({}), donut = element({});
const fields = ['runtime_total_label', 'upload_archive_label', 'generated_archive_label'].map(key =>
  element({maintenanceStorageField: key}));
const folders = ['runtime', 'business_mirror', 'packaging_approval', 'upload_archive', 'generated_archive', 'product_library'].map(key => {
  const folder = element({maintenanceStorageFolder: key});
  folder.parts = Object.fromEntries(['size','status','meter'].map(part => [part, element({})]));
  folder.querySelector = selector => folder.parts[selector.match(/folder-(\w+)/)[1]];
  return folder;
});
const root = {dataset: {maintenanceStorageUrl: '/api/storage-status'},
  querySelector: selector => ({'[data-maintenance-storage-card]': card, '[data-maintenance-storage-status]': status,
    '[data-maintenance-storage-retry]': retry, '[data-maintenance-storage-donut]': donut}[selector]),
  querySelectorAll: selector => selector === '[data-maintenance-storage-field]' ? fields : folders};
const document = {querySelector: () => root};
let calls = [], pending = [], timer;
const fetch = (url, options) => {
  calls.push({url, options});
  return new Promise((resolve, reject) => {
    pending.push({resolve, reject});
    options.signal.addEventListener('abort', () => reject(new Error('aborted')));
  });
};
vm.runInNewContext(source, {document, fetch, AbortController,
  setTimeout(fn) {timer = fn; return 1;}, clearTimeout() {timer = null;}});
const settle = () => new Promise(resolve => setImmediate(resolve));
const snapshot = {runtime_total_bytes: 100, runtime_total_label: '100 B',
  upload_archive_bytes: 20, upload_archive_label: '20 B',
  generated_archive_bytes: 0, generated_archive_label: '0 B',
  product_total_bytes: 10, product_total_label: '10 B', used_percent: 35,
  scan_status: 'ok', checked_at_label: '2026-10-10 12:00:00',
  runtime_components: [{key: 'business_mirror', size_bytes: 50, size_label: '50 B', status: 'ok', status_label: '扫描完整'},
    {key: 'packaging_approval', size_bytes: 20, size_label: '20 B', status: 'ok', status_label: '扫描完整'}]};
const respond = (storage = snapshot) => pending.shift().resolve({ok: true, json: async () => ({ok: true, storage})});
"""
        node = shutil.which("node")
        self.assertIsNotNone(node)
        result = subprocess.run(
            [node, "-e", setup + "\n(async () => {\n" + assertions
             + "\n})().catch(error => {console.error(error); process.exitCode = 1;});", str(SCRIPT)],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pending_snapshot_does_not_block_page_and_is_requested_only_once(self) -> None:
        self.run_js(r"""
assert.equal(card.attrs['aria-busy'], 'true');
assert.equal(fields[0].textContent, '统计中…');
await retry.click();
assert.equal(calls.length, 1);
assert.equal(calls[0].url, '/api/storage-status');
assert.equal(calls[0].options.credentials, 'same-origin');
assert.equal(calls[0].options.cache, 'no-store');
respond(); await settle();
assert.equal(fields[0].textContent, '100 B');
assert.equal(folders[1].parts.meter.style.width, '50%');
assert.equal(folders[4].parts.size.textContent, '0 B');
assert.equal(donut.style['--ops-storage-used'], '35%');
assert.equal(card.attrs['aria-busy'], 'false');
assert.match(status.textContent, /2026-10-10/);
assert.equal(calls.length, 1);
assert.equal(timer, null);
""")

    def test_failure_and_manual_retry_preserve_unknown_instead_of_zero(self) -> None:
        self.run_js(r"""
pending.shift().reject(new Error('offline')); await settle();
assert.equal(retry.hidden, false);
assert.equal(fields[0].textContent, '暂不可用');
assert.equal(folders[0].parts.size.textContent, '暂不可用');
assert.equal(card.attrs['aria-busy'], 'false');
const retried = retry.click();
assert.equal(calls.length, 2);
respond(); await retried;
assert.equal(retry.hidden, true);
assert.equal(fields[0].textContent, '100 B');
""")

    def test_timeout_can_retry_without_automatic_polling(self) -> None:
        self.run_js(r"""
timer(); await settle();
assert.equal(calls[0].options.signal.aborted, true);
assert.equal(retry.hidden, false);
assert.equal(calls.length, 1);
assert.equal(timer, null);
""")

    def test_partial_missing_and_untrusted_labels_are_not_reported_as_complete(self) -> None:
        self.run_js(r"""
respond({...snapshot, scan_status: 'partial', runtime_components: [], runtime_total_label: '<img onerror=bad>'});
await settle();
assert.equal(fields[0].textContent, '<img onerror=bad>（部分统计）');
assert.equal(folders[1].parts.size.textContent, '暂不可用');
assert.match(folders[0].parts.status.textContent, /部分统计/);
assert.match(status.textContent, /未完整统计/);
""")

    def test_unavailable_components_with_numeric_zero_are_not_empty_directories(self) -> None:
        self.run_js(r"""
respond({...snapshot, scan_status: 'partial', runtime_components: [
  {key: 'business_mirror', size_bytes: 0, size_label: '0 B', status: 'unavailable', status_label: '暂不可用'},
  {key: 'packaging_approval', size_bytes: 0, size_label: '0 B', status: 'ok', status_label: '扫描完整'},
]});
await settle();
assert.equal(folders[1].parts.size.textContent, '暂不可用');
assert.equal(folders[1].parts.meter.style.width, '0%');
assert.equal(folders[2].parts.size.textContent, '0 B');
assert.equal(folders[2].parts.status.textContent, '扫描完整');
assert.equal(fields[0].textContent, '100 B（部分统计）');
assert.equal(calls.length, 1);
""")

    def test_partial_component_and_aggregate_labels_keep_incomplete_boundary(self) -> None:
        self.run_js(r"""
respond({...snapshot, scan_status: 'partial', runtime_components: [
  {key: 'business_mirror', size_bytes: 50, size_label: '50 B', status: 'partial', status_label: '部分目录不可用'},
  {key: 'packaging_approval', size_bytes: 0, size_label: '0 B', status: 'partial', status_label: '部分目录不可用'},
]});
await settle();
assert.equal(folders[1].parts.size.textContent, '50 B（部分统计）');
assert.match(folders[1].parts.status.textContent, /部分统计/);
assert.equal(folders[2].parts.size.textContent, '暂不可用');
assert.match(folders[2].parts.status.textContent, /部分统计/);
assert.equal(folders[2].parts.meter.style.width, '0%');
assert.equal(fields[1].textContent, '20 B（部分统计）');
assert.equal(fields[2].textContent, '暂不可用');
assert.equal(folders[4].parts.size.textContent, '暂不可用');
""")

    def test_unavailable_snapshot_does_not_render_zero_aggregate_fields(self) -> None:
        self.run_js(r"""
respond({...snapshot, scan_status: 'unavailable', runtime_total_bytes: 0, runtime_total_label: '0 B',
  upload_archive_bytes: 0, upload_archive_label: '0 B', runtime_components: []});
await settle();
assert.ok(fields.every(field => field.textContent === '暂不可用'));
assert.ok(folders.every(folder => folder.parts.size.textContent === '暂不可用'));
assert.ok(folders.every(folder => folder.parts.meter.style.width === '0%'));
assert.match(status.textContent, /未完整统计/);
""")

    def test_unknown_component_status_cannot_claim_a_verified_size(self) -> None:
        self.run_js(r"""
respond({...snapshot, runtime_components: [
  {key: 'business_mirror', size_bytes: 50, size_label: '50 B', status: 'unexpected', status_label: '正常'},
]});
await settle();
assert.equal(folders[1].parts.size.textContent, '暂不可用');
assert.equal(folders[1].parts.meter.style.width, '0%');
""")

    def test_expired_login_and_invalid_snapshot_show_retry(self) -> None:
        self.run_js(r"""
pending.shift().resolve({ok: true, json: async () => {throw new Error('login HTML');}});
await settle();
assert.equal(retry.hidden, false);
const retried = retry.click(); respond({runtime_total_bytes: -1}); await retried;
assert.equal(retry.hidden, false);
assert.equal(fields[0].textContent, '暂不可用');
""")
