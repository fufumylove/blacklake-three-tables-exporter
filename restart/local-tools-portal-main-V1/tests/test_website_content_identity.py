import copy
import json
import tempfile
import unittest
from pathlib import Path

from portal_tools.website_content.identity import ALIASES, FIELDS
from portal_tools.website_content.style_details import decode_body
from portal_tools.website_content.store import Store, encode

SEED = Path(__file__).parents[1] / 'portal_tools/website_content/seed.json'


class ProductIdentityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name, SEED)
        self.store.initialize()
        self.seed = json.loads(SEED.read_text())
        # Reproduce the legacy database, before identity handling existed.
        with self.store.connect() as db:
            db.execute('UPDATE revisions SET body=? WHERE id=1', (encode(self.seed),))
            db.execute('UPDATE state SET published=1')
            db.execute("INSERT INTO publications(revision,actor,created) VALUES(1,'legacy','initial')")

    def legacy_revision(self, body, published=False):
        with self.store.connect() as db:
            revision = db.execute('INSERT INTO revisions(body,actor,created) VALUES(?,?,?)',
                                  (encode(body), 'legacy-editor', self.store.now())).lastrowid
            db.execute('UPDATE state SET draft=?', (revision,))
            if published:
                db.execute('UPDATE state SET published=?', (revision,))
            return revision

    def test_migration_keeps_latest_edits_all_locations_and_unpublished_work(self):
        live = copy.deepcopy(self.seed)
        live['products']['mini-butter']['capacity']['zh'] = '黄色款新容量'
        published_id = self.legacy_revision(live, published=True)
        draft = copy.deepcopy(live)
        draft['products']['photo-mini-butter']['intro']['zh'] = '尚未发布的简介'
        draft_id = self.legacy_revision(draft)
        before = self.store.revision(draft_id)['body']
        result = self.store.unify_products()
        current = self.store.read()['body']; published = self.store.read(True)['body']
        self.assertEqual(current['products']['mini-butter']['intro']['zh'], '尚未发布的简介')
        self.assertNotEqual(published['products']['mini-butter']['intro']['zh'], '尚未发布的简介')
        self.assertEqual(published['products']['photo-mini-butter']['capacity']['zh'], '黄色款新容量')
        self.assertEqual(self.store.revision(draft_id)['body'], before)
        self.assertEqual(self.store.revision(published_id)['body'], decode_body(encode(live)))
        with self.store.connect() as db:
            raw = db.execute('SELECT body FROM revisions WHERE id=?', (published_id,)).fetchone()[0]
            self.assertEqual(json.loads(raw), live)
        for target in ['mini-butter', 'mini-bottle']:
            places = [key for key, slot in current['slots'].items() if target in slot['variants']]
            self.assertIn('bestsellers5', places)
            self.assertNotIn('drinkware7', places)  # The ball-cap bottle is a separate style.
        for slot in current['slots'].values():
            self.assertEqual(len(slot['variants']), len(set(slot['variants'])))
            self.assertIn(slot['defaultVariant'], slot['variants'])
            self.assertFalse(set(slot['variants']) & set(ALIASES))
        self.assertEqual(len(current['products']['mini-butter']['images']), 2)
        for key in ['photo-quilted-bag-rose', 'photo-quilted-bag-teal', 'photo-quilted-bag-charcoal', 'photo-quilted-bag-pink']:
            self.assertEqual(current['products'][key]['image'], self.seed['products'][key]['image'])
            self.assertEqual(current['products'][key]['number'], self.seed['products'][key]['number'])
        again = self.store.unify_products()
        self.assertEqual((again['draft'], again['published']), (result['draft'], result['published']))

    def test_edits_via_either_id_and_restore_stay_shared(self):
        self.store.unify_products()
        current = self.store.read(); body = current['body']
        body['products']['photo-mini-butter']['capacity']['en'] = '250 ml'
        first = self.store.save(body, current['id'], 'designer')
        body = self.store.read()['body']
        self.assertEqual(body['products']['mini-butter']['capacity']['en'], '250 ml')
        body['products']['mini-butter']['intro']['zh'] = '新的共用简介'
        second = self.store.save(body, first, 'designer')
        self.store.publish(second, 'designer')
        published = self.store.read(True)['body']
        for alias, target in ALIASES.items():
            for field in FIELDS:
                self.assertEqual(published['products'][alias][field], published['products'][target][field])
        self.store.restore(1, second, 'designer')
        restored = self.store.read()['body']
        self.assertEqual(restored['products']['mini-butter']['images'], restored['products']['photo-mini-butter']['images'])
        self.assertEqual(self.store.read(True)['id'], second)

    def test_conflicting_edits_do_not_silently_overwrite(self):
        self.store.unify_products(); current = self.store.read(); body = current['body']
        body['products']['mini-butter']['capacity']['zh'] = '250 ml'
        body['products']['photo-mini-butter']['capacity']['zh'] = '300 ml'
        with self.assertRaisesRegex(ValueError, '冲突修改'):
            self.store.save(body, current['id'], 'designer')
        self.assertEqual(self.store.read()['id'], current['id'])

    def test_history_includes_both_originals_and_unsaved_alias_uploads(self):
        context = dict(kind='products', key='mini-butter', field='image')
        uploaded = '/tools/website-content/public/images/' + 'a' * 64 + '.webp'
        self.store.record_upload(uploaded, 'alias.webp', 'designer', context | {'key':'photo-mini-butter'})
        self.store.unify_products()
        history = {entry['url'] for entry in self.store.image_history(context)}
        self.assertIn(uploaded, history)
        for key in ['mini-butter', 'photo-mini-butter']:
            self.assertIn(self.seed['products'][key]['image'], history)


if __name__ == '__main__':
    unittest.main()
