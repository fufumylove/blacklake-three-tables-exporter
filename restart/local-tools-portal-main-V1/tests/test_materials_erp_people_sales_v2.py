"""Sales ownership stays consistent and historical labels survive staff moves."""
import tempfile
import unittest
from pathlib import Path

from flask import Flask

from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.sales_store import (connect, create_sales_order,
    update_order_details, update_order_prices, import_orders, set_order_approval)
from portal_tools.materials_erp.print_web import document
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2


class SalesPeopleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'erp.db'
        self.product = add_master(self.path, 'product', code='P', name='午餐包', unit='个', actor_id=1)
        self.department = add_master(self.path, 'department', code='D1', name='外贸一部', actor_id=1)
        self.other = add_master(self.path, 'department', code='D2', name='外贸二部', actor_id=1)
        self.employee = add_master(self.path, 'employee', code='E1', name='演示业务员', fields={'department_id':self.department}, actor_id=1)
        self.header = dict(order_no='PEOPLE-1', order_on='2026-10-29', customer_code='C1', customer_name='演示客户', currency='USD', department_id=self.department, employee_id=self.employee)
        self.line = dict(product_id=self.product, quantity='20', tax_price='4', tax_rate='0', delivery_on='2026-12-01')
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        self.denied = False
        options = dict(db_path=lambda:self.path, require_access=lambda *_:None, current_user_id=lambda:1, csrf_token=lambda:'csrf', can_write=lambda:True,
                       can_action=lambda m,a:not (self.denied and a=='create'))
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        self.client = app.test_client()

    def create(self, **changes):
        return create_sales_order(self.path, header=dict(self.header, **changes), lines=[self.line], actor_id=1)

    def read(self, identifier):
        with connect(self.path) as db:
            return dict(db.execute('SELECT * FROM sales_orders_v2 WHERE id=?', (identifier,)).fetchone()), [dict(r) for r in db.execute('SELECT * FROM sales_order_lines_v2 WHERE order_id=?', (identifier,))]

    def edit(self, identifier, **changes):
        order, lines = self.read(identifier)
        update_order_details(self.path, identifier, header=dict(order, **changes), lines=lines, expected_ids=[str(l['id']) for l in lines], expected_revision=order['revision'], actor_id=1)

    def test_snapshot_after_rename_transfer_disable_and_read_only_print(self):
        identifier = self.create()
        original, _ = self.read(identifier)
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='已改名部门',active=0 WHERE id=?", (self.department,))
            db.execute("UPDATE erp_basic_records_v2 SET name='已改名职员',department_id=?,active=0 WHERE id=?", (self.other,self.employee))
        self.edit(identifier, notes='仅改备注')
        saved, _ = self.read(identifier)
        for kind in ('department','employee'):
            self.assertEqual(saved[kind + '_json'], original[kind + '_json'])
        page = self.client.get(f'/materials-erp/v2/sales/{identifier}').get_data(as_text=True)
        self.assertIn('保留原单资料 · 外贸一部', page)
        self.assertIn('保留原单资料 · 演示业务员', page)
        set_order_approval(self.path, identifier, approve=True, actor_id=1)
        page = self.client.get(f'/materials-erp/v2/sales/{identifier}').get_data(as_text=True)
        self.assertIn('D1 · 外贸一部', page)
        self.assertIn('E1 · 演示业务员', page)
        self.assertNotIn('name="employee_id"', page)
        with connect(self.path) as db:
            printed = document(db, 'sales', identifier)
        self.assertIn(('业务部门','D1 · 外贸一部'), printed['headers'])
        self.assertIn(('业务员','E1 · 演示业务员'), printed['headers'])

    def test_invalid_wrong_family_inactive_and_conflicting_selection_rollback(self):
        identifier = self.create()
        before = self.read(identifier)
        for field, invalid in [('employee_id',self.department),('department_id',self.employee),('employee_id','-1'),('employee_id','１'),('employee_id','1.0'),('employee_id',999),('department_id',self.other),('department_id','')]:
            with self.subTest(field=field,invalid=invalid), self.assertRaises(ValueError):
                self.edit(identifier, **{field:invalid})
            self.assertEqual(self.read(identifier), before)
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?', (self.employee,))
        with self.assertRaisesRegex(ValueError,'停用'):
            self.create(order_no='BAD')
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM sales_orders_v2').fetchone()[0],1)
        self.edit(identifier, employee_id='', department_id=self.other)
        self.assertIsNone(self.read(identifier)[0]['employee_id'])
        self.assertEqual(self.read(identifier)[0]['department_id'], self.other)

    def test_omitted_fields_price_and_import_preserve_associations(self):
        identifier = self.create()
        order, lines = self.read(identifier)
        header = {k:v for k,v in order.items() if k not in ('department_id','employee_id')}
        update_order_details(self.path, identifier, header=header, lines=lines, expected_ids=[str(l['id']) for l in lines], expected_revision=order['revision'],actor_id=1)
        update_order_prices(self.path, identifier, currency='USD', lines={str(l['id']):dict(tax_price='5',tax_rate='0') for l in lines}, actor_id=1)
        item = dict(order, **{k:v for k,v in lines[0].items() if k not in order},source_row=2)
        result = import_orders(self.path,dict(items=[item],errors=[]),mode='覆盖新增',actor_id=1)
        self.assertEqual(result['imported'], ['PEOPLE-1'])
        saved, _ = self.read(identifier)
        for kind in ('department','employee'):
            self.assertEqual(saved[kind + '_id'], order[kind + '_id'])
            self.assertEqual(saved[kind + '_json'], order[kind + '_json'])
        legacy = self.create(order_no='OLD',department_id='',employee_id='')
        self.assertIsNone(self.read(legacy)[0]['department_id'])

    def test_web_retains_conflict_and_prevents_unauthorized_changes(self):
        form = dict(self.header, **self.line, csrf_token='csrf',department_id=self.other)
        response = self.client.post('/materials-erp/v2/sales/new',data=form)
        self.assertEqual(response.status_code,409)
        page = response.get_data(as_text=True)
        self.assertIn('业务员不属于所选业务部门',page)
        self.assertIn(f'value="{self.employee}" data-department-id="{self.department}" selected',page)
        self.assertIn(f'value="{self.other}" data-department-id="" selected',page)
        identifier = self.create()
        order, lines = self.read(identifier)
        post = dict(order, csrf_token='csrf',edit_details='1',line_id=[str(l['id']) for l in lines])
        for line in lines:
            post.update({field+':'+str(line['id']):line[field] for field in ('product_code','product_name','unit','quantity','tax_price','tax_rate','delivery_on')})
        self.denied = True
        self.assertEqual(self.client.post(f'/materials-erp/v2/sales/{identifier}',data=post).status_code,403)
        self.assertEqual(self.read(identifier), (order, lines))

    def test_stale_and_invalid_line_cannot_commit_people_change(self):
        identifier = self.create()
        order, lines = self.read(identifier)
        for revision, quantity in [(-1,'20'),(order['revision'],'0')]:
            with self.assertRaises(ValueError):
                update_order_details(self.path,identifier,header=dict(order,employee_id='',department_id=self.other),lines=[dict(lines[0],quantity=quantity)],expected_ids=[str(lines[0]['id'])],expected_revision=revision,actor_id=1)
            self.assertEqual(self.read(identifier),(order,lines))
