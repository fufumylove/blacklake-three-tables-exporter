from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from portal_tools.admin_console import storage as storage_module
from portal_tools.admin_console.storage import (
    StorageMonitor,
    StoragePaths,
    sanitize_storage_snapshot,
    storage_deployment_parent,
)


ROOT = Path(__file__).resolve().parents[1]


def _allocated_bytes(path: Path) -> int:
    file_stat = path.lstat()
    blocks = getattr(file_stat, "st_blocks", None)
    return int(blocks) * 512 if blocks is not None else int(file_stat.st_size)


def _component(snapshot: dict[str, object], key: str, group: str = "system_components") -> dict[str, object]:
    components = snapshot[group]
    assert isinstance(components, list)
    return next(item for item in components if item["key"] == key)


class AdminStorageSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="portal-admin-storage-")
        self.root = Path(self._temp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _paths(self, **overrides: object) -> StoragePaths:
        values: dict[str, object] = {"runtime_dir": self.runtime}
        values.update(overrides)
        return StoragePaths(**values)  # type: ignore[arg-type]

    def test_deployment_parent_steps_over_atomic_release_directory(self) -> None:
        self.assertEqual(
            storage_deployment_parent(Path("/opt/local-tools-portal.releases/20260721-140000")),
            Path("/opt"),
        )
        self.assertEqual(
            storage_deployment_parent(Path("/srv/local-tools-portal")),
            Path("/srv"),
        )

    def test_snapshot_keeps_legacy_keys_and_exposes_new_component_contract(self) -> None:
        product = self.runtime / "product_library"
        assets = product / "assets"
        inbox = product / "inbox"
        images = self.runtime / "mirror" / "images"
        uploads = self.runtime / "auth" / "uploaded_files"
        generated = self.runtime / "auth" / "generated_files"
        for directory in (assets, inbox, images, uploads, generated):
            directory.mkdir(parents=True, exist_ok=True)
        (assets / "asset.bin").write_bytes(b"a" * 4096)
        (inbox / "source.bin").write_bytes(b"b" * 2048)
        (images / "image.bin").write_bytes(b"c" * 1024)
        (uploads / "upload.bin").write_bytes(b"d" * 512)
        (generated / "result.bin").write_bytes(b"e" * 256)

        fake_statvfs = SimpleNamespace(
            f_frsize=4096,
            f_bsize=4096,
            f_blocks=1000,
            f_bfree=200,
            f_bavail=150,
        )
        paths = self._paths(
            product_library_dir=product,
            product_assets_dir=assets,
            product_inbox_dir=inbox,
            changxiang_image_cache_dir=images,
            upload_archive_dir=uploads,
            generated_archive_dir=generated,
        )
        with patch.object(storage_module.os, "statvfs", return_value=fake_statvfs):
            snapshot = StorageMonitor(paths).snapshot()

        legacy_keys = {
            "target_path",
            "runtime_path",
            "product_library_path",
            "changxiang_image_cache_path",
            "total_bytes",
            "used_bytes",
            "free_bytes",
            "used_percent",
            "free_percent",
            "total_label",
            "used_label",
            "free_label",
            "runtime_total_bytes",
            "runtime_total_label",
            "product_total_bytes",
            "product_total_label",
            "product_assets_bytes",
            "product_assets_label",
            "product_inbox_bytes",
            "product_inbox_label",
            "changxiang_image_cache_bytes",
            "changxiang_image_cache_label",
            "upload_archive_bytes",
            "upload_archive_label",
            "generated_archive_bytes",
            "generated_archive_label",
            "warning",
            "checked_at",
            "checked_at_label",
        }
        self.assertTrue(legacy_keys.issubset(snapshot))
        self.assertEqual(snapshot["total_bytes"], 4_096_000)
        self.assertEqual(snapshot["used_bytes"], 3_276_800)
        self.assertEqual(snapshot["free_bytes"], 614_400)
        self.assertEqual(snapshot["reserved_bytes"], 204_800)
        self.assertEqual(snapshot["reserved_label"], "200.0 KB")
        self.assertIn(snapshot["scan_status"], {"ok", "partial"})
        self.assertEqual(snapshot["capacity_status_label"], "容量严重不足")

        required_component_keys = {
            "key",
            "label",
            "size_bytes",
            "size_label",
            "percent",
            "description",
            "path_hint",
            "tone",
            "status",
        }
        for group in ("system_components", "runtime_components"):
            self.assertIsInstance(snapshot[group], list)
            for component in snapshot[group]:
                self.assertTrue(required_component_keys.issubset(component))
        self.assertTrue(all(component["included"] is True for component in snapshot["runtime_components"]))

    def test_split_disk_snapshot_keeps_system_and_data_capacity_separate(self) -> None:
        system_root = self.root / "system"
        system_root.mkdir()
        (self.runtime / "business.db").write_bytes(b"x" * 4096)
        real_path_stat = Path.stat
        runtime_device = real_path_stat(self.runtime).st_dev
        system_device = runtime_device + 10_000
        data_statvfs = SimpleNamespace(
            f_frsize=4096,
            f_bsize=4096,
            f_blocks=25_000,
            f_bfree=20_000,
            f_bavail=19_750,
        )
        system_statvfs = SimpleNamespace(
            f_frsize=4096,
            f_bsize=4096,
            f_blocks=15_000,
            f_bfree=5_000,
            f_bavail=4_750,
        )

        def fake_path_stat(path: Path, *args: object, **kwargs: object) -> object:
            result = real_path_stat(path, *args, **kwargs)
            if Path(path) == system_root:
                return SimpleNamespace(st_dev=system_device)
            return result

        def fake_statvfs(path: object) -> object:
            return system_statvfs if Path(path) == system_root else data_statvfs

        paths = self._paths(
            filesystem_path=self.runtime,
            system_filesystem_path=system_root,
        )
        with (
            patch.object(Path, "stat", new=fake_path_stat),
            patch.object(storage_module.os, "statvfs", side_effect=fake_statvfs),
        ):
            snapshot = StorageMonitor(paths).snapshot()

        self.assertTrue(snapshot["storage_split"])
        self.assertEqual(snapshot["system_total_bytes"], 61_440_000)
        self.assertEqual(snapshot["data_total_bytes"], 102_400_000)
        self.assertEqual(snapshot["total_bytes"], snapshot["data_total_bytes"])
        self.assertNotIn("runtime", {component["key"] for component in snapshot["system_components"]})
        self.assertEqual(
            sum(int(component["size_bytes"]) for component in snapshot["system_components"]),
            snapshot["system_used_bytes"],
        )
        safe = sanitize_storage_snapshot(snapshot)
        self.assertTrue(safe["storage_split"])
        self.assertEqual(safe["system_total_bytes"], snapshot["system_total_bytes"])
        self.assertEqual(safe["data_total_bytes"], snapshot["data_total_bytes"])

    def test_split_disk_template_and_refresh_assets_have_explicit_volume_contracts(self) -> None:
        template = (ROOT / "templates" / "admin_storage.html").read_text(encoding="utf-8")
        script = (ROOT / "static" / "admin_storage.js").read_text(encoding="utf-8")
        stylesheet = (ROOT / "static" / "admin_storage.css").read_text(encoding="utf-8")

        for selector in (
            "data-storage-system-capacity-status",
            "data-storage-system-capacity-meter",
            "data-storage-system-total",
            "data-storage-data-capacity-status",
            "data-storage-data-capacity-meter",
            "data-storage-data-total",
            "data-storage-overall-capacity-status",
            "data-storage-backup-total",
            "data-storage-backup-root-count",
            "data-storage-backup-entry-count",
            "data-storage-backup-file-count",
            "data-storage-backup-entries",
            "data-storage-backup-roots",
            "data-storage-backup-disclosure",
        ):
            self.assertIn(selector, template)
        self.assertIn("data-storage-${kind}-total", script)
        self.assertIn("data-storage-${kind}-capacity-status", script)
        self.assertIn("data-storage-${kind}-capacity-meter", script)
        self.assertIn("data-storage-overall-capacity-status", script)
        self.assertIn("系统盘空间主要花在哪里", template)
        self.assertIn("历史备份明细", template)
        self.assertIn("实际占用", template)
        self.assertIn("逻辑大小", template)
        self.assertIn("数据盘业务数据明细", template)
        self.assertLess(
            template.index("数据盘业务数据明细"),
            template.index("历史备份明细"),
        )
        self.assertIn(
            '<details class="storage-backup-disclosure" data-storage-backup-disclosure>',
            template,
        )
        self.assertNotIn(
            '<details class="storage-backup-disclosure" data-storage-backup-disclosure open>',
            template,
        )
        self.assertIn("展开明细", template)
        self.assertIn("收起明细", template)
        self.assertIn("renderBackupInventory", script)
        self.assertIn(".storage-volume-grid", stylesheet)
        self.assertIn(".storage-backup-list", stylesheet)
        self.assertIn(".storage-backup-disclosure[open]", stylesheet)

    def test_backup_inventory_explains_hardlink_sharing_without_double_counting(self) -> None:
        backup_root = self.root / "local-tools-portal"
        first = backup_root / "20260710-134255"
        second = backup_root / "20260711-201115"
        first_mirror = first / "changxiang_mirror"
        first_code = first / "code"
        second_mirror = second / "changxiang_mirror"
        for directory in (first_mirror, first_code, second_mirror):
            directory.mkdir(parents=True)
        payload = first_mirror / "payload.bin"
        payload.write_bytes(b"x" * 32 * 1024)
        os.link(payload, second_mirror / "payload.bin")
        (first_code / "app.py").write_bytes(b"print('ok')\n")
        (second / "delta.db").write_bytes(b"d" * 4096)

        snapshot = StorageMonitor(self._paths(backup_dirs=(backup_root,))).snapshot()
        backup_component = _component(snapshot, "backups")
        entries = snapshot["backup_entries"]
        self.assertEqual(snapshot["backup_root_count"], 1)
        self.assertEqual(snapshot["backup_entry_count"], 2)
        self.assertEqual(snapshot["backup_total_bytes"], backup_component["size_bytes"])
        self.assertEqual({entry["name"] for entry in entries}, {first.name, second.name})

        first_entry = next(entry for entry in entries if entry["name"] == first.name)
        second_entry = next(entry for entry in entries if entry["name"] == second.name)
        self.assertEqual(first_entry["kind"], "changxiang_bundle")
        self.assertTrue(second_entry["uses_hardlinks"])
        self.assertGreater(second_entry["logical_size_bytes"], second_entry["size_bytes"])
        self.assertGreater(second_entry["shared_bytes"], 0)
        self.assertIn("不能再次相加", second_entry["note"])
        self.assertLessEqual(
            sum(int(entry["size_bytes"]) for entry in entries),
            int(snapshot["backup_total_bytes"]),
        )

        safe = sanitize_storage_snapshot(snapshot)
        self.assertEqual(len(safe["backup_entries"]), 2)
        self.assertIn("path_hint", safe["backup_entries"][0])
        self.assertNotIn("path", safe["backup_entries"][0])

    def test_allocated_blocks_inode_dedup_and_symlink_boundary(self) -> None:
        backup = self.root / "backups"
        backup.mkdir()
        payload = self.runtime / "payload.bin"
        payload.write_bytes(b"x" * 8192)
        os.link(payload, backup / "payload-hardlink.bin")

        outside = self.root / "outside.bin"
        outside.write_bytes(b"z" * 64 * 1024)
        (backup / "outside-link.bin").symlink_to(outside)

        snapshot = StorageMonitor(self._paths(backup_dirs=(backup,))).snapshot()
        runtime_component = _component(snapshot, "runtime")
        backup_component = _component(snapshot, "backups")

        self.assertEqual(
            runtime_component["size_bytes"],
            _allocated_bytes(self.runtime) + _allocated_bytes(payload),
        )
        # The hard-linked payload was already attributed to runtime and the
        # symlink target is never followed. Only the backup directory itself
        # remains attributable to the backup component.
        self.assertEqual(backup_component["size_bytes"], _allocated_bytes(backup))
        self.assertLess(backup_component["size_bytes"], _allocated_bytes(outside) + _allocated_bytes(backup))

        known = sum(
            int(component["size_bytes"])
            for component in snapshot["system_components"]
            if component["key"] != "other_system"
        )
        self.assertEqual(snapshot["known_system_bytes"], known)
        self.assertEqual(
            sum(int(component["size_bytes"]) for component in snapshot["system_components"]),
            snapshot["used_bytes"],
        )

    def test_overlapping_top_level_root_is_not_counted_twice(self) -> None:
        nested_backup = self.runtime / "backups"
        nested_backup.mkdir()
        payload = nested_backup / "rollback.tar"
        payload.write_bytes(b"r" * 16 * 1024)

        snapshot = StorageMonitor(self._paths(backup_dirs=(nested_backup,))).snapshot()
        self.assertGreater(_component(snapshot, "runtime")["size_bytes"], 0)
        self.assertEqual(_component(snapshot, "backups")["size_bytes"], 0)

    def test_read_failure_marks_snapshot_and_component_partial(self) -> None:
        blocked = self.runtime / "blocked"
        blocked.mkdir()
        (blocked / "secret.bin").write_bytes(b"secret")
        real_scandir = storage_module.os.scandir

        def flaky_scandir(path: object):
            if Path(path) == blocked:
                raise PermissionError("blocked for test")
            return real_scandir(path)

        with patch.object(storage_module.os, "scandir", side_effect=flaky_scandir):
            snapshot = StorageMonitor(self._paths()).snapshot()

        self.assertEqual(snapshot["scan_status"], "partial")
        self.assertEqual(snapshot["scan_status_label"], "部分目录不可用")
        self.assertEqual(snapshot["status_tone"], "warn")
        self.assertEqual(_component(snapshot, "runtime")["status"], "partial")
        self.assertIn("可能低于实际占用", snapshot["warning"])

    def test_capacity_tones_match_the_dedicated_stylesheet_contract(self) -> None:
        cases = (
            (95.0, 4.0, 10 * 1024**3, "critical"),
            (85.0, 8.0, 10 * 1024**3, "warning"),
            (75.0, 25.0, 10 * 1024**3, "watch"),
            (40.0, 60.0, 10 * 1024**3, "ok"),
        )
        for used_percent, free_percent, free_bytes, expected_tone in cases:
            with self.subTest(expected_tone=expected_tone):
                _status, _label, tone = storage_module._capacity_status(
                    used_percent=used_percent,
                    free_percent=free_percent,
                    free_bytes=free_bytes,
                )
                self.assertEqual(tone, expected_tone)

        css = (ROOT / "static" / "admin_storage.css").read_text(encoding="utf-8")
        for tone in ("critical", "warning", "watch", "ok", "muted"):
            self.assertIn(f".storage-health-badge.is-{tone}", css)
        for tone in ("critical", "warning", "muted"):
            self.assertIn(
                f'html[data-theme="dark"] .storage-health-badge.is-{tone}',
                css,
            )
        self.assertIn(".storage-capacity-meter.is-muted", css)

    def test_runtime_breakdowns_share_one_tree_walk(self) -> None:
        product = self.runtime / "product_library"
        assets = product / "assets"
        generated = self.runtime / "auth" / "generated_files"
        assets.mkdir(parents=True)
        generated.mkdir(parents=True)
        (assets / "asset.bin").write_bytes(b"a" * 8192)
        (generated / "result.bin").write_bytes(b"b" * 4096)
        (self.runtime / "root.db").write_bytes(b"c" * 1024)

        paths = self._paths(
            product_library_dir=product,
            product_assets_dir=assets,
            generated_archive_dir=generated,
            runtime_categories=(
                ("product_library", "产品资料库", (product,), "产品资料库"),
                ("auth_archives", "账号与归档", (self.runtime / "auth",), "账号与归档"),
            ),
        )
        real_scandir = storage_module.os.scandir
        visits: dict[Path, int] = {}

        def counted_scandir(path: object):
            normalized = Path(path)
            if normalized == self.runtime or self.runtime in normalized.parents:
                visits[normalized] = visits.get(normalized, 0) + 1
            return real_scandir(path)

        with patch.object(storage_module.os, "scandir", side_effect=counted_scandir):
            snapshot = StorageMonitor(paths).snapshot()

        self.assertTrue(visits)
        self.assertTrue(all(count == 1 for count in visits.values()), visits)
        self.assertEqual(
            snapshot["product_total_bytes"],
            _component(snapshot, "product_library", "runtime_components")["size_bytes"],
        )
        self.assertEqual(
            sum(int(component["size_bytes"]) for component in snapshot["runtime_components"]),
            snapshot["runtime_total_bytes"],
        )

    def test_runtime_categories_dedupe_hardlinks_across_category_boundaries(self) -> None:
        category_a = self.runtime / "category_a"
        category_b = self.runtime / "category_b"
        category_a.mkdir()
        category_b.mkdir()
        payload = category_a / "payload.bin"
        payload.write_bytes(b"x" * 8192)
        os.link(payload, category_b / "payload-hardlink.bin")

        snapshot = StorageMonitor(
            self._paths(
                runtime_categories=(
                    ("category_a", "分类 A", (category_a,), "分类 A"),
                    ("category_b", "分类 B", (category_b,), "分类 B"),
                )
            )
        ).snapshot()

        runtime_components = snapshot["runtime_components"]
        self.assertEqual(
            sum(int(component["size_bytes"]) for component in runtime_components),
            snapshot["runtime_total_bytes"],
        )
        categorized_payload_bytes = sum(
            int(component["size_bytes"])
            for component in runtime_components
            if component["key"] in {"category_a", "category_b"}
        )
        expected_directories = _allocated_bytes(category_a) + _allocated_bytes(category_b)
        self.assertEqual(categorized_payload_bytes, expected_directories + _allocated_bytes(payload))

    def test_missing_runtime_is_reported_without_creating_any_path(self) -> None:
        missing_runtime = self.root / "does-not-exist" / "runtime"
        missing_product = missing_runtime / "product_library"
        monitor = StorageMonitor(
            StoragePaths(
                runtime_dir=missing_runtime,
                product_library_dir=missing_product,
            )
        )

        snapshot = monitor.snapshot()

        self.assertFalse(missing_runtime.exists())
        self.assertFalse(missing_product.exists())
        self.assertEqual(snapshot["scan_status"], "partial")
        self.assertEqual(_component(snapshot, "runtime")["status"], "unavailable")

    def test_filesystem_probe_failure_does_not_claim_capacity_is_critical(self) -> None:
        with patch.object(storage_module.os, "statvfs", side_effect=PermissionError("denied")):
            snapshot = StorageMonitor(self._paths()).snapshot()

        self.assertEqual(snapshot["total_bytes"], 0)
        self.assertEqual(snapshot["capacity_status"], "unavailable")
        self.assertEqual(snapshot["capacity_status_label"], "容量数据不可用")
        self.assertEqual(snapshot["scan_status"], "partial")

    def test_api_sanitizer_uses_allowlist_and_removes_paths_and_errors(self) -> None:
        snapshot = StorageMonitor(self._paths()).snapshot()
        snapshot["future_secret"] = "must-not-leak"
        safe = sanitize_storage_snapshot(snapshot)

        self.assertNotIn("future_secret", safe)
        self.assertNotIn("target_path", safe)
        self.assertNotIn("runtime_path", safe)
        self.assertNotIn("product_library_path", safe)
        self.assertNotIn("scan_details", safe)
        for group in ("system_components", "runtime_components"):
            for component in safe[group]:
                self.assertNotIn("paths", component)
                self.assertNotIn("errors", component)
                self.assertIn("path_hint", component)

        detailed = sanitize_storage_snapshot(snapshot, include_details=True)
        self.assertNotIn("future_secret", detailed)
        self.assertIn("runtime_path", detailed)
        self.assertIn("paths", detailed["system_components"][0])
        detailed["system_components"][0]["label"] = "changed"
        self.assertNotEqual(detailed["system_components"][0]["label"], snapshot["system_components"][0]["label"])


class StorageMonitorCacheTests(unittest.TestCase):
    class CountingMonitor(StorageMonitor):
        def __init__(self, paths: StoragePaths, cache_seconds: float = 300) -> None:
            super().__init__(paths, cache_seconds=cache_seconds)
            self.build_count = 0
            self.count_lock = threading.Lock()

        def _build_snapshot(self) -> dict[str, object]:
            with self.count_lock:
                self.build_count += 1
                current = self.build_count
            time.sleep(0.04)
            return {"checked_at": current, "system_components": [], "runtime_components": []}

    def test_ttl_cache_returns_copies_and_coalesces_concurrent_scans(self) -> None:
        with tempfile.TemporaryDirectory(prefix="portal-storage-cache-") as temp_dir:
            monitor = self.CountingMonitor(StoragePaths(runtime_dir=Path(temp_dir)))
            with ThreadPoolExecutor(max_workers=12) as executor:
                snapshots = list(executor.map(lambda _index: monitor.snapshot(), range(24)))

            self.assertEqual(monitor.build_count, 1)
            self.assertEqual({snapshot["checked_at"] for snapshot in snapshots}, {1})
            snapshots[0]["checked_at"] = 999
            self.assertEqual(monitor.snapshot()["checked_at"], 1)

    def test_force_refresh_bypasses_live_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="portal-storage-force-") as temp_dir:
            monitor = self.CountingMonitor(StoragePaths(runtime_dir=Path(temp_dir)))
            self.assertEqual(monitor.snapshot()["checked_at"], 1)
            self.assertEqual(monitor.snapshot()["checked_at"], 1)
            self.assertEqual(monitor.snapshot(force=True)["checked_at"], 2)
            self.assertEqual(monitor.snapshot()["checked_at"], 2)
            self.assertEqual(monitor.build_count, 2)

    def test_concurrent_force_refreshes_are_coalesced(self) -> None:
        with tempfile.TemporaryDirectory(prefix="portal-storage-force-race-") as temp_dir:
            monitor = self.CountingMonitor(StoragePaths(runtime_dir=Path(temp_dir)))
            monitor.snapshot()
            barrier = threading.Barrier(8)

            def force_refresh(_index: int) -> dict[str, object]:
                barrier.wait()
                return monitor.snapshot(force=True)

            with ThreadPoolExecutor(max_workers=8) as executor:
                snapshots = list(executor.map(force_refresh, range(8)))

            self.assertEqual(monitor.build_count, 2)
            self.assertEqual({snapshot["checked_at"] for snapshot in snapshots}, {2})


if __name__ == "__main__":
    unittest.main()
