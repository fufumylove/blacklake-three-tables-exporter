from __future__ import annotations
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from packaging_approval_store import create_project, get_product_association
from portal_tools.packaging_approval.product_context import PackagingProductReader, review_product_context
from portal_tools.packaging_approval.product_routes import register_packaging_product_routes
from processors.packaging_ai_review import build_packaging_ai_review_messages
from tests.changxiang_settlement_fixture import SettlementCanonicalFixture


class PackagingProductContextTests(unittest.TestCase):
    def setUp(self):
        fixture = SettlementCanonicalFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.root = fixture.root
        self.row = {'rid': 'synthetic-product-1', 'ItemNo': '43700001', 'khcpbh': '144000001',
                    'CHNItemName': '测试水杯', 'ENGItemName': 'TEST CUP', 'Barcode': '9340000000010',
                    'CHNSpecification': '500ml', 'ENGSpecification': '500ml', 'Country': '', 'Unit': 'PCS',
                    'PurchasePrice': 999, 'SalesPrice': 1000, 'realname': 'private-person', 'Memo': 'private'}
        fixture.publish('Items', '产品资料', [self.row])
        fixture.publish('Wage', '员工工资', [{'rid': 'wage-1', 'ItemNo': '43700001', 'salary': 'private'}])
        self.reader = PackagingProductReader(self.root)
        self.db = self.root / 'packaging.db'
        self.project = create_project(self.db, title='测试稿件', created_by_user_id=7)
        self.user = {'id': 7}
        self.manage = True
        self.read_allowed = True
        self.app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        self.app.secret_key = 'synthetic-test-key'
        self.app.add_url_rule('/favicon.ico', endpoint='favicon', view_func=lambda: '')
        self.app.add_url_rule('/detail/<int:project_id>', endpoint='packaging_approval_project_detail', view_func=lambda project_id: 'detail')
        register_packaging_product_routes(self.app, ensure_db=lambda: self.db,
            reader_factory=lambda: self.reader, current_user=lambda: self.user,
            can_manage=lambda project: self.manage, can_read=lambda: self.read_allowed, csrf_token=lambda: 'synthetic-csrf')
        self.client = self.app.test_client()
        self.url = f"/packaging-approval/projects/{self.project['id']}/product"

    def form(self, **kwargs):
        return {'csrf_token': 'synthetic-csrf', 'module': '产品资料', 'rid': self.row['rid'], 'linked_at': '0', 'generation_id': 'generation-Items-产品资料', **kwargs}

    def test_search_and_read_project_only_whitelisted_product_fields(self):
        for query in ['43700001', '144000001', 'TEST CUP', '水杯', '9340000000010']:
            product = self.reader.search(query)['results'][0]
            self.assertEqual(product['rid'], self.row['rid'])
            self.assertNotIn('PurchasePrice', product['fields'])
            self.assertNotIn('private', json.dumps(product))
        product = self.reader.read('产品资料', self.row['rid'])
        self.assertEqual(product['fields']['Country'], '')
        self.assertTrue(product['synced_label'])
        self.assertEqual(self.client.get(self.url, query_string={'q': '测试'}).status_code, 200)

    def test_manual_association_survives_wrong_artwork_keycode_and_is_read_back(self):
        self.client.post(self.url, data=self.form())
        association = get_product_association(self.db, self.project['id'])
        context = review_product_context(self.reader, association)
        messages = build_packaging_ai_review_messages(project={'keycode': '43799999'}, version={},
            extraction={'combined_text': 'KEYCODE 43799999 TEST CUP'}, product_context=context)
        self.assertEqual(context['product']['fields']['ItemNo'], '43700001')
        self.assertIn('43799999', messages[1]['content'])
        self.assertIn('43700001', messages[1]['content'])
        self.assertIn('客户产品编号是不同字段', messages[0]['content'])
        self.assertIn('资料来源冲突', messages[0]['content'])
        self.assertIn('not_checked', messages[0]['content'])
        # Audit timestamps may contain 999; inspect the product projection.
        self.assertNotIn('999', json.dumps(context['product']))
        self.assertNotIn('PurchasePrice', context['product']['fields'])
        self.assertNotIn('SalesPrice', context['product']['fields'])

    def test_missing_duplicate_and_unpublished_product_fail_closed(self):
        self.assertEqual(review_product_context(self.reader, None)['status'], 'unlinked')
        self.assertEqual(review_product_context(self.reader, {'module':'产品资料','rid':'missing'})['status'], 'unavailable')
        with sqlite3.connect(self.fixture.db) as c:
            c.execute("UPDATE module_generations SET status='receiving' WHERE table_name='Items'")
        self.client.post(self.url, data=self.form())
        self.assertIsNone(get_product_association(self.db, self.project['id']))

    def test_csrf_permissions_cross_module_and_tampered_rid_leave_state_unchanged(self):
        self.assertEqual(self.client.post(self.url, data=self.form(csrf_token='wrong')).status_code, 403)
        self.manage = False
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, data=self.form()).status_code, 403)
        self.manage = True
        self.user = None
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.user = {'id':7}
        for form in [self.form(module='员工工资', rid='wage-1'), self.form(rid='../file'), self.form(rid='missing')]:
            self.client.post(self.url, data=form)
            self.assertIsNone(get_product_association(self.db, self.project['id']))

    def test_mirror_permission_is_required_even_for_project_manager(self):
        self.read_allowed = False
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, data=self.form()).status_code, 403)
        self.assertIsNone(get_product_association(self.db, self.project['id']))
        self.assertEqual(review_product_context(self.reader, None, can_read=False)['status'], 'denied')

    def test_stale_selection_cannot_overwrite_and_unlink_requires_current_revision(self):
        self.client.post(self.url, data=self.form())
        association = get_product_association(self.db, self.project['id'])
        self.client.post(self.url, data=self.form(action='unlink'))
        self.assertEqual(get_product_association(self.db,self.project['id'])['linked_at'], association['linked_at'])
        self.client.post(self.url, data=self.form(action='unlink', linked_at=str(association['linked_at'])))
        self.assertIsNone(get_product_association(self.db,self.project['id']))

    def test_duplicate_rid_is_not_silently_selected(self):
        with sqlite3.connect(self.fixture.db) as c:
            c.execute('INSERT INTO generation_rows SELECT generation_id, 99, row_identity, row_digest FROM generation_rows WHERE generation_id=?', ('generation-Items-产品资料',))
            c.execute("UPDATE active_modules SET row_count=2 WHERE table_name='Items'")
        with self.assertRaises(ValueError):
            self.reader.read('产品资料', self.row['rid'])

    def test_saved_review_does_not_expose_mirror_values_without_permission(self):
        import app as portal
        review = {'status': 'success', 'summary': 'private-reference-value', 'raw_response': 'private-reference-value',
                  'result_json': json.dumps({'summary': 'private-reference-value', 'product_context': {'status': 'linked', 'product': {'fields': {'ItemNo': 'private-reference-value'}}}})}
        with portal.app.test_request_context(), patch.object(portal, '_packaging_product_can_read', return_value=False):
            result = portal._packaging_approval_ai_review_view(review, version={})
        self.assertNotIn('private-reference-value', json.dumps(result))
        self.assertEqual(result['product_context']['status'], 'denied')

    def test_actual_review_flow_sends_and_persists_independent_product_context(self):
        import app as portal
        from packaging_approval_store import add_version, get_ai_review
        from flask import g
        self.client.post(self.url, data=self.form())
        version = add_version(self.db, project_id=self.project['id'], version_label='V1',
                              original_name='synthetic.pdf', stored_relpath='synthetic.pdf')
        file = self.root / 'synthetic.pdf'
        file.write_bytes(b'%PDF-1.4 synthetic')
        model_payload = {'summary':'Keycode 不一致', 'risk_level':'high', 'issues':[], 'checks':[], 'limitations':[]}
        from contextlib import ExitStack
        with portal.app.test_request_context(), ExitStack() as stack:
            g.auth_user = {'id':7, 'display_name':'Synthetic'}
            patches = {'_ensure_packaging_approval_db': lambda: self.db,
                       '_packaging_product_can_read': lambda: True,
                       '_current_user_id': lambda:7,
                       '_assistant_ready_status': lambda:(True,''),
                       '_assistant_api_key': lambda:'synthetic',
                       '_packaging_approval_version_path': lambda _version:file,
                       '_packaging_reference_review_context': lambda *args:{},
                       '_packaging_approval_record_event': lambda *args,**kwargs:None,
                       'log_ai_event': lambda *args,**kwargs:None,
                       'extract_pdf_text_for_ai_review': lambda *args:{'combined_text':'KEYCODE 43799999 TEST CUP', 'extracted_char_count':28}}
            for name,value in patches.items(): stack.enter_context(patch.object(portal,name,side_effect=value))
            stack.enter_context(patch.object(portal,'CHANGXIANG_STATE_DIR',self.root))
            model = stack.enter_context(patch.object(portal,'run_packaging_ai_review',return_value=(model_payload,'{}')))
            review = portal._run_packaging_approval_ai_review_for_version(self.project,version)
            sent = json.dumps(model.call_args.kwargs['messages'])
            self.assertIn('43700001', sent)
            self.assertIn('43799999', sent)
            self.assertNotIn('PurchasePrice', sent)
        stored = get_ai_review(self.db,review['id'])
        payload = json.loads(stored['result_json'])
        self.assertEqual(payload['product_context']['product']['rid'],self.row['rid'])
        self.assertTrue(payload['product_context']['product']['synced_label'])

    def test_generation_changes_and_large_results_are_explicit(self):
        actual = self.reader.reader.read_query
        def changed(**kwargs):
            value = actual(**kwargs)
            value['active_generation_id'] = 'changed'
            return value
        with patch.object(self.reader.reader, 'read_query', side_effect=changed):
            with self.assertRaises(ValueError):
                self.reader.read('产品资料', self.row['rid'])
        for query in ['', 'a', 'x'*101]:
            with self.assertRaises(ValueError):
                self.reader.search(query)


if __name__ == '__main__':
    unittest.main()
