from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import run_packaging_preview_cache_gc as gc_runner
from portal_tools.packaging_approval.pdf_metadata import pdf_source_fingerprint
from portal_tools.packaging_approval.preview_cache import (
    build_preview_cache_name,
    preview_cache_maintenance_lock,
    preview_maintenance_lock_path,
)
from portal_tools.packaging_approval import preview_cache_gc as subject
from portal_tools.packaging_approval.preview_cache_gc import (
    PreviewCacheGcPolicy,
    PreviewCacheGcResult,
    cleanup_preview_cache,
)


ROOT = Path(__file__).resolve().parents[1]
FIXED_NOW = 2_000_000_000.0


class PackagingPreviewCacheGcTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(
            prefix="packaging-preview-cache-gc-test-"
        )
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.preview_dir = self.root / "packaging_approval" / "previews"
        self.preview_dir.mkdir(parents=True)
        self.version = {"id": 1, "stored_relpath": "1/design.pdf"}

    def _policy(self, **overrides: int) -> PreviewCacheGcPolicy:
        values = {
            "stale_after_seconds": 100,
            "soft_max_bytes": 1_000_000,
            "capacity_min_age_seconds": 100,
            "transient_min_age_seconds": 100,
            "max_entries": 1_000,
            "max_deletions": 1_000,
        }
        values.update(overrides)
        return PreviewCacheGcPolicy(**values)

    def _cache_name(
        self,
        *,
        page_number: int,
        fingerprint_seed: int,
        cache_kind: str = "thumbnail",
        cache_setting: int = 360,
        schema: str = "v2",
    ) -> str:
        name = build_preview_cache_name(
            self.version,
            page_number=page_number,
            cache_kind=cache_kind,
            cache_setting=cache_setting,
            source_fingerprint=(
                fingerprint_seed,
                fingerprint_seed + 1,
                fingerprint_seed + 2,
                fingerprint_seed + 3,
                fingerprint_seed + 4,
            ),
            schema=schema,
        )
        self.assertIsNotNone(name)
        return str(name)

    def _write(
        self,
        name: str,
        *,
        size: int = 64,
        age_seconds: float = 200,
        body: bytes | None = None,
    ) -> Path:
        path = self.preview_dir / name
        payload = body if body is not None else bytes([size % 251 or 1]) * size
        path.write_bytes(payload)
        timestamp_ns = int((FIXED_NOW - age_seconds) * 1_000_000_000)
        os.utime(path, ns=(timestamp_ns, timestamp_ns))
        return path

    def _cleanup(
        self,
        resolver,
        *,
        policy: PreviewCacheGcPolicy | None = None,
        dry_run: bool = False,
    ):
        return cleanup_preview_cache(
            self.preview_dir,
            current_generation_resolver=resolver,
            now=FIXED_NOW,
            policy=policy or self._policy(),
            dry_run=dry_run,
        )

    def test_gc_deletes_only_stale_noncurrent_and_legacy_pngs(self) -> None:
        current_name = self._cache_name(page_number=1, fingerprint_seed=10)
        stale_name = self._cache_name(page_number=1, fingerprint_seed=20)
        legacy_page_name = f"1-p1-220dpi-{'a' * 14}.png"
        legacy_thumbnail_name = f"1-p1-thumb-1100-{'b' * 14}.png"
        current = self._write(current_name, size=80)
        stale = self._write(stale_name, size=90)
        legacy_page = self._write(legacy_page_name, size=70)
        legacy_thumbnail = self._write(legacy_thumbnail_name, size=75)
        unknown = self._write("keep-me.png", size=55)

        result = self._cleanup(lambda key: key.name == current_name)

        self.assertTrue(result.lock_acquired)
        self.assertEqual(result.managed_files, 4)
        self.assertEqual(result.current_files, 1)
        self.assertEqual(result.stale_files, 3)
        self.assertEqual(result.legacy_files, 2)
        self.assertEqual(result.deleted_files, 3)
        self.assertEqual(result.deleted_stale_pngs, 3)
        self.assertEqual(result.deleted_bytes, 90 + 70 + 75)
        self.assertEqual(result.actual_remaining_managed_bytes, 80)
        self.assertTrue(current.is_file())
        self.assertFalse(stale.exists())
        self.assertFalse(legacy_page.exists())
        self.assertFalse(legacy_thumbnail.exists())
        self.assertTrue(unknown.is_file())

        repeated = self._cleanup(lambda key: key.name == current_name)
        self.assertEqual(repeated.deleted_files, 0)
        self.assertEqual(repeated.actual_remaining_managed_bytes, 80)

    def test_soft_cap_evicts_deterministically_but_never_current(self) -> None:
        names = {
            page: self._cache_name(page_number=page, fingerprint_seed=page * 10)
            for page in range(1, 5)
        }
        current = self._write(names[4], size=120, age_seconds=900)
        newest_stale = self._write(names[3], size=120, age_seconds=500)
        tied_stale = self._write(names[2], size=120, age_seconds=500)
        oldest_stale = self._write(names[1], size=120, age_seconds=600)
        policy = self._policy(
            stale_after_seconds=10_000,
            soft_max_bytes=240,
            capacity_min_age_seconds=100,
        )

        result = self._cleanup(
            lambda key: key.name == names[4],
            policy=policy,
        )

        self.assertEqual(result.deleted_files, 2)
        self.assertFalse(oldest_stale.exists())
        self.assertFalse(tied_stale.exists())
        self.assertTrue(newest_stale.is_file())
        self.assertTrue(current.is_file())
        self.assertEqual(result.actual_remaining_managed_bytes, 240)
        self.assertEqual(result.projected_remaining_managed_bytes, 240)
        self.assertEqual(result.over_soft_cap_bytes, 0)

    def test_soft_cap_reports_current_only_overage_without_deleting_it(self) -> None:
        current_name = self._cache_name(page_number=1, fingerprint_seed=30)
        current = self._write(current_name, size=300, age_seconds=10_000)

        result = self._cleanup(
            lambda _key: True,
            policy=self._policy(soft_max_bytes=100),
        )

        self.assertEqual(result.deleted_files, 0)
        self.assertEqual(result.current_files, 1)
        self.assertEqual(result.actual_remaining_managed_bytes, 300)
        self.assertEqual(result.over_soft_cap_bytes, 200)
        self.assertTrue(current.is_file())

    def test_unknown_schema_and_resolver_failures_are_fail_closed(self) -> None:
        raising_name = self._cache_name(page_number=1, fingerprint_seed=40)
        unresolved_name = self._cache_name(page_number=2, fingerprint_seed=50)
        unknown_schema_name = self._cache_name(
            page_number=3,
            fingerprint_seed=60,
            schema="v3",
        )
        stale_name = self._cache_name(page_number=4, fingerprint_seed=70)
        raising = self._write(raising_name)
        unresolved = self._write(unresolved_name)
        unknown_schema = self._write(unknown_schema_name)
        stale = self._write(stale_name)
        unknown = self._write("1-p1-thumb-360-v2-not-a-valid-digest.png")
        unexpected_resolver_value = self._write(
            self._cache_name(page_number=5, fingerprint_seed=75)
        )

        def resolve(key):
            if key.name == raising_name:
                raise RuntimeError("simulated catalog failure")
            if key.name == unresolved_name:
                return None
            if key.name == unexpected_resolver_value.name:
                return "not-a-tristate-result"
            return False

        result = self._cleanup(resolve)

        self.assertEqual(result.resolver_errors, 1)
        self.assertEqual(result.unknown_files, 5)
        self.assertEqual(result.deleted_files, 1)
        self.assertTrue(raising.is_file())
        self.assertTrue(unresolved.is_file())
        self.assertTrue(unknown_schema.is_file())
        self.assertTrue(unknown.is_file())
        self.assertTrue(unexpected_resolver_value.is_file())
        self.assertFalse(stale.exists())

    def test_gc_removes_only_expired_transient_files(self) -> None:
        old_marker = self._write(
            f".compact-batch-1-360-{'a' * 24}.failed",
            age_seconds=101,
        )
        fresh_marker = self._write(
            f".compact-batch-2-360-{'b' * 24}.failed",
            age_seconds=99,
        )
        future_marker = self._write(
            f".compact-batch-3-360-{'c' * 24}.failed",
            age_seconds=-10,
        )
        canonical_name = self._cache_name(page_number=5, fingerprint_seed=80)
        canonical_stem = Path(canonical_name).stem
        old_staging = [
            self._write(
                f"..compact-batch-4-360-{'d' * 24}.failed.token.tmp",
                age_seconds=200,
            ),
            self._write(".compact-thumbnail-batch.token.render", age_seconds=200),
            self._write(
                ".compact-thumbnail-batch.token2.render-1.png",
                age_seconds=200,
            ),
            self._write(f".{canonical_stem}.token.render", age_seconds=200),
            self._write(f".{canonical_stem}.token2.render.png", age_seconds=200),
        ]
        fresh_staging = self._write(
            ".compact-thumbnail-batch.fresh.render-1.png",
            age_seconds=99,
        )
        unrelated_hidden_file = self._write(
            ".unrelated.token.render",
            age_seconds=10_000,
        )

        result = self._cleanup(lambda _key: False)

        self.assertEqual(result.deleted_failure_markers, 1)
        self.assertEqual(result.deleted_staging_files, len(old_staging))
        self.assertEqual(result.deleted_files, 1 + len(old_staging))
        self.assertFalse(old_marker.exists())
        self.assertTrue(fresh_marker.is_file())
        self.assertTrue(future_marker.is_file())
        self.assertTrue(fresh_staging.is_file())
        self.assertTrue(unrelated_hidden_file.is_file())
        self.assertTrue(all(not path.exists() for path in old_staging))

    def test_scan_truncation_fails_closed_without_deleting_partial_inventory(self) -> None:
        candidates = [
            self._write(
                self._cache_name(page_number=page, fingerprint_seed=300 + page),
                size=100,
            )
            for page in range(1, 4)
        ]

        result = self._cleanup(
            lambda _key: False,
            policy=self._policy(
                max_entries=1,
                soft_max_bytes=50,
            ),
        )

        self.assertTrue(result.scan_truncated)
        self.assertEqual(result.scanned_entries, 1)
        self.assertEqual(result.eligible_files, 0)
        self.assertEqual(result.deleted_files, 0)
        self.assertTrue(all(path.is_file() for path in candidates))

    def test_gc_preserves_links_special_files_unknown_names_and_lock_files(self) -> None:
        names = {
            page: self._cache_name(page_number=page, fingerprint_seed=100 + page)
            for page in range(1, 5)
        }
        outside_target = self.root / "outside-target.bin"
        outside_target.write_bytes(b"outside-target")
        symlink = self.preview_dir / names[1]
        symlink.symlink_to(outside_target)

        hardlink_source = self.root / "hardlink-source.bin"
        hardlink_source.write_bytes(b"hardlink-source")
        hardlink = self.preview_dir / names[2]
        os.link(hardlink_source, hardlink)

        fifo = self.preview_dir / names[3]
        os.mkfifo(fifo)
        directory = self.preview_dir / names[4]
        directory.mkdir()
        unknown = self._write("unmanaged-preview.png", age_seconds=10_000)
        render_lock = self._write(".render-deadbeef.lock", age_seconds=10_000)
        maintenance_lock = preview_maintenance_lock_path(self.preview_dir)
        maintenance_lock.write_bytes(b"")
        maintenance_inode = maintenance_lock.stat().st_ino

        result = self._cleanup(lambda _key: False)

        self.assertTrue(result.lock_acquired)
        self.assertEqual(result.unsafe_files, 4)
        self.assertEqual(result.deleted_files, 0)
        self.assertTrue(symlink.is_symlink())
        self.assertEqual(outside_target.read_bytes(), b"outside-target")
        self.assertTrue(hardlink.is_file())
        self.assertEqual(hardlink.stat().st_nlink, 2)
        self.assertEqual(hardlink_source.read_bytes(), b"hardlink-source")
        self.assertTrue(fifo.exists())
        self.assertTrue(directory.is_dir())
        self.assertTrue(unknown.is_file())
        self.assertTrue(render_lock.is_file())
        self.assertEqual(maintenance_lock.stat().st_ino, maintenance_inode)

    def test_gc_skips_pathname_replacement_between_scan_and_verified_open(self) -> None:
        candidate_name = self._cache_name(page_number=1, fingerprint_seed=200)
        candidate = self._write(candidate_name, body=b"original-candidate")
        replacement = self.root / "replacement.bin"
        replacement.write_bytes(b"new-pathname-generation")
        real_open = subject._open_verified_candidate
        replaced = False

        def replace_then_open(root_descriptor, scanned_candidate):
            nonlocal replaced
            if not replaced and scanned_candidate.name == candidate_name:
                os.replace(replacement, candidate)
                replaced = True
            return real_open(root_descriptor, scanned_candidate)

        with patch.object(
            subject,
            "_open_verified_candidate",
            side_effect=replace_then_open,
        ):
            result = self._cleanup(lambda _key: False)

        self.assertTrue(replaced)
        self.assertEqual(result.eligible_files, 1)
        self.assertEqual(result.deleted_files, 0)
        self.assertEqual(result.filesystem_errors, 1)
        self.assertEqual(candidate.read_bytes(), b"new-pathname-generation")

    def test_shared_maintenance_lock_makes_gc_return_busy_without_deleting(self) -> None:
        staging = self._write(
            ".compact-thumbnail-batch.lockbusy.render-1.png",
            age_seconds=200,
        )
        ready = self.root / "shared-lock-ready"
        release = self.root / "shared-lock-release"
        child_code = """
import sys
import time
from pathlib import Path
from portal_tools.packaging_approval.preview_cache import preview_cache_maintenance_lock

preview_dir = Path(sys.argv[1])
ready = Path(sys.argv[2])
release = Path(sys.argv[3])
with preview_cache_maintenance_lock(preview_dir, exclusive=False) as acquired:
    if not acquired:
        raise SystemExit(3)
    ready.write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 10
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not release.exists():
        raise SystemExit(4)
"""
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                child_code,
                str(self.preview_dir),
                str(ready),
                str(release),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                if child.poll() is not None:
                    break
                time.sleep(0.01)
            if not ready.exists():
                stdout, stderr = child.communicate(timeout=5)
                self.fail(
                    "shared-lock child did not become ready: "
                    f"returncode={child.returncode} stdout={stdout} stderr={stderr}"
                )

            busy = self._cleanup(lambda _key: False)
            self.assertFalse(busy.lock_acquired)
            self.assertEqual(busy.scanned_entries, 0)
            self.assertEqual(busy.deleted_files, 0)
            self.assertTrue(staging.is_file())
        finally:
            release.touch()
            try:
                stdout, stderr = child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                stdout, stderr = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, f"stdout={stdout}\nstderr={stderr}")

        collected = self._cleanup(lambda _key: False)
        self.assertTrue(collected.lock_acquired)
        self.assertEqual(collected.deleted_staging_files, 1)
        self.assertFalse(staging.exists())

    def test_runner_dry_run_uses_read_only_catalog_and_changes_no_cache_file(self) -> None:
        runtime_root = self.root / "runner-runtime"
        packaging_root = runtime_root / "packaging_approval"
        files_dir = packaging_root / "files" / "1"
        preview_dir = packaging_root / "previews"
        files_dir.mkdir(parents=True)
        preview_dir.mkdir(parents=True)
        source = files_dir / "design.pdf"
        source.write_bytes(b"%PDF-1.4\nrunner-read-only")
        version = {"id": 1, "stored_relpath": "1/design.pdf"}
        fingerprint = pdf_source_fingerprint(source)
        self.assertIsNotNone(fingerprint)
        current_name = build_preview_cache_name(
            version,
            page_number=1,
            cache_kind="thumbnail",
            cache_setting=360,
            source_fingerprint=fingerprint,
        )
        self.assertIsNotNone(current_name)
        stale_fingerprint = tuple(
            value + (1 if index == 1 else 0)
            for index, value in enumerate(fingerprint or ())
        )
        stale_name = build_preview_cache_name(
            version,
            page_number=1,
            cache_kind="thumbnail",
            cache_setting=360,
            source_fingerprint=stale_fingerprint,
        )
        self.assertIsNotNone(stale_name)
        current = preview_dir / str(current_name)
        stale = preview_dir / str(stale_name)
        current.write_bytes(b"current-cache")
        stale.write_bytes(b"stale-cache")
        old_timestamp = time.time() - (2 * 24 * 60 * 60)
        os.utime(current, (old_timestamp, old_timestamp))
        os.utime(stale, (old_timestamp, old_timestamp))

        db_path = packaging_root / "packaging_approval.db"
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "CREATE TABLE packaging_versions (id INTEGER PRIMARY KEY, stored_relpath TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO packaging_versions (id, stored_relpath) VALUES (?, ?)",
                (1, "1/design.pdf"),
            )
        before_db = db_path.read_bytes()
        before_db_stat = db_path.stat()
        before_cache = {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (current, stale)
        }

        output = io.StringIO()
        with (
            patch.dict(os.environ, {"PORTAL_RUNTIME_DIR": str(runtime_root)}),
            contextlib.redirect_stdout(output),
        ):
            exit_code = gc_runner.main(
                [
                    "--dry-run",
                    "--stale-days",
                    "1",
                    "--soft-max-mb",
                    "1",
                    "--capacity-min-age-hours",
                    "1",
                    "--transient-min-age-hours",
                    "1",
                ]
            )

        payload = json.loads(output.getvalue().splitlines()[-1])
        after_db_stat = db_path.stat()
        self.assertEqual(exit_code, 0, payload)
        self.assertTrue(payload["cache_gc_configuration_valid"])
        self.assertTrue(payload["cache_gc_version_catalog_ready"])
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["current_files"], 1)
        self.assertEqual(payload["stale_files"], 1)
        self.assertEqual(payload["eligible_files"], 1)
        self.assertEqual(payload["deleted_files"], 0)
        self.assertTrue(current.is_file())
        self.assertTrue(stale.is_file())
        self.assertEqual(
            {
                path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in (current, stale)
            },
            before_cache,
        )
        self.assertEqual(db_path.read_bytes(), before_db)
        self.assertEqual(after_db_stat.st_ino, before_db_stat.st_ino)
        self.assertEqual(after_db_stat.st_size, before_db_stat.st_size)
        self.assertEqual(after_db_stat.st_mtime_ns, before_db_stat.st_mtime_ns)
        self.assertFalse(Path(f"{db_path}-journal").exists())
        self.assertFalse(Path(f"{db_path}-wal").exists())
        self.assertFalse(Path(f"{db_path}-shm").exists())

    def test_runner_reports_scan_truncation_as_failure(self) -> None:
        output = io.StringIO()
        truncated = PreviewCacheGcResult(
            lock_acquired=True,
            dry_run=True,
            scan_truncated=True,
        )
        with (
            patch.object(gc_runner, "_read_version_catalog", return_value={}),
            patch.object(gc_runner, "cleanup_preview_cache", return_value=truncated),
            contextlib.redirect_stdout(output),
        ):
            exit_code = gc_runner.main(["--dry-run"])

        payload = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(exit_code, 1)
        self.assertTrue(payload["scan_truncated"])
        self.assertTrue(payload["cache_gc_version_catalog_ready"])

    def test_renderer_emits_independent_gc_service_and_six_hour_timer(self) -> None:
        output_dir = self.root / "generated"
        environment = os.environ.copy()
        environment.update(
            {
                "APP_DIR": str(ROOT),
                "SERVICE_NAME": "portal-test",
                "SERVICE_TITLE": "Portal Test",
                "APP_USER": "portal-user",
                "APP_GROUP": "portal-group",
                "ENV_FILE": "/etc/portal-test.env",
                "PORTAL_RUNTIME_DIR": "/var/lib/portal-test",
                "NGINX_ENABLE_HTTPS": "false",
                "SERVER_NAME": "_",
            }
        )
        completed = subprocess.run(
            [
                "bash",
                str(ROOT / "deploy" / "render_server_configs.sh"),
                str(output_dir),
            ],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

        service = (
            output_dir / "portal-test-packaging-preview-cache-gc.service"
        ).read_text(encoding="utf-8")
        timer = (
            output_dir / "portal-test-packaging-preview-cache-gc.timer"
        ).read_text(encoding="utf-8")
        self.assertIn("User=portal-user", service)
        self.assertIn("Group=portal-group", service)
        self.assertIn("deploy/run_packaging_preview_cache_gc.py", service)
        self.assertIn("ReadWritePaths=/var/lib/portal-test", service)
        self.assertIn("Nice=10", service)
        self.assertIn("IOSchedulingClass=idle", service)
        self.assertIn("OnUnitActiveSec=6h", timer)
        self.assertIn(
            "Unit=portal-test-packaging-preview-cache-gc.service",
            timer,
        )
        self.assertNotRegex(service + timer, r"__[A-Z0-9_]+__")


if __name__ == "__main__":
    unittest.main()
