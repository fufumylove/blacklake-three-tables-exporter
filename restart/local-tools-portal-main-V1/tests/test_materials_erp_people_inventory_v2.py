"""Inventory people snapshots, source creation and atomic guarded edits."""
import json
import unittest
from pathlib import Path
from flask import Flask
from tests import test_materials_erp_inventory_v2 as fixtures
from portal_tools.materials_erp.inventory_store import (
    add_master, create_inventory_doc, approve_inventory_doc, update_inventory_quantities, stock_balance,
)
from portal_tools.materials_erp.inventory_edit import update_inventory_doc, change_inventory_draft
from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2


class InventoryPeopleTests(unittest.TestCase):
    task = fixtures.InventoryWorkflowTest.task

    def setUp(self):
        fixtures.InventoryWorkflowTest.setUp(self)
        self.department = add_master(self.db, 'department', code='D1', name='演示仓储一部', actor_id=1)
        self.other = add_master(self.db, 'department', code='D2', name='演示仓储二部', actor_id=1)
        self.employee = add_master(self.db, 'employee', code='E1', name='演示仓管员', fields={'department_id':self.department}, actor_id=1)
        self.people = dict(department_id=self.department, employee_id=self.employee)
        self.line = dict(product_id=self.raw, warehouse_id=self.warehouse, location_id=self.location, quantity='2')
        self.denied = False
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        options = dict(db_path=lambda:self.db, require_access=lambda *_:None, current_user_id=lambda:1,
                       csrf_token=lambda:'csrf', can_write=lambda:True, can_action=lambda m,a:not(self.denied and a=='create'))
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        self.client = app.test_client()

    def create(self, **kw):
        return create_inventory_doc(self.db, **dict(dict(doc_no='PEOPLE-IN',kind='其他入库',lines=[self.line],actor_id=1,people=self.people), **kw))

    def read(self, identifier):
        with connect(self.db) as db:
            return dict(db.execute('SELECT * FROM erp_inventory_docs_v2 WHERE id=?',(identifier,)).fetchone()), [dict(r) for r in db.execute('SELECT * FROM erp_inventory_lines_v2 WHERE doc_id=? AND retired=0',(identifier,))]

    def edit(self, identifier, **kw):
        doc, lines = self.read(identifier)
        update_inventory_doc(self.db, identifier, **dict(dict(doc_no=doc['doc_no'],task_id=doc['task_id'],lines=lines,expected_revision=doc['revision'],actor_id=1), **kw))

    def test_history_and_disabled_people_keep_original_identity(self):
        identifier=self.create()
        before,_=self.read(identifier)
        with connect(self.db) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='改名部门',active=0 WHERE id=?",(self.department,))
            db.execute("UPDATE erp_basic_records_v2 SET name='调岗人员',active=0,department_id=? WHERE id=?",(self.other,self.employee))
        self.edit(identifier, people=self.people)
        self.edit(identifier)  # Omission by old clients preserves saved snapshots.
        saved,lines=self.read(identifier)
        update_inventory_quantities(self.db,identifier,doc_no=saved['doc_no'],quantities={str(lines[0]['id']):'3'},expected_revision=saved['revision'],actor_id=1)
        saved,_=self.read(identifier)
        for key in ('department_json','employee_json'):
            self.assertEqual(saved[key],before[key])
        page=self.client.get(f'/materials-erp/v2/inventory/document/{identifier}').get_data(as_text=True)
        self.assertIn('保留原单资料 · 演示仓管员',page)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)
        approve_inventory_doc(self.db,identifier,1)
        page=self.client.get(f'/materials-erp/v2/inventory/document/{identifier}').get_data(as_text=True)
        self.assertNotIn('id="inventory-editor"',page)
        self.assertIn('E1 · 演示仓管员',page)
        printed=self.client.get(f'/materials-erp/v2/print/inventory/{identifier}').get_data(as_text=True)
        self.assertIn('E1 · 演示仓管员',printed)
        self.assertIn('D1 · 演示仓储一部',printed)
        with connect(self.db) as db:
            history=[json.loads(r[0]) for r in db.execute('SELECT snapshot_json FROM erp_inventory_history_v2 WHERE doc_id=?',(identifier,))]
        self.assertTrue(history)
        self.assertTrue(all(h['doc']['employee_json']==before['employee_json'] for h in history))
        with self.assertRaisesRegex(ValueError,'未审核'):
            self.edit(identifier,people={'employee_id':''})

    def test_invalid_people_clear_and_rollback(self):
        identifier=self.create()
        before=self.read(identifier)
        for changes in [dict(employee_id=self.department),dict(department_id=self.other),dict(department_id=''),dict(employee_id='１'),dict(employee_id='1.0'),dict(employee_id='9'*100),dict(employee_id=999)]:
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                self.edit(identifier,people=dict(self.people,**changes))
            self.assertEqual(self.read(identifier),before)
        for kw in [dict(expected_revision=-1),dict(lines=[dict(self.line,quantity='0')])]:
            with self.assertRaises(ValueError):
                self.edit(identifier,people={'department_id':self.other,'employee_id':''},**kw)
            self.assertEqual(self.read(identifier),before)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_inventory_history_v2').fetchone()[0],0)
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?',(self.employee,))
        with self.assertRaisesRegex(ValueError,'停用'):
            self.create(doc_no='BAD')
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_inventory_docs_v2').fetchone()[0],1)
        self.edit(identifier,people={'department_id':self.other,'employee_id':''})
        self.assertIsNone(self.read(identifier)[0]['employee_id'])
        self.assertEqual(self.read(identifier)[0]['department_id'],self.other)
        legacy=self.create(doc_no='LEGACY',people=None)
        self.assertEqual(self.read(legacy)[0]['employee_json'],'{}')
        page=self.client.get(f'/materials-erp/v2/inventory/document/{legacy}').get_data(as_text=True)
        self.assertNotIn('保留原单资料 · None',page)
        self.assertNotIn('value="None"',page)
        # Deleting and restoring never replaces a historical staff snapshot.
        change_inventory_draft(self.db,identifier,action='删除',expected_revision=1,reason='核对',actor_id=1)
        change_inventory_draft(self.db,identifier,action='恢复',expected_revision=2,reason='恢复',actor_id=1)
        self.assertEqual(self.read(identifier)[0]['department_id'],self.other)

    def test_http_create_edit_errors_permissions_and_list(self):
        form=dict(csrf_token='csrf',doc_no='WEB-IN',kind='其他入库',**self.line,**self.people)
        form['department_id']=self.other
        response=self.client.post('/materials-erp/v2/inventory?kind=其他入库',data=form)
        self.assertEqual(response.status_code,400)
        self.assertIn('经办人不属于所选业务部门',response.get_data(as_text=True))
        self.assertIn(f'value="{self.employee}" data-department-id="{self.department}" selected',response.get_data(as_text=True))
        form['department_id']=self.department
        self.assertEqual(self.client.post('/materials-erp/v2/inventory',data=form).status_code,302)
        with connect(self.db) as db:
            identifier=db.execute('SELECT id FROM erp_inventory_docs_v2').fetchone()[0]
        before=self.read(identifier)
        post=dict(form,action='保存',revision=0,department_id=self.other)
        url=f'/materials-erp/v2/inventory/document/{identifier}'
        self.denied=True
        self.assertEqual(self.client.post(url,data=post).status_code,403)
        self.denied=False
        self.assertEqual(self.client.post(url,data=dict(post,csrf_token='bad')).status_code,403)
        response=self.client.post(url,data=post)
        self.assertEqual(response.status_code,400)
        self.assertIn(f'value="{self.employee}" data-department-id="{self.department}" selected',response.get_data(as_text=True))
        self.assertEqual(self.read(identifier),before)
        self.assertEqual(self.client.post(url,data=dict(post,department_id=self.department)).status_code,302)
        self.assertEqual(self.client.post(url,data=dict(post,department_id=self.department)).status_code,400)
        page=self.client.get('/materials-erp/v2/inventory?kind=其他入库&q=演示仓管员').get_data(as_text=True)
        self.assertIn('WEB-IN',page)
        self.assertIn('E1 · 演示仓管员',page)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)

    def test_quantity_only_update_checks_people_in_same_transaction(self):
        identifier=self.create()
        before=self.read(identifier)
        doc,lines=before
        args=dict(doc_no=doc['doc_no'],quantities={str(lines[0]['id']):'4'},expected_revision=0,actor_id=1)
        with self.assertRaisesRegex(ValueError,'经办人不属于'):
            update_inventory_quantities(self.db,identifier,**args,people=dict(self.people,department_id=self.other))
        self.assertEqual(self.read(identifier),before)
        update_inventory_quantities(self.db,identifier,**args,people={'department_id':'','employee_id':''})
        self.assertIsNone(self.read(identifier)[0]['employee_id'])
        self.assertEqual(self.read(identifier)[1][0]['quantity'],'4')

    def test_order_and_task_source_forms_and_business_labels(self):
        task, sales=self.task()
        purchase=create_purchase_order(self.db,order_no='P-SOURCE',supplier='供方',currency='USD',lines=[dict(product_id=self.raw,quantity='5',tax_price='1')],actor_id=1,people=self.people)
        set_purchase_approval(self.db,purchase,approve=True,actor_id=1)
        with connect(self.db) as db:
            sales_line=db.execute('SELECT id FROM sales_order_lines_v2 WHERE order_id=?',(sales,)).fetchone()[0]
            purchase_line=db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=?',(purchase,)).fetchone()[0]
        cases=[(f'/materials-erp/v2/inventory/from/sales/{sales}',sales_line,'经办人'),
               (f'/materials-erp/v2/inventory/from/purchase/{purchase}',purchase_line,'经办人'),
               (f'/materials-erp/v2/inventory/from-task/{task}/issue',self.raw,'领料人'),
               (f'/materials-erp/v2/inventory/from-task/{task}/finish',self.finish,'交货人')]
        for index,(url,key,label) in enumerate(cases):
            with self.subTest(url=url):
                page=self.client.get(url).get_data(as_text=True)
                self.assertIn(label,page)
                # A source businessperson is not assumed to be the warehouse handler.
                self.assertNotIn(f'value="{self.employee}" data-department-id="{self.department}" selected',page)
                form={'csrf_token':'csrf','doc_no':f'SOURCE-{index}','source_id':str(key),'quantity:'+str(key):'1','location:'+str(key):str(self.location),**self.people}
                response=self.client.post(url,data=dict(form,department_id=self.other))
                self.assertEqual(response.status_code,400)
                self.assertIn(label+'不属于',response.get_data(as_text=True))
                response=self.client.post(url,data=form)
                self.assertEqual(response.status_code,302)
                identifier=int(response.location.rsplit('/',1)[1])
                self.assertEqual(self.read(identifier)[0]['employee_id'],self.employee)
                printed=self.client.get(f'/materials-erp/v2/print/inventory/{identifier}').get_data(as_text=True)
                self.assertIn(label,printed)
                self.assertIn('E1 · 演示仓管员',printed)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)
        other=self.create(doc_no='OTHER-OUT',kind='其他出库')
        self.assertIn('经办人',self.client.get(f'/materials-erp/v2/inventory/document/{other}').get_data(as_text=True))
