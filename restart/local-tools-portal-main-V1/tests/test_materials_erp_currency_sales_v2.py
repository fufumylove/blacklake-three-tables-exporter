"""Sales currency identity, historical rendering and atomic legacy write paths."""
import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.sales_store import (connect, initialize, create_sales_order,
    update_order_details, update_order_prices, import_orders)
from portal_tools.materials_erp.purchase_contract import decode
from portal_tools.materials_erp.print_web import document
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2


class SalesCurrencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'erp.db'
        self.product = add_master(self.path, 'product', code='P1', name='餐盒', unit='个', actor_id=1)
        self.usd = add_master(self.path, 'currency', code='USD', name='美元', fields={'symbol':'$'}, actor_id=1)
        self.cny = add_master(self.path, 'currency', code='CNY', name='人民币', fields={'symbol':'¥'}, actor_id=1)
        self.department = add_master(self.path, 'department', code='D1', name='采购部', actor_id=1)
        self.header = dict(order_no='S1', order_on='2026-10-29', customer_code='C1', customer_name='测试客户', po_number='PO1', currency='旧表单文本', currency_id=self.usd)
        self.line = dict(product_id=self.product, quantity='2', tax_price='3.25', tax_rate='0', delivery_on='2026-12-01')
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        self.denied = False
        options = dict(db_path=lambda:self.path, require_access=lambda *_:None, current_user_id=lambda:1,
            csrf_token=lambda:'csrf', can_write=lambda:True, can_action=lambda m,a:not (self.denied and a=='create'))
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        self.client = app.test_client()

    def create(self, **overrides):
        return create_sales_order(self.path, header=dict(self.header, **overrides), lines=[self.line], actor_id=1)

    def read(self, identifier):
        with connect(self.path) as db:
            return dict(db.execute('SELECT * FROM sales_orders_v2 WHERE id=?', (identifier,)).fetchone()), [dict(r) for r in db.execute('SELECT * FROM sales_order_lines_v2 WHERE order_id=? ORDER BY line_no', (identifier,))]

    def edit(self, identifier, **overrides):
        order, lines = self.read(identifier)
        update_order_details(self.path, identifier, header=dict(order, **overrides), lines=lines,
            expected_ids=[str(l['id']) for l in lines], expected_revision=order['revision'], actor_id=1)

    def test_snapshot_preserved_across_master_edits_disable_and_print(self):
        identifier = self.create()
        original, _ = self.read(identifier)
        self.assertEqual(original['currency'], 'USD')
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='新名称',symbol='US$',active=0 WHERE id=?", (self.usd,))
        self.edit(identifier, currency='tampered')
        saved, _ = self.read(identifier)
        self.assertEqual(saved['currency_json'], original['currency_json'])
        self.assertEqual(saved['currency'], 'USD')
        with connect(self.path) as db:
            printed = document(db, 'sales', identifier)
        self.assertIn(('币别', 'USD · 美元（$）'), printed['headers'])
        page = self.client.get(f'/materials-erp/v2/sales/{identifier}').get_data(as_text=True)
        self.assertIn('当前关联资料不可选 · 美元', page)
        self.assertIn('6.50 USD', page)
        self.edit(identifier, currency_id=self.cny)
        self.assertEqual(self.read(identifier)[0]['currency'], 'CNY')
        self.edit(identifier, currency_id='', currency='手工约定')
        self.assertIsNone(self.read(identifier)[0]['currency_id'])
        self.assertEqual(decode(self.read(identifier)[0]['currency_json']), {})

    def test_invalid_selection_and_stale_edit_roll_back(self):
        identifier = self.create()
        before = self.read(identifier)
        for invalid in (self.department, 999, '-1', '1.0', '１'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.edit(identifier, currency_id=invalid)
            self.assertEqual(self.read(identifier), before)
            with self.assertRaises(ValueError):
                self.create(order_no='BAD', currency_id=invalid)
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?', (self.cny,))
        with self.assertRaisesRegex(ValueError, '停用'):
            self.edit(identifier, currency_id=self.cny)
        order, lines = before
        with self.assertRaisesRegex(ValueError, '订单已变化'):
            update_order_details(self.path, identifier, header=order, lines=lines,
                expected_ids=[str(l['id']) for l in lines], expected_revision=-1, actor_id=1)
        self.assertEqual(self.read(identifier), before)

    def test_legacy_price_update_preserves_identity_and_rejects_silent_change(self):
        identifier = self.create()
        order, lines = self.read(identifier)
        prices = {str(l['id']):dict(tax_price='4',tax_rate='0') for l in lines}
        with self.assertRaisesRegex(ValueError, '手工填写'):
            update_order_prices(self.path, identifier, currency='CNY', lines=prices, actor_id=1)
        self.assertEqual(self.read(identifier), (order, lines))
        update_order_prices(self.path, identifier, currency='USD', lines=prices, actor_id=1)
        saved, _ = self.read(identifier)
        self.assertEqual(saved['currency_json'], order['currency_json'])
        update_order_prices(self.path, identifier, currency='USD', currency_id=self.cny, lines=prices, actor_id=1)
        self.assertEqual(self.read(identifier)[0]['currency'], 'CNY')

    def test_import_overwrite_preserves_identity_or_rejects_entire_order(self):
        identifier = self.create()
        order, lines = self.read(identifier)
        item = dict(order, **{k:v for k,v in lines[0].items() if k not in order}, source_row=4)
        parsed = dict(items=[dict(item, currency='CNY')], errors=[])
        result = import_orders(self.path, parsed, mode='覆盖新增', actor_id=1)
        self.assertEqual(result['imported'], [])
        self.assertIn('手工填写', result['failures'][0]['reason'])
        self.assertEqual(self.read(identifier), (order, lines))
        result = import_orders(self.path, dict(items=[dict(item, tax_price='5')],errors=[]), mode='覆盖新增',actor_id=1)
        self.assertEqual(result['imported'], ['S1'])
        self.assertEqual(self.read(identifier)[0]['currency_json'], order['currency_json'])

    def test_web_retains_selection_on_error_and_checks_permissions(self):
        form = dict(self.header, **self.line, csrf_token='csrf')
        response = self.client.post('/materials-erp/v2/sales/new', data=dict(form, quantity='0'))
        self.assertEqual(response.status_code, 409)
        self.assertIn('USD · 美元', response.get_data(as_text=True))
        response = self.client.post('/materials-erp/v2/sales/new', data=form)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.post('/materials-erp/v2/sales/new', data=dict(form,csrf_token='bad')).status_code,403)
        self.denied = True
        self.assertEqual(self.client.post('/materials-erp/v2/sales/new', data=form).status_code,403)
        self.assertIn('USD · 美元（$）', self.client.get(response.location).get_data(as_text=True))

    def test_standalone_sales_migration_keeps_manual_import_working(self):
        path = self.path.with_name('standalone.db')
        initialize(path)
        item = dict(self.header, **self.line, source_row=1, notes='', product_code='P1', product_name='餐盒',unit='个')
        result = import_orders(path, dict(items=[item],errors=[]), mode='新增',actor_id=1)
        self.assertEqual(result['imported'], ['S1'])
        initialize(path)
        with connect(path) as db:
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertIsNone(db.execute('SELECT currency_id FROM sales_orders_v2').fetchone()[0])
