import tempfile
import unittest
from pathlib import Path

from flask import Flask

from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.sales_store import connect, import_orders, set_order_approval
from portal_tools.materials_erp.inventory_store import (add_master, create_bom, approve_bom,
    approve_inventory_doc, stock_balance)
from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval


class SourceDocumentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'ledger.db'
        self.denied = set()
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test-only'
        app.add_url_rule('/legacy', endpoint='materials_erp_home', view_func=lambda:'')
        options = dict(db_path=lambda:self.db, require_access=lambda *_:None,
            current_user_id=lambda:7, csrf_token=lambda:'csrf', can_write=lambda:True,
            can_action=lambda module,action:(module,action) not in self.denied)
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        self.client = app.test_client()
        self.product = add_master(self.db, 'product', code='F01', name='成品', unit='个', actor_id=7)
        self.material = add_master(self.db, 'product', code='M01', name='原料', unit='米', actor_id=7)
        self.warehouse = add_master(self.db, 'warehouse', code='W1', name='仓库', actor_id=7)
        self.location = add_master(self.db, 'location', code='L1', name='仓位', warehouse_id=self.warehouse, actor_id=7)
        item = dict(source_row=1,order_no='SO-1',order_on='2026-10-28',customer_code='C1',customer_name='客户',po_number='PO-1',currency='人民币',notes='',product_code='F01',product_name='成品',unit='个',quantity='10',tax_price='1',delivery_on='2026-12-01')
        import_orders(self.db, {'items':[item], 'errors':[]}, mode='新增', actor_id=7)
        with connect(self.db) as db:
            self.sales = db.execute('SELECT id FROM sales_orders_v2').fetchone()[0]
            self.sales_line = db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0]
        self.purchase = create_purchase_order(self.db, order_no='PO-1', supplier='供应商', currency='人民币', lines=[dict(product_id=self.product,quantity='10',tax_price='2',tax_rate='13')], actor_id=7)
        with connect(self.db) as db:
            self.purchase_line = db.execute('SELECT id FROM erp_purchase_lines_v2').fetchone()[0]

    def form(self, source, no, qty):
        return {'csrf_token':'csrf', 'doc_no':no, 'source_id':str(source), 'quantity:'+str(source):qty, 'location:'+str(source):str(self.location)}

    def test_unapproved_sources_keep_page_context_and_enforce_guards(self):
        cases = [
            (f'/materials-erp/v2/inventory/from/purchase/{self.purchase}', 'PO-1', f'/materials-erp/v2/purchase/{self.purchase}', 'purchase'),
            (f'/materials-erp/v2/inventory/from/sales/{self.sales}', 'SO-1', f'/materials-erp/v2/sales/{self.sales}', 'sales'),
            (f'/materials-erp/v2/production/from-sales/{self.sales_line}', 'SO-1', f'/materials-erp/v2/sales/{self.sales}', 'sales'),
        ]
        for url, number, origin, module in cases:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.mimetype, 'text/html')
                page = response.get_data(as_text=True)
                for expected in ['erp-sidebar', 'role="alert"', number, '来源当前状态：未审核', f'href="{origin}"', '本次未生成任何单据']:
                    self.assertIn(expected, page)
                self.assertNotIn('form="source-editor"', page)
                self.assertNotIn('id="source-editor"', page)
                self.assertEqual(self.client.post(url, data={'csrf_token':'wrong'}).status_code, 403)
                self.denied.add((module, 'view'))
                self.assertEqual(self.client.get(url).status_code, 403)
                self.denied.clear()

    def test_reversed_order_blocks_stale_submit_retains_values_and_can_restart(self):
        url = f'/materials-erp/v2/inventory/from/purchase/{self.purchase}'
        set_purchase_approval(self.db, self.purchase, approve=True, actor_id=7)
        self.assertEqual(self.client.get(url).status_code, 200)
        set_purchase_approval(self.db, self.purchase, approve=False, actor_id=7)
        submitted = self.form(self.purchase_line, 'KEEP-<script>', '2.500001')
        response = self.client.post(url, data=submitted)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        for expected in ['fieldset disabled', 'value="KEEP-&lt;script&gt;"', 'value="2.500001"', f'value="{self.location}" selected', 'data-has-submitted="1"', '本次填写内容保留']:
            self.assertIn(expected, page)
        self.assertNotIn('form="source-editor"', page)
        self.assertNotIn('KEEP-<script>', page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_inventory_docs_v2').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM erp_stock_movements_v2').fetchone()[0], 0)
        set_purchase_approval(self.db, self.purchase, approve=True, actor_id=7)
        self.assertIn('form="source-editor"', self.client.get(url).get_data(as_text=True))
        self.assertEqual(self.client.post(url, data=submitted).status_code, 302)

    def test_unapproved_task_sources_and_sales_plan_retain_submissions_without_writes(self):
        from portal_tools.materials_erp.inventory_store import approve_task, reverse_task
        bom = create_bom(self.db, product_id=self.product, version='V1', lines=[dict(material_id=self.material, usage='2')], actor_id=7)
        approve_bom(self.db, bom, 7)
        sales_url = f'/materials-erp/v2/production/from-sales/{self.sales_line}'
        plan = {'csrf_token':'csrf', 'task_no':'KEEP-TASK', 'bom_id':str(bom), 'warehouse_id':str(self.warehouse), 'quantity':'5'}
        response = self.client.post(sales_url, data=plan)
        self.assertEqual(response.status_code, 400)
        for expected in ['fieldset disabled', 'value="KEEP-TASK"', 'value="5"', f'value="{bom}" selected', 'data-has-submitted="1"']:
            self.assertIn(expected, response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_production_tasks_v2').fetchone()[0], 0)
        set_order_approval(self.db, self.sales, approve=True, actor_id=7)
        self.assertEqual(self.client.post(sales_url, data=plan).status_code, 302)
        with connect(self.db) as db:
            task = db.execute('SELECT id FROM erp_production_tasks_v2').fetchone()[0]
        approve_task(self.db, task, 7)
        reverse_task(self.db, task, 7)
        for operation, product in [('issue', self.material), ('finish', self.product)]:
            with self.subTest(operation=operation):
                url = f'/materials-erp/v2/inventory/from-task/{task}/{operation}'
                response = self.client.get(url)
                self.assertEqual(response.status_code, 400)
                page = response.get_data(as_text=True)
                self.assertIn(f'href="/materials-erp/v2/production/task/{task}"', page)
                self.assertIn('来源当前状态：未审核', page)
                self.assertNotIn('id="source-editor"', page)
                response = self.client.post(url, data=self.form(product, 'KEEP-'+operation, '1.25'))
                self.assertEqual(response.status_code, 400)
                page = response.get_data(as_text=True)
                for expected in ['fieldset disabled', 'value="KEEP-'+operation+'"', 'value="1.25"', 'data-has-submitted="1"']:
                    self.assertIn(expected, page)
                self.assertNotIn('form="source-editor"', page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_inventory_docs_v2').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM erp_stock_movements_v2').fetchone()[0], 0)

    def test_order_to_receipt_then_shipment_remaining_and_source_identity(self):
        purchase_url = f'/materials-erp/v2/inventory/from/purchase/{self.purchase}'
        self.assertEqual(self.client.get(purchase_url).status_code, 400)
        set_purchase_approval(self.db, self.purchase, approve=True, actor_id=7)
        response = self.client.post(purchase_url, data=self.form(self.purchase_line,'IN-1','6'))
        self.assertEqual(response.status_code, 302)
        with connect(self.db) as db:
            receipt = db.execute('SELECT id FROM erp_inventory_docs_v2').fetchone()[0]
            self.assertEqual(db.execute('SELECT purchase_line_id FROM erp_inventory_lines_v2').fetchone()[0], self.purchase_line)
        approve_inventory_doc(self.db, receipt, 7)
        self.assertEqual(stock_balance(self.db,self.product,self.warehouse)['actual'],6)
        page = self.client.get(purchase_url).get_data(as_text=True)
        self.assertIn('max="4"', page)
        self.assertEqual(self.client.post(purchase_url,data=self.form(self.purchase_line,'IN-2','5')).status_code,400)
        self.assertEqual(self.client.post(purchase_url,data=self.form(9999,'IN-BAD','1')).status_code,400)
        set_order_approval(self.db,self.sales,approve=True,actor_id=7)
        sale_url = f'/materials-erp/v2/inventory/from/sales/{self.sales}'
        response = self.client.post(sale_url,data=self.form(self.sales_line,'OUT-1','3'))
        self.assertEqual(response.status_code,302)
        with connect(self.db) as db:
            shipment = db.execute("SELECT id FROM erp_inventory_docs_v2 WHERE kind='销售出库'").fetchone()[0]
        approve_inventory_doc(self.db,shipment,7)
        self.assertIn('max="7"',self.client.get(sale_url).get_data(as_text=True))
        self.assertEqual(stock_balance(self.db,self.product,self.warehouse)['actual'],3)

    def test_task_to_issue_and_finish_and_module_list_filters(self):
        from portal_tools.materials_erp.inventory_store import create_inventory_doc, approve_task
        set_order_approval(self.db,self.sales,approve=True,actor_id=7)
        bom=create_bom(self.db,product_id=self.product,version='V1',lines=[dict(material_id=self.material,usage='2')],actor_id=7)
        approve_bom(self.db,bom,7)
        self.client.post(f'/materials-erp/v2/production/from-sales/{self.sales_line}',data={'csrf_token':'csrf','task_no':'T1','bom_id':str(bom),'warehouse_id':str(self.warehouse),'quantity':'5'})
        with connect(self.db) as db:
            task=db.execute('SELECT id FROM erp_production_tasks_v2').fetchone()[0]
        issue_url=f'/materials-erp/v2/inventory/from-task/{task}/issue'
        self.assertEqual(self.client.get(issue_url).status_code,400)
        approve_task(self.db,task,7)
        self.assertIn('max="10"',self.client.get(issue_url).get_data(as_text=True))
        self.denied.add(('production','view'))
        self.assertEqual(self.client.post(issue_url,data=self.form(self.material,'ISSUE','6')).status_code,403)
        self.denied.clear()
        self.assertEqual(self.client.post(issue_url,data=self.form(self.product,'WRONG-PRODUCT','1')).status_code,400)
        self.assertEqual(self.client.post(issue_url,data=self.form(self.material,'ISSUE','6')).status_code,302)
        with connect(self.db) as db:
            issue=db.execute("SELECT id FROM erp_inventory_docs_v2 WHERE doc_no='ISSUE'").fetchone()[0]
        with self.assertRaisesRegex(ValueError,'库存不足'):
            approve_inventory_doc(self.db,issue,7)
        receipt=create_inventory_doc(self.db,doc_no='M-IN',kind='其他入库',lines=[dict(product_id=self.material,warehouse_id=self.warehouse,location_id=self.location,quantity='10')],actor_id=7)
        approve_inventory_doc(self.db,receipt,7)
        approve_inventory_doc(self.db,issue,7)
        self.assertIn('max="4"',self.client.get(issue_url).get_data(as_text=True))
        finish_url=f'/materials-erp/v2/inventory/from-task/{task}/finish'
        self.assertEqual(self.client.post(finish_url,data=self.form(self.product,'FINISH','2')).status_code,302)
        with connect(self.db) as db:
            finish=db.execute("SELECT id FROM erp_inventory_docs_v2 WHERE doc_no='FINISH'").fetchone()[0]
        approve_inventory_doc(self.db,finish,7)
        self.assertIn('max="3"',self.client.get(finish_url).get_data(as_text=True))
        page=self.client.get('/materials-erp/v2/inventory?kind=生产领料').get_data(as_text=True)
        self.assertIn('ISSUE',page)
        self.assertNotIn('M-IN',page)
        self.assertNotIn('FINISH',page)
        self.assertEqual(self.client.get('/materials-erp/v2/inventory?kind=invalid').status_code,400)

    def test_sources_require_both_modules_and_csrf(self):
        set_purchase_approval(self.db,self.purchase,approve=True,actor_id=7)
        url = f'/materials-erp/v2/inventory/from/purchase/{self.purchase}'
        form = self.form(self.purchase_line,'IN-1','2')
        for permission in [('purchase','view'),('inventory','view'),('inventory','create')]:
            self.denied.add(permission)
            self.assertEqual(self.client.get(url).status_code,403)
            self.assertEqual(self.client.post(url,data=form).status_code,403)
            self.denied.clear()
        form['csrf_token']='bad'
        self.assertEqual(self.client.post(url,data=form).status_code,403)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_inventory_docs_v2').fetchone()[0],0)

    def test_sales_task_prefill_and_overplanning_block(self):
        set_order_approval(self.db,self.sales,approve=True,actor_id=7)
        url = f'/materials-erp/v2/production/from-sales/{self.sales_line}'
        self.assertIn('还没有已审核 BOM',self.client.get(url).get_data(as_text=True))
        bom = create_bom(self.db,product_id=self.product,version='V1',lines=[dict(material_id=self.material,usage='2')],actor_id=7)
        approve_bom(self.db,bom,7)
        form={'csrf_token':'csrf','task_no':'TASK-1','bom_id':str(bom),'warehouse_id':str(self.warehouse),'quantity':'7'}
        self.denied.add(('sales','view'))
        self.assertEqual(self.client.post(url,data=form).status_code,403)
        self.denied.clear()
        response=self.client.post(url,data=form)
        self.assertEqual(response.status_code,302)
        self.assertIn('尚未安排 3',self.client.get(url).get_data(as_text=True))
        form['task_no']='TASK-2'
        self.assertEqual(self.client.post(url,data=form).status_code,400)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT required FROM erp_reservations_v2').fetchone()[0],'14')
        page=self.client.get(f'/materials-erp/v2/sales/{self.sales}').get_data(as_text=True)
        self.assertIn('生成销售出库单',page)
        self.assertIn('生成生产任务',page)

    def test_receipt_error_retains_all_lines_and_creates_nothing(self):
        purchase = create_purchase_order(self.db, order_no='PO-TWO', supplier='供应商', currency='人民币',
            lines=[dict(product_id=self.product,quantity='10',tax_price='2',tax_rate='0'),
                   dict(product_id=self.material,quantity='20',tax_price='1',tax_rate='0')], actor_id=7)
        set_purchase_approval(self.db,purchase,approve=True,actor_id=7)
        with connect(self.db) as db:
            ids = [str(r[0]) for r in db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=? ORDER BY id',(purchase,))]
        form = {'csrf_token':'csrf','doc_no':'KEEP-RECEIPT','source_id':ids,
                'quantity:'+ids[0]:'2.5','location:'+ids[0]:str(self.location),
                'quantity:'+ids[1]:'3.75','location:'+ids[1]:'99999'}
        url=f'/materials-erp/v2/inventory/from/purchase/{purchase}'
        response=self.client.post(url,data=form)
        self.assertEqual(response.status_code,400)
        page=response.get_data(as_text=True)
        for text in ['role="alert"','value="KEEP-RECEIPT"','value="2.5"','value="3.75"',
                     'value="99999" selected data-unavailable','data-has-submitted="1"']:
            self.assertIn(text,page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_inventory_docs_v2').fetchone()[0],0)
        form['location:'+ids[1]]=str(self.location)
        self.assertEqual(self.client.post(url,data=form).status_code,302)
        with connect(self.db) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT quantity FROM erp_inventory_lines_v2 ORDER BY id')],['2.5','3.75'])

    def test_sales_task_error_retains_plan_and_recovers(self):
        set_order_approval(self.db,self.sales,approve=True,actor_id=7)
        bom=create_bom(self.db,product_id=self.product,version='V1',lines=[dict(material_id=self.material,usage='2')],actor_id=7)
        approve_bom(self.db,bom,7)
        url=f'/materials-erp/v2/production/from-sales/{self.sales_line}'
        form={'csrf_token':'csrf','task_no':'KEEP-TASK','bom_id':str(bom),'warehouse_id':str(self.warehouse),'quantity':'11'}
        response=self.client.post(url,data=form)
        self.assertEqual(response.status_code,400)
        page=response.get_data(as_text=True)
        for text in ['role="alert"','value="KEEP-TASK"','value="11"',f'value="{bom}" selected', 'data-has-submitted="1"']:
            self.assertIn(text,page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_production_tasks_v2').fetchone()[0],0)
        form['quantity']='5'
        self.assertEqual(self.client.post(url,data=form).status_code,302)
        with connect(self.db) as db:
            task=db.execute('SELECT id FROM erp_production_tasks_v2').fetchone()[0]
        from portal_tools.materials_erp.inventory_store import approve_task
        approve_task(self.db,task,7)
        issue_url=f'/materials-erp/v2/inventory/from-task/{task}/issue'
        invalid=self.form(self.material,'KEEP-ISSUE','abc')
        response=self.client.post(issue_url,data=invalid)
        self.assertEqual(response.status_code,400)
        for text in ['role="alert"','value="KEEP-ISSUE"','value="abc"']:
            self.assertIn(text,response.get_data(as_text=True))
        invalid['quantity:'+str(self.material)]='4'
        self.assertEqual(self.client.post(issue_url,data=invalid).status_code,302)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_stock_movements_v2').fetchone()[0],0)
