"""Purchase staff snapshots, transaction rollback and HTTP field recovery."""
import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.purchase_store import create_purchase_order, update_purchase_order, set_purchase_approval
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.sales_web import register_sales_v2


class PurchasePeopleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'erp.db'
        self.product = add_master(self.path, 'product', code='P', name='面料', unit='米', actor_id=1)
        self.department = add_master(self.path, 'department', code='D1', name='采购一部', actor_id=1)
        self.other = add_master(self.path, 'department', code='D2', name='采购二部', actor_id=1)
        self.employee = add_master(self.path, 'employee', code='E1', name='演示采购员', fields={'department_id':self.department}, actor_id=1)
        self.people = dict(department_id=self.department, employee_id=self.employee)
        self.line = dict(product_id=self.product, quantity='20', tax_price='4', tax_rate='0')
        self.denied = False
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        options = dict(db_path=lambda:self.path, require_access=lambda *_:None, current_user_id=lambda:1,
                       csrf_token=lambda:'csrf', can_write=lambda:True, can_action=lambda m,a:not(self.denied and a=='create'))
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        self.client = app.test_client()

    def create(self, **kw):
        return create_purchase_order(self.path, **dict(dict(order_no='PEOPLE-P1',supplier='演示供应商',currency='USD',lines=[self.line],actor_id=1,people=self.people), **kw))

    def read(self, identifier):
        with connect(self.path) as db:
            return dict(db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?',(identifier,)).fetchone()), [dict(r) for r in db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?',(identifier,))]

    def edit(self, identifier, **kw):
        order, lines = self.read(identifier)
        update_purchase_order(self.path, identifier, **dict(dict(supplier=order['supplier'],currency=order['currency'],lines=lines,expected_ids=[str(l['id']) for l in lines],expected_revision=order['revision'],actor_id=1), **kw))

    def test_frozen_labels_survive_move_disable_and_print(self):
        identifier = self.create()
        before, _ = self.read(identifier)
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='新部门名',active=0 WHERE id=?",(self.department,))
            db.execute("UPDATE erp_basic_records_v2 SET name='新职员名',active=0,department_id=? WHERE id=?",(self.other,self.employee))
        self.edit(identifier, people=self.people)
        self.edit(identifier)  # An older client omitting these fields preserves them.
        saved,_ = self.read(identifier)
        for kind in ('department','employee'):
            self.assertEqual(saved[kind+'_json'],before[kind+'_json'])
        page = self.client.get(f'/materials-erp/v2/purchase/{identifier}').get_data(as_text=True)
        self.assertIn('保留原单资料 · 演示采购员',page)
        set_purchase_approval(self.path,identifier,approve=True,actor_id=1)
        page = self.client.get(f'/materials-erp/v2/purchase/{identifier}').get_data(as_text=True)
        self.assertNotIn('id="purchase-editor"',page)
        self.assertNotIn('name="employee_id"',page)
        self.assertNotIn('name="department_id"',page)
        self.assertIn('演示采购员',page)
        self.assertNotIn('业务部门',page)
        self.assertNotIn('新职员名',page)
        self.assertNotIn('新部门名',page)
        printed = self.client.get(f'/materials-erp/v2/print/purchase/{identifier}').get_data(as_text=True)
        self.assertIn('E1 · 演示采购员',printed)
        self.assertIn('D1 · 采购一部',printed)
        with self.assertRaisesRegex(ValueError,'仅未审核'):
            self.edit(identifier,people={})

    def test_invalid_selection_and_explicit_clear(self):
        identifier = self.create()
        before = self.read(identifier)
        for changes in [dict(employee_id=self.department),dict(department_id=self.employee),dict(department_id=self.other),dict(department_id=''),dict(employee_id='9'*100),dict(employee_id='１'),dict(employee_id='1.0'),dict(employee_id=999)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.edit(identifier,people=dict(self.people,**changes))
            self.assertEqual(self.read(identifier),before)
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?',(self.employee,))
        with self.assertRaisesRegex(ValueError,'停用'):
            self.create(order_no='BAD')
        self.edit(identifier,people=dict(department_id=self.other,employee_id=''))
        self.assertIsNone(self.read(identifier)[0]['employee_id'])
        self.assertEqual(self.read(identifier)[0]['department_id'],self.other)
        legacy = self.create(order_no='OLD',people=None)
        self.assertEqual(self.read(legacy)[0]['employee_json'],'{}')

    def test_stale_or_bad_line_cannot_change_header(self):
        identifier = self.create()
        before = self.read(identifier)
        order,lines = before
        for kw in [dict(expected_revision=-1),dict(lines=[dict(lines[0],quantity='0')])]:
            with self.assertRaises(ValueError):
                self.edit(identifier,people=dict(department_id=self.other,employee_id=''),**kw)
            self.assertEqual(self.read(identifier),before)

    def test_http_error_retains_choices_and_authorization(self):
        form = dict(order_no='WEB-P1',supplier='供方',currency='USD',csrf_token='csrf',**self.line,**self.people)
        form['department_id'] = self.other
        response = self.client.post('/materials-erp/v2/purchase',data=form)
        self.assertEqual(response.status_code,400)
        page=response.get_data(as_text=True)
        self.assertIn('业务员不属于所选业务部门',page)
        self.assertIn(f'value="{self.employee}" data-department-id="{self.department}" selected',page)
        form['department_id'] = self.department
        self.assertEqual(self.client.post('/materials-erp/v2/purchase',data=form).status_code,302)
        with connect(self.path) as db:
            identifier=db.execute('SELECT id FROM erp_purchase_orders_v2').fetchone()[0]
        order,lines=self.read(identifier)
        post=dict(csrf_token='csrf',action='save',revision=order['revision'],supplier='供方',currency='USD',line_id=[str(lines[0]['id'])],department_id=self.other,employee_id='')
        post.update({k+':'+str(lines[0]['id']):v for k,v in self.line.items()})
        self.denied=True
        self.assertEqual(self.client.post(f'/materials-erp/v2/purchase/{identifier}',data=post).status_code,403)
        self.denied=False
        post['csrf_token']='bad'
        self.assertEqual(self.client.post(f'/materials-erp/v2/purchase/{identifier}',data=post).status_code,403)
        self.assertEqual(self.read(identifier),(order,lines))
        post['csrf_token']='csrf'
        post['employee_id']=self.employee
        response=self.client.post(f'/materials-erp/v2/purchase/{identifier}',data=post)
        self.assertEqual(response.status_code,400)
        self.assertIn('业务员不属于所选业务部门',response.get_data(as_text=True))
        post['employee_id']=''
        self.assertEqual(self.client.post(f'/materials-erp/v2/purchase/{identifier}',data=post).status_code,302)
        self.assertEqual(self.read(identifier)[0]['department_id'],self.other)

    def test_employee_only_form_infers_department_and_redirects_to_detail(self):
        response = self.client.post('/materials-erp/v2/purchase', data=dict(
            order_no='EMPLOYEE-ONLY', supplier='供方', currency='人民币',
            employee_id=self.employee, csrf_token='csrf', **self.line))
        self.assertEqual(response.status_code, 302)
        with connect(self.path) as db:
            order = dict(db.execute("SELECT * FROM erp_purchase_orders_v2 WHERE order_no='EMPLOYEE-ONLY'").fetchone())
        self.assertEqual(order['department_id'], self.department)
        self.assertTrue(response.location.endswith('/purchase/'+str(order['id'])))
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET department_id=? WHERE id=?', (self.other,self.employee))
        self.edit(order['id'], people={'employee_id':self.employee})
        self.assertEqual(self.read(order['id'])[0]['department_json'], order['department_json'])
        page = self.client.get(response.location).get_data(as_text=True)
        self.assertNotIn('name="department_id"', page)
        for label in ('全流程跟踪','采购数量','审核','打印'):
            self.assertIn(label, page)
