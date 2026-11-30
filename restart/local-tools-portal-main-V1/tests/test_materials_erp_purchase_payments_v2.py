"""Payment entry, settlement limits and concurrent document transitions."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
import uuid

from flask import Flask

from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.purchase_store import create_purchase_order, update_purchase_order, delete_purchase_draft
from portal_tools.materials_erp.purchase_payment_store import create_payment, change_payment, payment_summary
from portal_tools.materials_erp.sales_store import connect


class PurchasePaymentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'erp.db'
        self.product = add_master(self.path, 'product', code='M1', name='原料', unit='米', actor_id=1)
        self.order_id = create_purchase_order(self.path, order_no='P1', supplier='供方甲', currency='CNY',
            lines=[dict(product_id=self.product, quantity='10', tax_price='10')], actor_id=1)
        self.denied = None
        root = Path(__file__).resolve().parents[1]
        app = Flask(__name__, template_folder=str(root/'templates'), static_folder=str(root/'static'))
        app.secret_key = 'payment-test'
        app.config['TESTING'] = True
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda:self.path, require_access=lambda *_:None,
            current_user_id=lambda:1, csrf_token=lambda:'csrf', can_write=lambda:True,
            can_action=lambda m,a:(m,a) != self.denied)
        self.client = app.test_client()
        self.create_url = f'/materials-erp/v2/purchase/payments/new?kind=prepayment&order_id={self.order_id}'

    def create(self, amount='30', kind='prepayment', token=None):
        return create_payment(self.path, kind=kind, order_id=self.order_id, source_revision=0,
            values=dict(amount=amount, paid_on='2026-11-09', account='结算户'),
            request_token=token or uuid.uuid4().hex, actor_id=1)

    def change(self, doc_id, action, revision=0, **kwargs):
        return change_payment(self.path, doc_id, action=action, expected_revision=revision, actor_id=1, **kwargs)

    def summary(self):
        with connect(self.path) as db:
            return payment_summary(db, self.order_id)

    def test_entry_routes_and_source_links(self):
        page = self.client.get(self.create_url)
        self.assertEqual(page.status_code, 200)
        self.assertIn('供方甲', page.get_data(as_text=True))
        self.assertIn('value="100.00"', page.get_data(as_text=True))
        fields = dict(csrf_token='csrf', source_revision='0', request_token='submit-1',
                      paid_on='2026-11-09', amount='30', account='结算户', payment_method='转账', reference='REF1', notes='首付款')
        saved = self.client.post(self.create_url, data=fields)
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(self.client.post(self.create_url, data=fields).location, saved.location)
        detail = self.client.get(saved.location)
        self.assertEqual(detail.status_code, 200)
        self.assertIn('REF1', detail.get_data(as_text=True))
        approved = self.client.post(saved.location, data=dict(csrf_token='csrf', revision='0', action='审核'))
        self.assertEqual(approved.status_code, 302)
        self.assertEqual(self.summary()['remaining'], Decimal('70.00'))
        order_page = self.client.get(f'/materials-erp/v2/purchase/{self.order_id}')
        self.assertEqual(order_page.status_code, 200)
        self.assertIn(saved.location, order_page.get_data(as_text=True))
        for url in ['/materials-erp/v2/purchase/payments?kind=prepayment',
                    '/materials-erp/v2/purchase/payments', '/materials-erp/v2/purchase/payments/new',
                    '/materials-erp/v2/workspace']:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertIn('预付款单', self.client.get('/materials-erp/v2/workspace').get_data(as_text=True))

    def test_partial_payments_reversal_and_delete(self):
        prepayment = self.create()
        self.assertEqual(self.summary()['paid'], 0)
        self.change(prepayment, '审核')
        payment = self.create('70', 'payment')
        self.change(payment, '审核')
        summary = self.summary()
        self.assertEqual((summary['prepayment'],summary['payment'],summary['remaining']), (30,70,0))
        with self.assertRaisesRegex(ValueError, '状态'):
            self.change(payment, '删除', 1)
        self.change(payment, '反审核', 1)
        self.assertEqual(self.summary()['remaining'], 70)
        self.change(payment, '保存', 2, values=dict(amount='60',paid_on='2026-11-10',notes='调整'))
        with self.assertRaisesRegex(ValueError, '变化'):
            self.change(payment, '审核', 2)
        self.change(payment, '审核', 3)
        self.assertEqual(self.summary()['remaining'], 10)
        self.change(payment, '反审核', 4)
        self.change(payment, '删除', 5)
        self.assertEqual(len(self.summary()['documents']), 1)
        self.assertEqual(self.summary()['remaining'], 70)

    def test_concurrent_approval_does_not_overpay(self):
        first = self.create('60', 'prepayment')
        second = self.create('60', 'payment')
        def approve(identifier):
            try:
                self.change(identifier, '审核')
                return 'approved'
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve, [first, second]))
        self.assertEqual(results.count('approved'), 1)
        self.assertTrue(any('超过' in result for result in results))
        self.assertEqual(self.summary()['paid'], 60)

    def test_duplicate_retry_and_number_generation(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            identifiers = list(pool.map(lambda _:self.create(token='same-request'), range(2)))
        self.assertEqual(identifiers[0], identifiers[1])
        with self.assertRaisesRegex(ValueError, '提交已处理'):
            self.create('40', token='same-request')
        with ThreadPoolExecutor(max_workers=2) as pool:
            others = list(pool.map(lambda _:self.create('10'), range(2)))
        self.assertNotEqual(*others)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(DISTINCT doc_no) FROM erp_purchase_payments_v2').fetchone()[0], 3)

    def test_source_changes_are_transactional(self):
        payment = self.create()
        self.change(payment, '审核')
        with connect(self.path) as db:
            lines = [dict(row) for row in db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?', (self.order_id,))]
        def edit(supplier='供方甲', price='10'):
            return update_purchase_order(self.path, self.order_id, supplier=supplier, currency='CNY',
                lines=[dict(lines[0],tax_price=price)], expected_ids=[str(lines[0]['id'])], expected_revision=0, actor_id=1)
        with self.assertRaisesRegex(ValueError, '供应商或币别'):
            edit(supplier='供方乙')
        with self.assertRaisesRegex(ValueError, '不能低于'):
            edit(price='2')
        self.assertEqual(self.summary()['total'], 100)
        with self.assertRaisesRegex(ValueError, '已有付款'):
            delete_purchase_draft(self.path, self.order_id, expected_revision=0, actor_id=1)
        edit(price='12')
        self.assertEqual(self.summary()['remaining'], 90)
        with self.assertRaisesRegex(ValueError, '订单已变化'):
            self.create('10')
        self.change(payment, '反审核', 1)
        self.change(payment, '删除', 2)
        delete_purchase_draft(self.path, self.order_id, expected_revision=1, actor_id=1)
        with self.assertRaisesRegex(ValueError, '不存在或已删除'):
            self.create('10')

    def test_invalid_amounts_and_permissions(self):
        for amount in ('0','-1','NaN','Infinity','0.001','bad','100.01'):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.create(amount)
        fields = dict(csrf_token='bad', source_revision='0', request_token='blocked', amount='10', paid_on='2026-11-09')
        self.assertEqual(self.client.post(self.create_url, data=fields).status_code, 403)
        self.denied = ('purchase','create')
        self.assertEqual(self.client.get(self.create_url).status_code, 403)
        self.denied = None
        identifier = self.create()
        detail = f'/materials-erp/v2/purchase/payments/{identifier}'
        self.denied = ('purchase','approve')
        self.assertEqual(self.client.post(detail, data=dict(csrf_token='csrf',revision=0,action='审核')).status_code, 403)
        self.denied = ('purchase','view')
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.get('/materials-erp/v2/purchase/payments').status_code, 403)
        self.assertEqual(self.summary()['paid'], 0)
