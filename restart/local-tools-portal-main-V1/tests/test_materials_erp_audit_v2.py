"""Audit searches must retain both streams and page beyond the old 200-row limit."""
import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.audit_query import query_audit
from portal_tools.materials_erp.inventory_store import initialize
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.operations_web import register_operations_v2


class AuditQueryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'erp.db'
        initialize(self.path)
        with connect(self.path) as db:
            db.executemany('INSERT INTO erp_operation_log_v2(entity,entity_id,action,actor_id,created_at) VALUES(?,?,?,?,?)',
                [('purchase', i, '审核', 7, '2026-10-29 10:00:00') for i in range(205)])
            db.executemany('INSERT INTO sales_import_audit_v2(order_no,action,actor_id,created_at) VALUES(?,?,?,?)',
                [('SO-001', '新增', 8, '2026-10-28 00:00:00'), ('SO-%_002', '修改订单', 7, '2026-10-29 23:59:59')])

    def query(self, **args):
        with connect(self.path) as db:
            return query_audit(db, args)

    def test_stable_pages_cover_both_streams_without_duplicates(self):
        pages = [self.query(page=str(n)) for n in range(1, 6)]
        rows = [r for p in pages for r in p['rows']]
        self.assertEqual(len(rows), 207)
        self.assertEqual(len({(r['source'], r['id']) for r in rows}), 207)
        self.assertEqual(rows[0]['entity_id'], 'SO-%_002')
        self.assertEqual(rows[-1]['entity_id'], 'SO-001')
        self.assertEqual(self.query(page='999')['rows'], pages[-1]['rows'])
        self.assertEqual(self.query()['rows'], pages[0]['rows'])

    def test_literal_search_entity_and_inclusive_dates(self):
        result = self.query(q='%_', entity='sales_order', date_from='2026-10-29', date_to='2026-10-29')
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['rows'][0]['entity_id'], 'SO-%_002')
        self.assertEqual(self.query(q="' OR 1=1 --")['total'], 0)
        self.assertEqual(self.query(q='审核', entity='sales_order')['total'], 0)
        self.assertEqual(self.query(q='8')['total'], 39)  # record IDs containing 8 plus actor 8
        self.assertEqual(self.query(date_to='2026-10-28')['total'], 1)
        self.assertEqual(self.query(q='不存在')['pages'], 1)

    def test_invalid_filters_and_http_access_boundary(self):
        for args in [dict(page='x'), dict(date_from='2026-02-30'), dict(date_from='2026-10-30',date_to='2026-10-29'),dict(entity='unknown')]:
            with self.assertRaises(ValueError):
                self.query(**args)
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda:'')
        self.admin = True
        register_operations_v2(app, db_path=lambda:self.path, require_access=lambda *_:None,
            current_user_id=lambda:7, csrf_token=lambda:'csrf', can_write=lambda:self.admin,
            list_users=lambda:[dict(id=7,username='demo',display_name='演示用户')])
        client=app.test_client()
        html=client.get('/materials-erp/v2/settings?view=logs&entity=purchase&q=审核').get_data(as_text=True)
        self.assertIn('演示用户',html)
        self.assertIn('page=2',html)
        self.assertIn('entity=purchase',html)
        self.assertIn('共 205 条',html)
        self.assertEqual(client.get('/materials-erp/v2/settings?view=logs&date_from=bad').status_code,400)
        self.admin=False
        self.assertEqual(client.get('/materials-erp/v2/settings?view=logs').status_code,403)


if __name__ == '__main__':
    unittest.main()
