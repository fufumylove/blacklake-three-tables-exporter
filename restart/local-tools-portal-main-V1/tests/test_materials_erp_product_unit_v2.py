"""Unit selection must not reinterpret quantities or erase legacy records."""
import json
import tempfile
import unittest
from pathlib import Path

from portal_tools.materials_erp.inventory_store import add_master, initialize, create_inventory_doc
from portal_tools.materials_erp.master_store import record, update_master
from portal_tools.materials_erp.sales_store import connect
from tests import test_materials_erp_master_v2 as master_tests


class ProductUnitTest(unittest.TestCase):
    client = master_tests.MasterTest.client

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'erp.db'
        self.unit = add_master(self.path, 'unit', code='M', name='米', fields={'symbol':'m','english_name':'Metre'}, actor_id=1)

    def product(self, code='P', **values):
        return add_master(self.path, 'product', code=code, name='演示面料', actor_id=1, **values)

    def get(self, identifier):
        with connect(self.path) as db:
            return dict(record(db, 'product', identifier))

    def change(self, identifier, **values):
        item = self.get(identifier)
        update_master(self.path, 'product', identifier, values={**item, **values}, expected_revision=item['revision'], actor_id=1)

    def test_legacy_manual_units_not_auto_linked_and_explicit_selection(self):
        manual = self.product(unit='米')
        initialize(self.path)
        self.assertIsNone(self.get(manual)['unit_id'])
        linked = self.product('LINKED', unit_id=str(self.unit), unit='untrusted text')
        saved = self.get(linked)
        self.assertEqual((saved['unit'], saved['unit_id']), ('米', self.unit))
        self.assertEqual(json.loads(saved['unit_json'])['symbol'], 'm')
        self.change(manual, unit_id=str(self.unit), unit='')
        self.assertEqual(self.get(manual)['unit'], '米')
        self.change(manual, unit_id='', unit='码')
        self.assertEqual((self.get(manual)['unit_id'], self.get(manual)['unit_json']), (None, '{}'))
        with connect(self.path) as db:
            history = db.execute('SELECT after_json FROM erp_master_history_v2 ORDER BY id').fetchall()
        self.assertEqual(json.loads(history[0][0])['unit_id'], self.unit)
        self.assertIsNone(json.loads(history[1][0])['unit_id'])

    def test_renamed_or_disabled_master_keeps_saved_product_unit(self):
        product = self.product(unit_id=self.unit)
        snapshot = self.get(product)['unit_json']
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='米新名称',active=0 WHERE id=?", (self.unit,))
        self.change(product, name='更名面料')
        self.assertEqual((self.get(product)['unit'], self.get(product)['unit_json']), ('米',snapshot))
        old = self.get(product)
        old.pop('unit_id')
        update_master(self.path, 'product', product, values=old, expected_revision=old['revision'], actor_id=1)
        old.update(unit='公斤')
        with self.assertRaisesRegex(ValueError, '先切换'):
            update_master(self.path, 'product', product, values=old, expected_revision=2, actor_id=1)
        with self.assertRaisesRegex(ValueError, '已停用'):
            self.product('OTHER', unit_id=self.unit)
        page = self.client().get(f'/materials-erp/v2/master/product/{product}').get_data(as_text=True)
        self.assertIn('M · 米（已保存）', page)
        editor = page.split('id="master-edit"', 1)[1].split('</form>', 1)[0]
        self.assertNotIn('米新名称', editor)
        self.assertIn('M · 米新名称（已停用）', page)
        self.assertIn('商品保存单位：米', page)
        printed = self.client().get('/materials-erp/v2/print/master/0?category=product').get_data(as_text=True)
        self.assertIn('米', printed)
        self.assertNotIn('米新名称', printed)

    def test_used_product_rejects_unit_identity_change_even_same_name(self):
        product = self.product(unit_id=self.unit)
        other = add_master(self.path, 'unit', code='M2', name='米', actor_id=1)
        warehouse = add_master(self.path, 'warehouse', code='W', name='仓库', actor_id=1)
        location = add_master(self.path, 'location', code='L', name='仓位', warehouse_id=warehouse, actor_id=1)
        create_inventory_doc(self.path, doc_no='D', kind='其他入库', actor_id=1,
            lines=[dict(product_id=product, warehouse_id=warehouse, location_id=location, quantity='2')])
        for changes in ({'unit_id':other}, {'unit_id':'','unit':'米'}):
            with self.assertRaisesRegex(ValueError, '已使用'):
                self.change(product, name='不应保存', **changes)
        self.assertEqual(self.get(product)['revision'], 0)
        self.assertEqual(self.get(product)['name'], '演示面料')
        self.change(product, name='可以更名')
        self.assertEqual(self.get(product)['unit_id'], self.unit)

    def test_invalid_unit_choice_rolls_back(self):
        wrong_kind = add_master(self.path, 'currency', code='CNY', name='人民币', actor_id=1)
        product = self.product(unit='个')
        for choice in (wrong_kind, '99999', '-1', '1.0', '１２', '9'*30):
            with self.assertRaises(ValueError):
                self.change(product, name='不应保存', unit_id=choice)
            self.assertEqual(self.get(product)['revision'], 0)
        with self.assertRaises(ValueError):
            self.change(product, unit='x'*161, unit_id='')
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_master_history_v2').fetchone()[0], 0)

    def test_http_no_script_error_retention_permissions_and_stale_revision(self):
        client = self.client()
        url = '/materials-erp/v2/master?kind=product'
        values = dict(category='CP', csrf_token='csrf', code='HTTP', name='面料HTTP', unit_id=str(self.unit), unit='')
        self.assertEqual(client.post(url, data=values).status_code, 302)
        with connect(self.path) as db:
            product = db.execute("SELECT id FROM erp_products_v2 WHERE code='HTTP'").fetchone()[0]
        url = f'/materials-erp/v2/master/product/{product}'
        values.update(revision='0', action='save', name='保留输入', unit_id='9999')
        result = client.post(url, data=values)
        self.assertEqual(result.status_code, 400)
        self.assertIn('value="保留输入"', result.get_data(as_text=True))
        self.assertIn('value="9999" selected', result.get_data(as_text=True))
        self.assertIn('data-has-submitted="1"', result.get_data(as_text=True))
        values.update(unit_id=str(self.unit))
        self.assertEqual(client.post(url, data={**values, 'csrf_token':'bad'}).status_code, 403)
        self.assertEqual(client.post(url, data=values).status_code, 302)
        self.assertEqual(client.post(url, data=values).status_code, 400)
        self.actions = {'view','print'}
        self.assertEqual(client.post(url, data={**values,'revision':'1'}).status_code, 403)
        self.assertNotIn('保存资料', client.get(url).get_data(as_text=True))
