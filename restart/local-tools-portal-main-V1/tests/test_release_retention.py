from __future__ import annotations

import json
from datetime import datetime
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.archive_system_data import SERVER_TIMEZONE, apply_plan, retention_plan, workday_cutoff


class ReleaseRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.now = datetime(2026, 9, 14, 3, tzinfo=SERVER_TIMEZONE)
        self.releases = self.base / 'releases'; self.releases.mkdir()
        self.archives = self.base / 'archives'; self.archives.mkdir()
        self.legacy = self.base / 'legacy'; self.legacy.mkdir()
        self.versions = []
        for i in range(1, 6):
            path = self.releases / f'202609090{i}0000-1'; path.mkdir()
            (path / 'code').write_bytes(b'preserved until eligible')
            self.versions.append(path)
        self.active = self.versions[-1]
        self.link = self.base / 'app'; self.link.symlink_to(self.active)

    def archive(self, source, *, legacy=False):
        root = self.legacy if legacy else self.archives
        archive = root / (source.name + '.tar.gz')
        archive.write_bytes(b'test archive')
        receipt = archive.with_suffix('.json')
        receipt.write_text(json.dumps({'source': str(source), 'archive': str(archive),
            'archive_bytes': archive.stat().st_size, 'sha256': '0' * 64, 'status': 'archived'}))
        return archive, receipt

    def plan(self, *, legacy=False):
        return retention_plan(self.releases, self.active, self.archives,
                              self.legacy if legacy else None, now=self.now)

    def test_window_boundary_is_inclusive(self):
        plan = self.plan()
        self.assertEqual(plan['retained_versions'], [p.name for p in reversed(self.versions[-3:])])
        self.assertEqual(plan['delete_release_dirs'], [str(p) for p in self.versions[:2]])

    def test_current_old_version_is_preserved_outside_window(self):
        self.active = self.versions[0]
        plan = self.plan()
        self.assertEqual(set(plan['retained_versions']), {p.name for p in [self.active, *self.versions[-3:]]})
        self.assertNotIn(str(self.active), plan['delete_release_dirs'])

    def test_monday_rewinds_to_previous_wednesday_at_same_time(self):
        now = datetime(2026, 9, 14, 9, 23, tzinfo=SERVER_TIMEZONE)
        self.assertEqual(workday_cutoff(now), datetime(2026, 9, 9, 9, 23, tzinfo=SERVER_TIMEZONE))

    def test_weekend_clock_does_not_advance(self):
        saturday = datetime(2026, 9, 12, 10, tzinfo=SERVER_TIMEZONE)
        sunday = datetime(2026, 9, 13, 20, tzinfo=SERVER_TIMEZONE)
        expected = datetime(2026, 9, 9, tzinfo=SERVER_TIMEZONE)
        self.assertEqual(workday_cutoff(saturday), expected)
        self.assertEqual(workday_cutoff(sunday), expected)

    def test_tuesday_cutoff_skips_weekend(self):
        now = datetime(2026, 9, 15, 9, tzinfo=SERVER_TIMEZONE)
        self.assertEqual(workday_cutoff(now), datetime(2026, 9, 10, 9, tzinfo=SERVER_TIMEZONE))

    def test_all_weekend_and_weekday_versions_within_window_survive(self):
        for day in (10, 11, 12, 13):
            (self.releases / f'202609{day}120000-1').mkdir()
        self.assertEqual(len(self.plan()['retained_versions']), 7)

    def test_directory_mtime_does_not_reorder_version_history(self):
        os.utime(self.versions[0], (9999999999, 9999999999))
        self.assertIn(str(self.versions[0]), self.plan()['delete_release_dirs'])

    def test_archive_inside_window_is_preserved_without_count_limit(self):
        newer = self.releases / '20260912010000-1'
        archive, _ = self.archive(newer)
        plan = self.plan()
        self.assertIn(newer.name, plan['retained_versions'])
        self.assertEqual(len(plan['retained_versions']), 4)
        self.assertNotIn(str(archive), str(plan['delete_release_archives']))

    def test_apply_removes_obsolete_copies_but_preserves_business_and_current(self):
        pair = self.archive(self.releases / '20260801010000-1')
        legacy = self.archive(self.base / 'old-deploy-backup', legacy=True)
        business = self.base / 'business.db'; business.write_bytes(b'live data')
        plan = self.plan(legacy=True)
        with patch('deploy.archive_system_data.process_references', return_value=False):
            apply_plan(plan, app_link=self.link)
        self.assertEqual(len(list(self.releases.iterdir())), 3)
        self.assertTrue(self.active.is_dir())
        self.assertEqual(business.read_bytes(), b'live data')
        self.assertTrue(all(not p.exists() for p in (*pair, *legacy)))
        self.assertEqual(self.plan()['delete_release_dirs'], [])

    def test_changed_active_version_aborts_before_deletion(self):
        plan = self.plan(); self.link.unlink(); self.link.symlink_to(self.versions[0])
        with self.assertRaisesRegex(RuntimeError, 'active release changed'):
            apply_plan(plan, app_link=self.link)
        self.assertTrue(all(p.exists() for p in self.versions))

    def test_in_use_candidate_aborts_all_deletion(self):
        with patch('deploy.archive_system_data.process_references', side_effect=lambda p: p == self.versions[1]):
            with self.assertRaisesRegex(RuntimeError, 'in use'):
                apply_plan(self.plan(), app_link=self.link)
        self.assertTrue(all(p.exists() for p in self.versions))

    def test_archive_path_escape_is_rejected(self):
        archive, receipt = self.archive(self.releases / '20260801010000-1')
        item = json.loads(receipt.read_text()); item['archive'] = '/etc/shadow'
        receipt.write_text(json.dumps(item))
        with self.assertRaisesRegex(RuntimeError, 'does not match'):
            self.plan()
        self.assertTrue(archive.exists())

    def test_unknown_partial_archive_is_preserved(self):
        path = self.archives / 'interrupted.tar.gz.partial'; path.write_bytes(b'partial')
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            self.plan()
        self.assertTrue(path.exists())

    def test_only_controlled_obsolete_aliases_are_removed(self):
        obsolete = self.releases / '20260101010000-old'
        obsolete.symlink_to(self.releases / '20260101020000-gone')
        external = self.releases / '20260101010000-external'
        external.symlink_to(self.base / 'outside')
        plan = self.plan()
        self.assertEqual(plan['delete_aliases'], [str(obsolete)])


if __name__ == '__main__':
    unittest.main()
