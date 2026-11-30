"""Shortage purchase preview recovery, supplier snapshots and atomic generation."""
import re
import time
import unittest
from html import unescape
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from itsdangerous import URLSafeTimedSerializer
from tests import test_materials_erp_inventory_v2 as fixtures
from portal_tools.materials_erp.inventory_store import (add_master, approve_inventory_doc, reverse_task,
    stock_balance, update_task, create_task_from_sales, approve_task)
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.purchase_contract import decode
from portal_tools.materials_erp.purchase_store import create_purchase_order
from portal_tools.materials_erp.sales_store import connect


class ShortageFormsTest(unittest.TestCase):
    task = fixtures.InventoryWorkflowTest.task
    doc = fixtures.InventoryWorkflowTest.doc

    def setUp(self):
        fixtures.InventoryWorkflowTest.setUp(self)
        self.task_id, _ = self.task()
        self.supplier = add_master(self.db, 'supplier', code='S1', name='供方甲', actor_id=1,
            fields={'contact_name':'联系人甲', 'payment_terms':'验收后 30 天'})
        self.blocked = set()
        self.actor = 1
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda:'')
        register_operations_v2(app, db_path=lambda:self.db, require_access=lambda *_:None,
            current_user_id=lambda:self.actor, csrf_token=lambda:'csrf', can_write=lambda:True,
            can_action=lambda module,action:(module,action) not in self.blocked)
        self.client = app.test_client()
        self.serializer = URLSafeTimedSerializer('test', salt='materials-erp-purchase-plan')
        self.key = f'{self.task_id}:{self.raw}:{self.warehouse}'

    def token(self, response):
        return unescape(re.search(r'name="plan_token" value="([^"]+)"', response.get_data(as_text=True))[1])

    def form(self):
        response = self.client.post('/materials-erp/v2/production/shortage', data={'csrf_token':'csrf','task_id':self.task_id})
        self.assertEqual(response.status_code, 200)
        return dict(csrf_token='csrf', task_id=str(self.task_id), plan_token=self.token(response),
            order_no='PLAN-1', supplier_id=str(self.supplier), supplier='供方甲', currency='USD',
            **{'quantity:'+self.key:'18', 'tax_price:'+self.key:'2.5', 'tax_rate:'+self.key:'13'})

    def post(self, data):
        return self.client.post('/materials-erp/v2/production/shortage/create', data=data)

    def counts(self):
        with connect(self.db) as db:
            return tuple(db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in
                ('erp_purchase_orders_v2','erp_purchase_lines_v2','erp_purchase_plan_commits_v2'))

    def test_stock_allocation_explains_multi_task_shortage_without_double_counting(self):
        reverse_task(self.db, self.task_id, 1)
        with connect(self.db) as db:
            source = dict(db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?', (self.task_id,)).fetchone())
        update_task(self.db, self.task_id, task_no='P1', bom_id=source['bom_id'], warehouse_id=self.warehouse,
                    task_quantity='6', expected_revision=2, actor_id=1)
        approve_task(self.db, self.task_id, 1)
        other = create_task_from_sales(self.db, sales_line_id=source['sales_line_id'], bom_id=source['bom_id'],
                    warehouse_id=self.warehouse, task_no='P2', task_quantity='4', actor_id=1)
        approve_task(self.db, other, 1)
        receipt = self.doc('ALLOCATION-STOCK', '其他入库', self.raw, '8.000001')
        approve_inventory_doc(self.db, receipt, 1)
        before = stock_balance(self.db, self.raw, self.warehouse)
        response = self.client.post('/materials-erp/v2/production/shortage',
            data={'csrf_token':'csrf', 'task_id':[self.task_id, other]})
        plan = self.serializer.loads(self.token(response))['plan']
        self.assertEqual([(row['stock_allocated'], row['shortage']) for row in plan],
                         [('8.000001', '3.999999'), ('0.000000', '8.000000')])
        self.assertIn('2 条建议采购，0 条无需补采', response.get_data(as_text=True))
        # When only P1 is selected, stock for P2 is protected first.
        response = self.client.post('/materials-erp/v2/production/shortage',
            data={'csrf_token':'csrf', 'task_id':self.task_id})
        row = self.serializer.loads(self.token(response))['plan'][0]
        self.assertEqual((row['stock_allocated'], row['shortage']), ('0.000001', '11.999999'))
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse), before)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_zero_shortage_and_legacy_preview_keep_manual_adjustment(self):
        receipt = self.doc('ENOUGH-STOCK', '其他入库', self.raw, '25')
        approve_inventory_doc(self.db, receipt, 1)
        form = self.form()
        response = self.client.post('/materials-erp/v2/production/shortage',
            data={'csrf_token':'csrf', 'task_id':self.task_id})
        self.assertIn('0 条建议采购，1 条无需补采', response.get_data(as_text=True))
        signed = self.serializer.loads(form['plan_token'])
        self.assertEqual(signed['plan'][0]['stock_allocated'], '20')
        del signed['plan'][0]['stock_allocated']
        form['plan_token'] = self.serializer.dumps(signed)
        form['quantity:' + self.key] = 'bad quantity'
        response = self.post(form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('value="bad quantity"', page)
        self.assertIn('本次分配库存', page)
        self.assertIn('当前建议采购量均为 0', page)
        self.assertIn('<td class="numeric">20</td><td class="numeric">0</td>', page)
        self.assertEqual(self.token(response), form['plan_token'])
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_error_retains_input_and_retry_carries_supplier_and_source_once(self):
        form = self.form()
        form.update(supplier_values_for=str(self.supplier), supplier_contact='订单联系人', payment_terms='本单 60 天')
        form['quantity:'+self.key] = '<bad quantity>'
        response = self.post(form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        for marker in ('value="&lt;bad quantity&gt;"', '订单联系人', '本单 60 天', 'value="PLAN-1"', 'data-has-submitted="1"'):
            self.assertIn(marker, page)
        self.assertEqual(self.token(response), form['plan_token'])
        self.assertEqual(self.counts(), (0,0,0))
        form['quantity:'+self.key] = '18'
        response = self.post(form)
        self.assertEqual(response.status_code, 302)
        self.assertRegex(response.location, r'/purchase/\d+$')
        with connect(self.db) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2').fetchone()
            line = db.execute('SELECT * FROM erp_purchase_lines_v2').fetchone()
        self.assertEqual((order['supplier_id'], order['status']), (self.supplier,'未审核'))
        self.assertEqual(decode(order['contract_json'])['payment_terms'], '本单 60 天')
        self.assertEqual(decode(order['contract_json'])['supplier_contact'], '订单联系人')
        self.assertEqual((line['production_task_id'],line['planned_warehouse_id'],line['quantity']), (self.task_id,self.warehouse,'18'))
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)
        self.assertIn('已经提交', self.post(form).get_data(as_text=True))
        self.assertEqual(self.counts(), (1,1,1))

    def test_people_conflict_preserves_plan_then_retry_snapshots_owner(self):
        department = add_master(self.db, 'department', code='D1', name='采购部', actor_id=1)
        other = add_master(self.db, 'department', code='D2', name='其他部门', actor_id=1)
        employee = add_master(self.db, 'employee', code='E1', name='演示采购员', fields={'department_id':department}, actor_id=1)
        form = self.form()
        form.update(department_id=other, employee_id=employee)
        response = self.post(form)
        self.assertEqual(response.status_code, 400)
        self.assertIn('业务员不属于所选业务部门', response.get_data(as_text=True))
        self.assertEqual(self.token(response), form['plan_token'])
        self.assertEqual(self.counts(), (0,0,0))
        form['department_id'] = department
        self.assertEqual(self.post(form).status_code, 302)
        with connect(self.db) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2').fetchone()
        self.assertEqual((order['department_id'],order['employee_id']), (department,employee))
        self.assertEqual(decode(order['employee_json'])['name'], '演示采购员')
        self.assertEqual(self.post(form).status_code, 400)
        self.assertEqual(self.counts(), (1,1,1))

    def test_currency_failure_rolls_back_plan_marker_then_retry_uses_selected_currency(self):
        currency = add_master(self.db, 'currency', code='USD', name='美元', actor_id=1, fields={'symbol':'$'})
        form = self.form()
        form.update(currency_id=str(currency), currency='人民币')
        with connect(self.db) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?', (currency,))
        response = self.post(form)
        self.assertEqual(response.status_code, 400)
        self.assertIn('货币不存在或已停用', response.get_data(as_text=True))
        self.assertEqual(self.counts(), (0,0,0))
        self.assertEqual(self.token(response), form['plan_token'])
        with connect(self.db) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=1 WHERE id=?', (currency,))
        self.assertEqual(self.post(form).status_code, 302)
        with connect(self.db) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2').fetchone()
            line = db.execute('SELECT * FROM erp_purchase_lines_v2').fetchone()
        self.assertEqual((order['currency_id'],order['currency']), (currency,'USD'))
        self.assertEqual(decode(order['currency_json'])['name'], '美元')
        self.assertEqual((line['quantity'],line['tax_price']), ('18','2.5'))
        self.assertEqual(self.counts(), (1,1,1))

    def test_stale_preview_requires_recalculation_and_preserves_manual_adjustments(self):
        form = self.form()
        receipt = self.doc('NEW-STOCK','其他入库',self.raw,'5')
        approve_inventory_doc(self.db, receipt, 1)
        response = self.post(form)
        self.assertEqual(response.status_code,400)
        self.assertIn('缺料或库存已变化',response.get_data(as_text=True))
        old = self.serializer.loads(self.token(response))
        self.assertEqual(old['expected'][self.key], '20')
        self.assertEqual(old['plan'][0]['shortage'], '20')
        self.assertEqual(self.counts(), (0,0,0))
        form['recalculate'] = '1'
        response = self.client.post('/materials-erp/v2/production/shortage',data=form)
        self.assertEqual(response.status_code,200)
        self.assertIn('value="18"',response.get_data(as_text=True))
        new_token = self.token(response)
        self.assertEqual(self.serializer.loads(new_token)['expected'][self.key], '15')
        form['plan_token'] = new_token
        self.assertEqual(self.post(form).status_code,302)
        with connect(self.db) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2').fetchone()
        self.assertEqual(decode(order['contract_json'])['supplier_contact'],'联系人甲')
        self.assertEqual(decode(order['contract_json'])['payment_terms'],'验收后 30 天')

    def test_recalculation_with_unapproved_source_preserves_form_without_writing(self):
        form = self.form()
        form.update(supplier_values_for=str(self.supplier), payment_terms='本单保留条款', recalculate='1')
        reverse_task(self.db, self.task_id, 1)
        response = self.client.post('/materials-erp/v2/production/shortage', data=form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('填写内容已保留', page)
        self.assertIn('本单保留条款', page)
        self.assertIn('value="18"', page)
        self.assertIn('disabled>生成采购订单', page)
        self.assertEqual(self.token(response), form['plan_token'])
        # Even bypassing the disabled button cannot generate from an invalid source.
        self.assertEqual(self.post(form).status_code, 400)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_expired_tampered_other_actor_and_permission_boundaries(self):
        form = self.form()
        signed = self.serializer.loads(form['plan_token'])
        with patch('time.time', return_value=time.time()-3700):
            form['plan_token'] = self.serializer.dumps(signed)
        response = self.post(form)
        self.assertEqual(response.status_code,400)
        self.assertIn('超过一小时',response.get_data(as_text=True))
        self.assertIn('value="PLAN-1"',response.get_data(as_text=True))
        self.assertIn('disabled>生成采购订单',response.get_data(as_text=True))
        self.assertEqual(self.counts(), (0,0,0))
        form['plan_token'] = form['plan_token'][:-3]+'xxx'
        self.assertEqual(self.post(form).status_code,400)
        form = self.form()
        self.actor = 2
        self.assertEqual(self.post(form).status_code,403)
        self.actor = 1
        form['csrf_token'] = 'wrong'
        self.assertEqual(self.post(form).status_code,403)
        form['csrf_token'] = 'csrf'
        self.blocked.add(('purchase','create'))
        self.assertEqual(self.post(form).status_code,403)
        response = self.client.post('/materials-erp/v2/production/shortage',data={'csrf_token':'csrf','task_id':self.task_id})
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code,200)
        self.assertNotIn('name="supplier_id"',page)
        self.assertNotIn('联系人甲',page)
        self.assertNotIn('>生成采购订单</button>',page)
        self.blocked.add(('production','view'))
        self.assertEqual(self.post(form).status_code,403)
        self.assertEqual(self.counts(),(0,0,0))

    def test_invalid_supplier_zero_quantity_and_duplicate_number_roll_back_nonce(self):
        form = self.form()
        for changes in ({'supplier_id':'9999'}, {'quantity:'+self.key:'0'}, {'tax_rate:'+self.key:'101'}):
            invalid = form | changes
            self.assertEqual(self.post(invalid).status_code,400)
            self.assertEqual(self.counts(), (0,0,0))
        with connect(self.db) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?',(self.supplier,))
        self.assertIn('停用', self.post(form).get_data(as_text=True))
        with connect(self.db) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=1 WHERE id=?',(self.supplier,))
        create_purchase_order(self.db, order_no='PLAN-1', supplier='旧供方', currency='USD', actor_id=1,
            lines=[dict(product_id=self.raw, quantity='1')])
        response = self.post(form)
        self.assertEqual(response.status_code,409)
        self.assertIn('value="PLAN-1"',response.get_data(as_text=True))
        self.assertEqual(self.counts(), (1,1,0))
        form['order_no'] = 'PLAN-2'
        self.assertEqual(self.post(form).status_code,302)
        self.assertEqual(self.counts(), (2,2,1))
