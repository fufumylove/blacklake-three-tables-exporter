import copy
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask
from PIL import Image

from portal_tools.website_content.routes import create_blueprint
from portal_tools.website_content.service import authorized, validate
from portal_tools.website_content.store import Conflict, Store

SEED = Path(__file__).parents[1] / 'portal_tools/website_content/seed.json'


class WebsiteContentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name, SEED)
        self.store.initialize()
        self.seed = self.store.read()['body']
        self.actor = dict(id=1, username='designer', role='user', department_id='design', account_type='internal', is_active=True)
        app = Flask(__name__, template_folder=str(Path(__file__).parents[1] / 'templates'))
        app.secret_key = 'synthetic-content-test-key'
        app.register_blueprint(create_blueprint(self.store, lambda: self.actor))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session['website_content_csrf'] = 'test-csrf'
        self.headers = {'X-CSRF-Token': 'test-csrf'}

    def post(self, endpoint, data):
        return self.client.post('/website-content/api/' + endpoint, json=data, headers=self.headers)

    def test_default_seed_validates_and_multi_location_links(self):
        validate(self.seed, self.seed, lambda name: False)
        locations = [key for key, slot in self.seed['slots'].items() if 'silicone-lunchbox' in slot['variants']]
        self.assertIn('bestsellers1', locations)
        self.assertIn('lunch boxes2', locations)
        self.assertIsNone(self.store.read(True))

    def test_row_36_upgrades_only_the_draft_until_applied(self):
        draft = self.store.read()
        body = draft['body']
        cup = 'web-43336265'
        expected = body['products'][cup]['features']
        self.assertEqual(len(expected), 5)
        for key in expected:
            del body['features'][key]
        original = [cup + '-feature-0']
        body['products'][cup]['features'] = original
        body['products']['web-43336241']['features'] = ['catalog-everyday-use']
        body['products']['web-43331666']['features'] = []
        with self.store.connect() as db:
            db.execute('UPDATE revisions SET body=? WHERE id=?', (json.dumps(body), draft['id']))
        self.store.publish(draft['id'], 'test')
        self.store.initialize()
        migrated = self.store.read()
        self.store.initialize()
        self.assertEqual(self.store.read()['id'], migrated['id'])
        self.assertEqual(self.store.read(True)['body']['products'][cup]['features'], original)
        self.assertEqual(migrated['body']['products'][cup]['features'], expected)
        self.assertEqual(migrated['body']['products']['web-43336241']['features'], expected)
        self.assertEqual(migrated['body']['products']['web-43331666']['features'], [])
        self.assertEqual(self.post('apply', {'revision': migrated['id']}).status_code, 200)
        public = self.client.get('/website-content/public?catalog=1').json['body']
        self.assertEqual(public['products'][cup]['features'], expected)
        self.assertEqual(public['features'][expected[0]]['copy']['en'], '700ml capacity, fits most car cup holders')
        restored = self.store.restore(draft['id'], migrated['id'], 'test')
        self.store.initialize()
        self.assertEqual(self.store.read()['id'], restored)
        self.assertEqual(self.store.read()['body']['products'][cup]['features'], original)

    def test_photo_captions_save_publish_and_legacy_editor(self):
        draft = self.client.get('/website-content/api/draft').json
        product = draft['body']['products']['mini-bottle']
        captions = {'cover': {'zh': '正面', 'en': 'Front'}, '1': {'zh': '瓶盖', 'en': 'Lid'}}
        product['imageCaptions'] = dict(captions, invalid={'zh': '', 'en': ''})
        self.assertEqual(self.post('save', {'body': draft['body'], 'revision': draft['id']}).status_code, 400)
        product['imageCaptions'] = captions
        revision = self.post('save', {'body': draft['body'], 'revision': draft['id']}).json['revision']
        self.assertIsNone(self.store.read(True))
        self.assertEqual(self.post('apply', {'revision': revision}).status_code, 200)
        public = self.client.get('/website-content/public').json['body']['products']
        self.assertEqual(public['photo-mini-green']['imageCaptions'], captions)
        legacy = self.store.read()['body']
        for item in legacy['products'].values():
            item.pop('imageCaptions')
        self.assertEqual(self.post('save', {'body': legacy, 'revision': revision}).json['revision'], revision)

    def test_series_gallery_deduplicates_and_publishes_one_edit_for_all_colours(self):
        draft = self.client.get('/website-content/api/draft').json
        family = next(f for f in draft['catalogFamilies'] if 'photo-quilted-bag-pink' in f['variants'])
        key = family['key']
        members = [draft['body']['products'][member] for member in family['variants']]
        covers = {p['image'] for p in members}
        images = list(dict.fromkeys(url for p in members for url in p['images'] if url and url not in covers))
        self.assertEqual(family['gallery']['images'], images)
        photo = next(iter(covers))
        gallery = {'images': [photo], 'imageCaptions': {'1': {'en': 'Side', 'zh': '侧面'}}}
        draft['body']['familyGalleries'][key] = gallery
        saved = self.post('save', {'body': draft['body'], 'revision': draft['id']}).json['revision']
        public_family = lambda: next(f for f in self.client.get('/website-content/public?catalog=1').json['catalogFamilies'] if f['key'] == key)
        self.assertEqual(public_family(), family)
        self.assertEqual(self.post('apply', {'revision': saved}).status_code, 200)
        self.assertEqual(public_family()['gallery'], gallery)
        second = self.store.read()['body']
        second['familyGalleries'][key] = {'images': [], 'imageCaptions': {}}
        cleared = self.post('save', {'body': second, 'revision': saved}).json['revision']
        self.assertEqual(self.post('apply', {'revision': cleared}).status_code, 200)
        self.assertEqual(public_family()['gallery']['images'], [])
        restored = self.post('restore', {'source': saved, 'revision': cleared}).json['revision']
        self.assertEqual(self.post('apply', {'revision': restored}).status_code, 200)
        self.assertEqual(public_family()['gallery'], gallery)

    def test_reserved_style_draft_save_publish_and_restore(self):
        key = 'catalog-silicone-lunchbox-v4'
        initial = self.store.read()
        draft = self.client.get('/website-content/api/draft', query_string={'product': key}).json
        self.assertNotIn(key, draft['body']['products'])
        record = draft['newVariant']
        record['name']['en'] = 'Designer style'
        record['number'] = 'TEST-4'
        record['image'] = draft['body']['products']['silicone-lunchbox']['image']
        draft['body']['products'][key] = record
        saved = self.post('save', {'body': draft['body'], 'revision': initial['id']}).json['revision']
        self.assertEqual(self.post('apply', {'revision': saved}).status_code, 200)
        self.assertEqual(self.client.get('/website-content/public').json['body']['products'][key], record)
        self.assertEqual(self.post('restore', {'revision': saved, 'source': initial['id']}).status_code, 200)
        self.assertNotIn(key, self.store.read()['body']['products'])
        self.assertNotIn('newVariant', self.client.get('/website-content/api/draft?product=catalog-madeup-v5').json)

    def test_catalog_positions_share_their_links_and_keep_drafts_private(self):
        draft = self.client.get('/website-content/api/draft').json
        response = self.client.get('/website-content/public?catalog=1').json
        self.assertEqual(response['catalogFamilies'], draft['catalogFamilies'])
        families = {f['key']: f for f in draft['catalogFamilies']}
        self.assertEqual(len(families), 50)
        self.assertTrue(all(len(f['variants']) == 4 for f in families.values()))
        flower = families['web-43817658']
        self.assertEqual(flower['variants'], ['photo-straw-tumbler-lilac-floral',
            'web-43817658', 'web-43808496', 'web-43500093'])
        body = draft['body']
        for key in flower['slots']:
            self.assertEqual(body['slots'][key]['variants'], flower['variants'])
        key = flower['slots'][1]
        body['slots'][key]['variants'].pop()
        revision = self.post('save', {'body': body, 'revision': draft['id']}).json['revision']
        self.assertEqual(self.client.get('/website-content/public?catalog=1').json, response)
        self.post('apply', {'revision': revision})
        current = self.client.get('/website-content/public?catalog=1').json
        family = next(f for f in current['catalogFamilies'] if f['key'] == flower['key'])
        self.assertIsNone(family['variants'][3])
        for key in family['slots']:
            self.assertEqual(current['body']['slots'][key]['variants'], family['variants'][:3])

    def test_reserved_position_cannot_displace_an_existing_product(self):
        key = 'catalog-web-43817658-v1'
        draft = self.client.get('/website-content/api/draft', query_string={'product': key}).json
        product = draft['newVariant']
        product['name']['en'] = 'Conflicting position'
        product['image'] = draft['body']['products']['mini-rose']['image']
        draft['body']['products'][key] = product
        self.assertEqual(self.post('save', {'revision': draft['id'], 'body': draft['body']}).status_code, 400)
        self.assertNotIn(key, self.store.read()['body']['products'])

    def test_unconfirmed_floral_photo_and_other_colour_are_removed_from_views(self):
        source = self.client.get('/website-content/public?catalog=1').json['body']
        flower = source['products']['web-7225273']
        self.assertEqual((flower['number'], flower['image'], flower['images']), ('7225273', '', []))
        box = source['products']['studio-slim-steel-box-blue']
        self.assertEqual(len(box['images']), 1)
        history = self.store.image_history(dict(kind='products', key='studio-slim-steel-box-blue', field='images'))
        self.assertTrue(any('slim-steel-box-brown-original' in entry['url'] for entry in history))
        replacement = source['products']['mini-rose']['image']
        flower['image'] = replacement
        self.assertEqual(self.post('save', {'revision': 1, 'body': source}).status_code, 200)
        self.assertEqual(self.store.read()['body']['products']['web-7225273']['image'], replacement)

    def test_snackbox_template_and_published_specs(self):
        key = 'catalog-web-43751068-v2'
        draft = self.client.get('/website-content/api/draft', query_string={'product': key}).json
        original = draft['body']['products']['web-43751068']
        style = draft['newVariant']
        self.assertTrue(all(p['features'] for p in draft['body']['products'].values()))
        self.assertEqual(style['name'], {'zh': '超大号硅胶饭盒', 'en': 'XL SILICONE SNACKBOX'})
        self.assertEqual(style['intro'], original['intro'])
        self.assertEqual(style['features'], original['features'])
        self.assertEqual(len(style['features']), 7)
        self.assertEqual(style['materials'][0]['value']['en'], 'Silicone')
        self.assertEqual(original['colourPrint']['en'], 'Blue & Green Camo')
        self.assertEqual((style['image'], style['images'], style['number']), ('', [], ''))
        self.assertEqual(style['colourPrint'], {'zh': '', 'en': ''})
        style['colourPrint'] = {'zh': '测试花色', 'en': 'Test print'}
        style['materials'][0]['value'] = {'zh': '测试材质', 'en': 'Test material'}
        style['image'] = original['image']
        draft['body']['products'][key] = style
        revision = self.post('save', {'body': draft['body'], 'revision': draft['id']}).json['revision']
        self.assertIsNone(self.client.get('/website-content/public').json['body'])
        self.assertEqual(self.post('apply', {'revision': revision}).status_code, 200)
        published = self.client.get('/website-content/public').json['body']['products']
        self.assertEqual(published[key], style)
        self.assertEqual(published['web-43751068'], original)

    def test_permissions(self):
        self.assertTrue(authorized(self.actor))
        for change in [{'department_id':'sales'}, {'account_type':'guest'}, {'is_active':False}]:
            self.assertFalse(authorized(self.actor | change))
        self.assertTrue(authorized(self.actor | {'role':'admin','department_id':'sales'}))
        for actor in [None, self.actor | {'department_id':'sales'}, self.actor | {'account_type':'guest'}]:
            self.actor = actor
            for path in ['/api/draft', '/images/' + 'a'*64 + '.webp']:
                self.assertEqual(self.client.get('/website-content'+path).status_code, 403)
            for path in ['/api/save', '/api/apply', '/api/images']:
                self.assertEqual(self.client.post('/website-content'+path, json={}, headers=self.headers).status_code,403)

    def test_save_publish_stale_and_idempotency(self):
        body = copy.deepcopy(self.seed)
        body['products']['silicone-lunchbox']['intro']['en'] = 'Updated description'
        saved = self.post('save', {'body':body,'revision':1})
        self.assertEqual(saved.status_code,200)
        revision = saved.json['revision']
        self.assertIsNone(self.client.get('/website-content/public').json['body'])
        self.assertEqual(self.post('apply', {'revision':1}).status_code,409)
        self.assertEqual(self.post('apply', {'revision':revision}).status_code,200)
        self.assertEqual(self.post('apply', {'revision':revision}).status_code,200)
        self.assertEqual(len(self.store.history()),1)
        self.assertEqual(self.client.get('/website-content/public').json['body'], body)
        self.assertEqual(self.post('save', {'body':self.seed,'revision':1}).status_code,409)

    def test_concurrent_saves_only_one_wins(self):
        def save(index):
            body = copy.deepcopy(self.seed)
            body['products']['silicone-lunchbox']['name']['en'] = str(index)
            try:
                return self.store.save(body,1,str(index))
            except Conflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save,[1,2]))
        self.assertEqual(sum(result is not None for result in results),1)

    def test_thumbnail_preserves_publication_boundary_and_original(self):
        upload = io.BytesIO()
        Image.new('RGBA', (800, 400), (50, 80, 210, 128)).save(upload, format='PNG')
        upload.seek(0)
        reply = self.client.post('/website-content/api/images', headers=self.headers,
                                 data={'file': (upload, 'style.png')})
        self.assertEqual(reply.status_code, 200)
        url = reply.json['url']
        public = url.removeprefix('/tools')
        small = public + '?size=thumb'
        self.assertEqual(self.client.get(small).status_code, 404)
        private = self.client.get(small.replace('/public/images/', '/images/'))
        self.assertIn('no-store', private.headers['Cache-Control'])
        with Image.open(io.BytesIO(private.data)) as image:
            self.assertEqual(image.size, (128, 64))
            self.assertEqual(image.mode, 'RGBA')
        private.close()
        body = copy.deepcopy(self.seed)
        body['products']['silicone-lunchbox']['image'] = url
        revision = self.post('save', {'body': body, 'revision': 1}).json['revision']
        self.post('apply', {'revision': revision})
        with self.client.get(small) as cached:
            self.assertIn('max-age=31536000', cached.headers['Cache-Control'])
            etag = cached.headers['ETag']
        with self.client.get(small, headers={'If-None-Match': etag}) as unchanged:
            self.assertEqual(unchanged.status_code, 304)
        with self.client.get(public) as original, Image.open(io.BytesIO(original.data)) as image:
            self.assertEqual(image.size, (800, 400))

    def test_upload_draft_is_private_until_published(self):
        output = io.BytesIO()
        Image.new('RGB',(4,4),'red').save(output,format='PNG'); output.seek(0)
        response = self.client.post('/website-content/api/images',data={'file':(output,'test.png')},headers=self.headers)
        self.assertEqual(response.status_code,200)
        url = response.json['url'].removeprefix('/tools')
        self.assertEqual(self.client.get(url).status_code,404)
        body = copy.deepcopy(self.seed)
        body['products']['silicone-lunchbox']['image'] = response.json['url']
        revision = self.post('save',{'body':body,'revision':1}).json['revision']
        self.post('apply',{'revision':revision})
        next_revision = self.post('save', {'body':self.seed,'revision':revision}).json['revision']
        self.post('apply', {'revision':next_revision})
        self.actor = None
        response = self.client.get(url)
        self.assertEqual(response.status_code,200)
        response.close()
        self.assertEqual(self.client.get('/website-content/public').status_code,200)

    def test_csrf_invalid_images_traversal_and_bad_schema(self):
        self.assertEqual(self.client.post('/website-content/api/apply',json={'revision':1}).status_code,403)
        response = self.client.post('/website-content/api/images',data={'file':(io.BytesIO(b'<svg/>'),'fake.png')},headers=self.headers)
        self.assertEqual(response.status_code,400)
        for change in ['https://example.com/image.png','/images/../../secret','/tools/website-content/public/images/'+'a'*64+'.webp']:
            body = copy.deepcopy(self.seed);body['products']['silicone-lunchbox']['image'] = change
            self.assertEqual(self.post('save',{'body':body,'revision':1}).status_code,400)
        body=copy.deepcopy(self.seed);body['slots']['bestsellers1']['variants']=['unknown']
        self.assertEqual(self.post('save',{'body':body,'revision':1}).status_code,400)
        self.assertEqual(self.store.read()['id'],1)

    def test_restore_preserves_published_history_and_creates_new_draft(self):
        body = copy.deepcopy(self.seed)
        body['products']['silicone-lunchbox']['intro']['en'] = 'Before rollback'
        body['slots']['bestsellers1']['name']['en'] = 'Slot before rollback'
        revision = self.post('save', {'body':body,'revision':1}).json['revision']
        self.post('apply', {'revision':revision})
        detail = self.client.get('/website-content/api/versions/1').json
        self.assertIn('silicone-lunchbox', detail['changes']['products'])
        self.assertIn('bestsellers1', detail['changes']['slots'])
        restored = self.post('restore', {'source':1,'revision':revision})
        self.assertEqual(restored.status_code,200)
        new_id = restored.json['revision']
        self.assertGreater(new_id,revision)
        self.assertEqual(self.store.read()['body'],self.seed)
        self.assertEqual(self.store.read(True)['body'],body)
        self.assertEqual(self.store.revision(revision)['body'],body)
        items = self.client.get('/website-content/api/versions').json['items']
        self.assertEqual(items[0]['source_revision'],1)
        self.assertEqual(self.post('restore', {'source':revision,'revision':revision}).status_code,409)
        self.post('apply', {'revision':new_id})
        self.assertEqual(self.store.read(True)['body'],self.seed)
        self.assertEqual(len(self.store.history()),2)
        self.assertEqual(self.post('restore', {'source':999,'revision':new_id}).status_code,400)
        self.assertEqual(self.store.read()['id'],new_id)

    def test_image_history_keeps_unsaved_uploads_previous_images_and_legacy_files(self):
        context = dict(kind='products',key='silicone-lunchbox',field='image')
        urls = []
        original = self.seed['products']['silicone-lunchbox']['image']
        for colour in ['red','blue']:
            output=io.BytesIO();Image.new('RGB',(4,4),colour).save(output,format='PNG');output.seek(0)
            response=self.client.post('/website-content/api/images',data={
                'file':(output,colour+'.png'),'context':json.dumps(context),'previous':urls[-1] if urls else original},headers=self.headers)
            self.assertEqual(response.status_code,200)
            urls.append(response.json['url'])
        result=self.client.get('/website-content/api/image-history',query_string={'context':json.dumps(context)}).json['items']
        self.assertTrue(set([original,*urls]).issubset({entry['url'] for entry in result}))
        self.assertTrue(any(entry.get('filename')=='blue.png' and entry['actor'].startswith('1 ·') for entry in result))
        self.assertEqual(self.store.read()['id'],1)  # uploads survive without Save
        for url in urls:
            self.assertTrue((self.store.root/'images'/url.rsplit('/',1)[-1]).is_file())
            self.assertEqual(self.client.get(url.removeprefix('/tools')).status_code,404)
        legacy=self.store.root/'images'/('b'*64+'.webp');legacy.write_bytes(b'legacy-preserved')
        self.store.initialize();self.store.initialize()
        result=self.client.get('/website-content/api/image-history?all=1').json['items']
        self.assertEqual(sum(entry['url'].endswith(legacy.name) for entry in result),1)
        self.assertTrue(set(urls).issubset({entry['url'] for entry in result}))

    def test_new_history_endpoints_are_guarded_and_validate_input(self):
        self.assertEqual(self.client.post('/website-content/api/restore',json={'source':1,'revision':1}).status_code,403)
        for value in [True,'1',-1,2**100]:
            self.assertEqual(self.post('restore', {'source':value,'revision':1}).status_code,400)
        for context in [{'kind':'products','key':'missing','field':'image'}, {'kind':[],'key':'x','field':'image'}, 'bad']:
            self.assertEqual(self.client.get('/website-content/api/image-history',query_string={'context':json.dumps(context)}).status_code,400)
        self.assertEqual(self.client.get('/website-content/api/versions?before=no').status_code,400)
        for actor in [None, self.actor | {'department_id':'sales'}]:
            self.actor=actor
            for endpoint in ['/api/image-history','/api/versions','/api/versions/1']:
                self.assertEqual(self.client.get('/website-content'+endpoint).status_code,403)
            self.assertEqual(self.post('restore', {'source':1,'revision':1}).status_code,403)

    def test_version_pagination_and_concurrent_rollback(self):
        for _ in range(52):
            self.store.restore(1,self.store.read()['id'],'tester')
        first=self.client.get('/website-content/api/versions').json
        second=self.client.get('/website-content/api/versions',query_string={'before':first['next']}).json
        self.assertEqual(len(first['items']),50)
        self.assertEqual(len(second['items']),3)
        self.assertIsNone(second['next'])
        expected=self.store.read()['id']
        def restore(_):
            try:return self.store.restore(1,expected,'tester')
            except Conflict:return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(x is not None for x in pool.map(restore,[1,2])),1)
