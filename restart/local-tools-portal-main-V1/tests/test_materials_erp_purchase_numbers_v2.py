"""Daily purchase number suggestions and editable new-order form behavior."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

from portal_tools.materials_erp.inventory_store import initialize, add_master
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.purchase_store import next_purchase_order_no
from portal_tools.materials_erp.sales_store import connect


class PurchaseNumbersTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'erp.db'
        initialize(self.path)
        clock = patch('portal_tools.materials_erp.purchase_store.datetime')
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        # 16:30 UTC is already the next day in Shanghai.
        self.clock.now.side_effect = lambda zone: datetime(2026, 11, 5, 16, 30, tzinfo=timezone.utc).astimezone(zone)

    def suggest(self):
        with connect(self.path) as db:
            return next_purchase_order_no(db)

    def insert(self, code, status='未审核'):
        with connect(self.path) as db:
            db.execute('INSERT INTO erp_purchase_orders_v2(order_no,supplier,currency,created_by,status) VALUES(?,?,?,?,?)',
                       (code, '供方', 'CNY', 1, status))

    def test_daily_max_including_deleted_and_custom_numbers(self):
        self.assertEqual(self.suggest(), 'CGDD-20261106-00001')
        for code in ('CGDD-20261105-99999', 'CGDD-20261106-00002',
                     'CGDD-20261106-00010', 'CUSTOM99999', 'CGDD-20261106-88888-X'):
            self.insert(code)
        self.insert('cgdd-20261106-00012', '已删除')
        self.assertEqual(self.suggest(), 'CGDD-20261106-00013')
        self.assertEqual(self.suggest(), 'CGDD-20261106-00013')

    def test_sequence_overflows_without_truncation(self):
        self.insert('CGDD-20261106-99999')
        self.assertEqual(self.suggest(), 'CGDD-20261106-100000')

    def test_new_form_save_manual_code_and_error_retention(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda: self.path, require_access=lambda *_: None,
                               current_user_id=lambda: 1, csrf_token=lambda: 'csrf', can_write=lambda: True)
        client = app.test_client()
        url = '/materials-erp/v2/purchase?create=1'
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="order_no" value="CGDD-20261106-00001"', response.get_data(as_text=True))
        product = add_master(self.path, 'product', code='P1', name='商品', unit='个', actor_id=1)
        data = dict(csrf_token='csrf', order_no='CGDD-20261106-00001', supplier='供方',
                    currency='CNY', product_id=str(product), quantity='1', tax_price='2', tax_rate='0')
        self.assertEqual(client.post(url, data=data).status_code, 302)
        self.assertIn('name="order_no" value="CGDD-20261106-00002"', client.get(url).get_data(as_text=True))
        data.update(order_no='MANUAL-007', quantity='invalid')
        bad = client.post(url, data=data)
        self.assertEqual(bad.status_code, 400)
        self.assertIn('name="order_no" value="MANUAL-007"', bad.get_data(as_text=True))
        data['quantity'] = '3'
        self.assertEqual(client.post(url, data=data).status_code, 302)
        self.assertEqual(client.post(url, data=data).status_code, 409)
        with connect(self.path) as db:
            self.assertEqual([row[0] for row in db.execute('SELECT order_no FROM erp_purchase_orders_v2 ORDER BY id')],
                             ['CGDD-20261106-00001', 'MANUAL-007'])


if __name__ == '__main__':
    unittest.main()
