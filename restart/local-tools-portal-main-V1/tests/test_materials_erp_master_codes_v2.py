"""Default master codes follow existing series without changing saved identities."""
import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.inventory_store import initialize, add_master
from portal_tools.materials_erp.master_store import KINDS, next_master_code
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.operations_web import register_operations_v2


class MasterCodesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'erp.db'
        initialize(self.path)

    def suggest(self, kind):
        with connect(self.path) as db:
            return next_master_code(db, kind)

    def test_mixed_series_disabled_and_numeric_order(self):
        for code in ['GYS00009', 'GYS00099', 'GYS00191', 'S999']:
            add_master(self.path, 'supplier', code=code, name=code, actor_id=1)
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET active=0 WHERE code='GYS00191'")
        self.assertEqual(self.suggest('supplier'), 'GYS00192')
        self.assertEqual(self.suggest('employee'), 'ZY001')

    def test_empty_families_and_non_numeric_units(self):
        expected = ['SP001', 'CK001', 'CW001', 'GYS00001', 'BM001', 'ZY001', 'HB001', 'DW001']
        self.assertEqual([self.suggest(kind) for kind in KINDS], expected)
        add_master(self.path, 'unit', code='kg', name='千克', actor_id=1)
        self.assertEqual(self.suggest('unit'), 'DW001')
        with self.assertRaises(ValueError):
            self.suggest('invalid')

    def test_case_insensitive_series_and_width_overflow(self):
        for code in ['abc009', 'ABC999']:
            add_master(self.path, 'supplier', code=code, name=code, actor_id=1)
        self.assertEqual(self.suggest('supplier'), 'ABC1000')
        add_master(self.path, 'warehouse', code='0099', name='仓库', actor_id=1)
        self.assertEqual(self.suggest('warehouse'), '0100')

    def test_create_prefill_manual_save_error_and_duplicate(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/materials-erp/v2/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda: self.path, require_access=lambda *_: None,
                              current_user_id=lambda: 1, csrf_token=lambda: 'csrf', can_write=lambda: True)
        client = app.test_client()
        url = '/materials-erp/v2/master?kind=supplier&create=1&q=missing&status=disabled'
        self.assertIn('name="code" value="GYS00001"', client.get(url).get_data(as_text=True))
        data = dict(kind='supplier', csrf_token='csrf', code='CUSTOM010', name='')
        bad = client.post(url, data=data)
        self.assertEqual(bad.status_code, 400)
        self.assertIn('name="code" value="CUSTOM010"', bad.get_data(as_text=True))
        data['name'] = '手动供应商'
        self.assertEqual(client.post(url, data=data).status_code, 302)
        self.assertIn('name="code" value="CUSTOM011"', client.get(url).get_data(as_text=True))
        self.assertEqual(client.post(url, data=data).status_code, 400)
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM erp_basic_records_v2 WHERE kind='supplier'").fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
