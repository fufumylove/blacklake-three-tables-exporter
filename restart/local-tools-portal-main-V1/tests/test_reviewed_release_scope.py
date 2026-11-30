"""A reviewed check plan is valid only for the exact, complete source delta."""
import json
import tempfile
import unittest
from pathlib import Path
from deploy.release_checks import COMMON, _sha256_file, plan

class ReviewedReleaseScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name) / 'base'
        self.candidate = Path(self.tmp.name) / 'candidate'
        for root in (self.base, self.candidate):
            (root / 'deploy').mkdir(parents=True)
            (root / 'tests').mkdir()
            for module in COMMON:
                (root / (module.replace('.', '/') + '.py')).write_text('# test\n')
            (root / 'app.py').write_text('old\n')
        (self.candidate / 'app.py').write_text('new\n')
        row = {'action': 'changed'}
        for root, key in ((self.base, 'before'), (self.candidate, 'after')):
            p = root / 'app.py'
            row[key] = _sha256_file(p)
            row[key + '_mode'] = p.stat().st_mode & 0o777
        (self.candidate / 'deploy/reviewed_check_profile.json').write_text(json.dumps({
            'changes': {'app.py': row}, 'tests': list(COMMON), 'reason': 'tested boundary'}))

    def test_exact_delta_uses_reviewed_checks(self):
        self.assertEqual(plan(self.base, self.candidate)['scope'], 'scoped')

    def test_new_edit_or_deletion_cannot_reuse_old_plan(self):
        for action in ('edit', 'add', 'remove', 'mode'):
            with self.subTest(action=action):
                target = self.candidate / 'app.py'
                if action == 'edit': target.write_text('unreviewed\n')
                elif action == 'add': (self.candidate / 'extra.py').write_text('new')
                elif action == 'remove': target.unlink()
                else: target.write_text('new\n'); target.chmod(0o700)
                self.assertNotEqual(plan(self.base, self.candidate)['scope'], 'scoped')
                target.write_text('new\n')
                (self.candidate / 'extra.py').unlink(missing_ok=True)

    def test_changed_baseline_or_missing_test_rejects_plan(self):
        (self.base / 'app.py').write_text('concurrent change\n')
        self.assertNotEqual(plan(self.base, self.candidate)['scope'], 'scoped')
        (self.base / 'app.py').write_text('old\n')
        (self.candidate / 'tests/test_baseline.py').unlink()
        self.assertNotEqual(plan(self.base, self.candidate)['scope'], 'scoped')
