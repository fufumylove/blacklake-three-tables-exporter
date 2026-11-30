"""Supplier selection keeps a stable identity and an editable contract snapshot."""
import unittest
import tempfile
from pathlib import Path
from flask import Flask

from portal_tools.materials_erp.inventory_store import add_master, initialize
from portal_tools.materials_erp.purchase_store import create_purchase_order, update_purchase_order
from portal_tools.materials_erp.purchase_contract import decode, purchase_document
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.operations_web import register_operations_v2


class SupplierPurchaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'erp.db'
        self.product = add_master(self.path, 'product', code='M1', name='原料', unit='米', actor_id=1)
        self.supplier = add_master(self.path, 'supplier', code='S1', name='供方甲', actor_id=1,
            fields=dict(contact_name='甲联系人', phone='000-111', address='甲演示地址', payment_terms='验收后 30 天'))
        self.other = add_master(self.path, 'supplier', code='S2', name='供方乙', actor_id=1,
            fields=dict(contact_name='乙联系人', phone='000-222', address='乙演示地址', payment_terms='验收后 45 天'))
        self.department = add_master(self.path, 'department', code='D1', name='采购部', actor_id=1)
        self.denied = None
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda:self.path, require_access=lambda *_:None,
            current_user_id=lambda:1, csrf_token=lambda:'csrf', can_write=lambda:True,
            can_action=lambda m,a:a != self.denied)
        self.client = app.test_client()

    def create(self, **overrides):
        values = dict(order_no='P1', supplier='伪造的名称', supplier_id=self.supplier,
            currency='USD', actor_id=1, lines=[dict(product_id=self.product, quantity='3', tax_price='1.25', tax_rate='0')])
        values.update(overrides)
        return create_purchase_order(self.path, **values)

    def read(self, identifier):
        with connect(self.path) as db:
            return dict(db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (identifier,)).fetchone())

    def edit(self, identifier, **overrides):
        order = self.read(identifier)
        with connect(self.path) as db:
            lines = [dict(r) for r in db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?', (identifier,))]
        values = dict(supplier=order['supplier'], currency=order['currency'], lines=lines,
            expected_ids=[str(r['id']) for r in lines], expected_revision=order['revision'], actor_id=1)
        values.update(overrides)
        update_purchase_order(self.path, identifier, **values)

    def test_snapshot_rename_same_identity_override_and_unlink(self):
        identifier = self.create(contract={'supplier_phone':'本次联系电话', 'buyer_name':'合同需方'})
        order = self.read(identifier)
        self.assertEqual(order['supplier'], '供方甲')
        self.assertEqual(order['supplier_id'], self.supplier)
        self.assertEqual(decode(order['contract_json'])['payment_terms'], '验收后 30 天')
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='甲新名称',contact_name='甲新联系人',payment_terms='新条款',active=0 WHERE id=?", (self.supplier,))
        self.edit(identifier, supplier_id=str(self.supplier), contract={'quality_terms':'验收标准'})
        saved = self.read(identifier)
        self.assertEqual(saved['supplier'], '供方甲')
        contract = decode(saved['contract_json'])
        self.assertEqual(contract['supplier_contact'], '甲联系人')
        self.assertEqual(contract['supplier_phone'], '本次联系电话')
        self.assertEqual(contract['payment_terms'], '验收后 30 天')
        self.assertEqual(contract['quality_terms'], '验收标准')
        with self.assertRaisesRegex(ValueError, '手工填写'):
            self.edit(identifier, supplier='未经关联的新供应商')
        self.edit(identifier, supplier_id=self.other, contract={'supplier_phone':'', 'payment_terms':'本单预付'})
        changed = self.read(identifier)
        self.assertEqual(changed['supplier'], '供方乙')
        contract = decode(changed['contract_json'])
        self.assertEqual(contract['supplier_contact'], '乙联系人')
        self.assertEqual(contract['supplier_phone'], '')
        self.assertEqual(contract['payment_terms'], '本单预付')
        self.assertEqual(contract['buyer_name'], '合同需方')
        with connect(self.path) as db:
            self.assertEqual(purchase_document(db, identifier)['contract']['payment_terms'], '本单预付')
        self.edit(identifier, supplier_id='', supplier='手工供方', contract={'supplier_contact':'手工联系人'})
        self.assertIsNone(self.read(identifier)['supplier_id'])
        self.assertEqual(self.read(identifier)['supplier'], '手工供方')

    def test_invalid_reference_and_stale_save_leave_order_and_lines_unchanged(self):
        identifier = self.create()
        original = self.read(identifier)
        for invalid in (self.department, 999999, '-1', '1.0', 'abc'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.edit(identifier, supplier_id=invalid)
            self.assertEqual(self.read(identifier), original)
            with self.assertRaises(ValueError):
                self.create(order_no='BAD', supplier_id=invalid)
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?', (self.other,))
        with self.assertRaisesRegex(ValueError, '停用'):
            self.edit(identifier, supplier_id=self.other)
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.edit(identifier, supplier_id=self.other, expected_revision=99)
        self.assertEqual(self.read(identifier), original)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT quantity FROM erp_purchase_lines_v2').fetchone()[0], '3')
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_form_carry_overrides_error_retention_and_permissions(self):
        data = dict(csrf_token='csrf', order_no='WEB', supplier_id=str(self.supplier),
            supplier_values_for=str(self.supplier), supplier='供方甲', currency='USD',
            supplier_contact='订单经办人', supplier_phone='000-333', supplier_address='订单收件地址',
            payment_terms='协商后 60 天', product_id=str(self.product), quantity='0', tax_price='2', tax_rate='0')
        response = self.client.post('/materials-erp/v2/purchase', data=data)
        self.assertEqual(response.status_code, 400)
        body = response.get_data(as_text=True)
        self.assertEqual(body.count('name="supplier"'), 1)
        self.assertIn('data-lookup-value', body)
        for value in ('订单经办人', '000-333', '订单收件地址', '协商后 60 天', 'data-purchase-supplier'):
            self.assertIn(value, body)
        data['quantity'] = '4'
        response = self.client.post('/materials-erp/v2/purchase', data=data)
        self.assertEqual(response.status_code, 302)
        with connect(self.path) as db:
            order = dict(db.execute("SELECT * FROM erp_purchase_orders_v2 WHERE order_no='WEB'").fetchone())
            line = dict(db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?', (order['id'],)).fetchone())
        contract = decode(order['contract_json'])
        self.assertEqual(contract['payment_terms'], '协商后 60 天')
        self.assertEqual(contract['supplier_contact'], '订单经办人')
        detail = f"/materials-erp/v2/purchase/{order['id']}"
        body = self.client.get(detail).get_data(as_text=True)
        self.assertIn('data-lookup-value', body)
        self.assertNotIn('<label>供应商资料', body)
        self.assertNotIn('<label>供应商名称', body)
        self.assertIn('订单经办人', body)
        # No JS: choosing a different supplier must not reuse the old contact fields.
        edit = dict(csrf_token='csrf', revision=order['revision'], action='save',
            line_id=str(line['id']), supplier_id=str(self.other), supplier_values_for=str(self.supplier),
            supplier='供方甲', currency='USD', contract_present='1', supplier_contact='旧联系人',
            payment_terms='旧条款', buyer_name='保留需方')
        edit.update({key+':'+str(line['id']):str(line[key]) for key in ('product_id','quantity','tax_price','tax_rate')})
        self.assertEqual(self.client.post(detail, data=edit).status_code, 302)
        saved = self.read(order['id'])
        self.assertEqual(saved['supplier'], '供方乙')
        self.assertEqual(decode(saved['contract_json'])['supplier_contact'], '乙联系人')
        self.assertEqual(decode(saved['contract_json'])['payment_terms'], '验收后 45 天')
        self.assertEqual(decode(saved['contract_json'])['buyer_name'], '保留需方')
        self.denied = 'create'
        self.assertEqual(self.client.post(detail, data=edit).status_code, 403)
        self.assertEqual(self.client.post('/materials-erp/v2/purchase', data=data).status_code, 403)
        self.denied = None
        data['csrf_token'] = 'wrong'
        self.assertEqual(self.client.post('/materials-erp/v2/purchase', data=data).status_code, 403)

    def test_purchase_entry_layout_fields_and_save_next(self):
        url = '/materials-erp/v2/purchase?create=1'
        body = self.client.get(url).get_data(as_text=True)
        for label in ('基本信息', '商品信息', '金额信息', '收货地址', '交货地点', '交货方式', '单据备注', '保存并新增'):
            self.assertIn(label, body)
        for label in ('应付款余额', '回签状态', '加工项目'):
            self.assertNotIn(label, body)
        data = dict(csrf_token='csrf', order_no='ENTRY', supplier_id=str(self.supplier),
                    supplier_values_for='', supplier='', currency='CNY', order_on='2026-11-09',
                    buyer_name='需方公司', shipping_address='收货地址甲', delivery_location='一号门',
                    delivery_method='送货', document_notes='采购备注', after_save='new')
        data.update({key: [value, ''] for key, value in dict(product_id=str(self.product),
                    quantity='3', tax_price='1.005', tax_rate='13', specification='规格甲',
                    details='蓝色', warehouse='原材料仓', delivery_on='2026-11-20', notes='行备注').items()})
        data['quantity'][0] = 'invalid'
        failed = self.client.post(url, data=data)
        self.assertEqual(failed.status_code, 400)
        for value in ('收货地址甲', '采购备注', '规格甲', '蓝色', '行备注', '原材料仓'):
            self.assertIn(value, failed.get_data(as_text=True))
        data['quantity'][0] = '3'
        response = self.client.post(url, data=data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith('/purchase?create=1'))
        with connect(self.path) as db:
            order = db.execute("SELECT * FROM erp_purchase_orders_v2 WHERE order_no='ENTRY'").fetchone()
            document = purchase_document(db, order['id'])
            self.assertEqual(len(document['lines']), 1)
            self.assertEqual(str(document['total']), '3.02')
            self.assertEqual(document['contract']['shipping_address'], '收货地址甲')
            self.assertEqual(document['contract']['delivery_location'], '一号门')
            self.assertEqual(document['contract']['document_notes'], '采购备注')
            self.assertEqual(document['lines'][0]['specification'], '规格甲')
            self.assertEqual(document['lines'][0]['warehouse'], '原材料仓')
        detail = self.client.get(f"/materials-erp/v2/purchase/{order['id']}").get_data(as_text=True)
        self.assertIn('收货地址甲', detail)
        self.assertIn('原材料仓', detail)
        self.assertIn('value="2026-11-09"', detail)

    def test_legacy_free_text_order_stays_unlinked_after_reinitialization(self):
        identifier = self.create(supplier_id=None, supplier='历史同名供应商')
        initialize(self.path)
        self.assertIsNone(self.read(identifier)['supplier_id'])
        self.edit(identifier, supplier='历史名称修订')
        self.assertEqual(self.read(identifier)['supplier'], '历史名称修订')
        self.assertIsNone(self.read(identifier)['supplier_id'])
