import tempfile
import re
from html import unescape
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.sales_store import connect, import_orders, set_order_approval


class OperationsWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'erp.db'
        self.allowed = True
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda: self.db, require_access=lambda *_: None, current_user_id=lambda: 7, csrf_token=lambda: 'csrf', can_write=lambda: self.allowed)
        self.client = app.test_client()

    def test_inventory_multiline_create_and_edit_are_guarded(self):
        from portal_tools.materials_erp.inventory_store import add_master
        product = add_master(self.db, 'product', code='MULTI', name='多行商品', unit='米', actor_id=7)
        warehouse = add_master(self.db, 'warehouse', code='W', name='仓库', actor_id=7)
        location = add_master(self.db, 'location', code='L', name='仓位', warehouse_id=warehouse, actor_id=7)
        data = {'csrf_token':'csrf', 'doc_no':'MULTI-IN', 'kind':'其他入库', 'product_id':[str(product),str(product),''], 'location_id':[str(location),str(location),''], 'quantity':['2','3','']}
        self.assertEqual(self.client.post('/materials-erp/v2/inventory', data=data).status_code, 302)
        with connect(self.db) as db:
            doc = db.execute('SELECT id FROM erp_inventory_docs_v2').fetchone()[0]
            lines = [str(r[0]) for r in db.execute('SELECT id FROM erp_inventory_lines_v2 WHERE doc_id=?', (doc,))]
        self.assertEqual(len(lines), 2)
        url = f'/materials-erp/v2/inventory/document/{doc}'
        self.assertIn('MULTI-IN', self.client.get(url).get_data(as_text=True))
        form = {'csrf_token':'bad', 'doc_no':'MULTI-IN', 'revision':'0', 'line_id':lines, **{'quantity:'+key:'4' for key in lines}}
        self.assertEqual(self.client.post(url, data=form).status_code, 403)
        form['csrf_token'] = 'csrf'
        self.allowed = False
        self.assertEqual(self.client.post(url, data=form).status_code, 403)
        self.allowed = True
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        self.assertEqual(self.client.post(url, data=form).status_code, 400)
        with connect(self.db) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT quantity FROM erp_inventory_lines_v2 WHERE doc_id=?', (doc,))], ['4','4'])
        data['doc_no'] = 'BAD-ROWS'
        data['quantity'] = ['1']
        self.assertEqual(self.client.post('/materials-erp/v2/inventory', data=data).status_code, 400)

    def test_create_purchase_error_preserves_rows_and_recovers(self):
        from portal_tools.materials_erp.inventory_store import add_master
        product = add_master(self.db, 'product', code='ENTRY', name='录入商品', unit='个', actor_id=7)
        url = '/materials-erp/v2/purchase'
        form = {'csrf_token':'csrf', 'order_no':'KEEP-P', 'supplier':'<script>alert(1)</script>', 'currency':'USD',
                'product_id':[str(product),str(product)], 'quantity':['2','bad-decimal'],
                'tax_price':['1.2345','7'], 'tax_rate':['13','0']}
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertRegex(page, r'class="[^"]*\berp-create-page\b[^"]*"')
        for value in ('data-has-submitted="1"', 'value="KEEP-P"',
                      'value="bad-decimal"', 'value="1.2345"', 'value="USD"', '&lt;script&gt;'):
            self.assertIn(value, page)
        self.assertNotIn('<script>alert(1)</script>', page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_purchase_orders_v2').fetchone()[0], 0)
        form['quantity'][1] = '3'
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 409)
        self.assertIn('value="KEEP-P"', response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_purchase_orders_v2').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM erp_purchase_lines_v2').fetchone()[0], 2)
        # Incomplete columns must not discard the later row or an unavailable selection.
        form.update(order_no='KEEP-BAD', product_id=[str(product),'99999'], quantity=['2'])
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        self.assertIn('value="99999" selected data-unavailable', response.get_data(as_text=True))
        self.assertIn('value="7"', response.get_data(as_text=True))
        form['csrf_token'] = 'wrong'
        self.assertEqual(self.client.post(url, data=form).status_code, 403)
        form['csrf_token'] = 'csrf'
        self.allowed = False
        self.assertEqual(self.client.post(url, data=form).status_code, 403)

    def test_create_inventory_and_stocktake_errors_return_to_correct_form(self):
        from portal_tools.materials_erp.inventory_store import add_master
        product = add_master(self.db, 'product', code='ENTRY', name='录入商品', unit='个', actor_id=7)
        warehouse = add_master(self.db, 'warehouse', code='ENTRY-W', name='测试仓', actor_id=7)
        location = add_master(self.db, 'location', code='ENTRY-L', name='测试位', warehouse_id=warehouse, actor_id=7)
        for kind in ('其他入库','物料清点'):
            form = {'csrf_token':'csrf', 'doc_no':'KEEP-'+kind, 'kind':kind,
                    'product_id':[str(product)], 'location_id':[str(location)], 'quantity':['bad-decimal']}
            response = self.client.post('/materials-erp/v2/inventory', data=form)
            self.assertEqual(response.status_code, 400)
            page = response.get_data(as_text=True)
            for value in ('class="erp-create-page"', 'data-has-submitted="1"', 'value="bad-decimal"',
                          'value="KEEP-'+kind+'"', 'name="kind" value="'+kind+'"'):
                self.assertIn(value, page)
            self.assertNotIn('name="purchase_line_id"', page)
            self.assertNotIn('name="sales_line_id"', page)
            form['quantity'] = ['0' if kind=='物料清点' else '2']
            response = self.client.post('/materials-erp/v2/inventory', data=form)
            self.assertEqual(response.status_code, 302)
            from urllib.parse import unquote
            self.assertIn('kind='+kind, unquote(response.location))
            response = self.client.post('/materials-erp/v2/inventory', data=form)
            self.assertEqual(response.status_code, 409)
            self.assertIn('value="'+form['quantity'][0]+'"', response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_inventory_docs_v2').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM erp_stocktakes_v2').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT counted FROM erp_stocktake_lines_v2').fetchone()[0], '0')
            self.assertEqual(db.execute('SELECT count(*) FROM erp_stock_movements_v2').fetchone()[0], 0)

    def test_other_master_records_and_edit_are_permission_checked(self):
        for kind in ('supplier', 'department', 'employee', 'currency', 'unit'):
            response = self.client.post('/materials-erp/v2/master', data={'csrf_token': 'csrf', 'kind': kind, 'code': '01', 'name': kind})
            self.assertEqual(response.status_code, 302)
        with connect(self.db) as db:
            record = db.execute("SELECT id FROM erp_basic_records_v2 WHERE kind='supplier'").fetchone()[0]
        self.allowed = False
        data = {'csrf_token': 'csrf', 'action': 'save', 'revision': '0', 'code': '01', 'name': '新供应商', 'details': '联系人'}
        detail = f'/materials-erp/v2/master/supplier/{record}'
        self.assertEqual(self.client.post(detail, data=data).status_code, 403)
        self.allowed = True
        self.assertEqual(self.client.post(detail, data=data).status_code, 302)
        self.assertIn('新供应商', self.client.get('/materials-erp/v2/master?kind=supplier').get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT name,details FROM erp_basic_records_v2 WHERE id=?", (record,)).fetchone()[:], ('新供应商', '联系人'))
            self.assertEqual(db.execute("SELECT count(*) FROM erp_operation_log_v2 WHERE entity='supplier' AND action='修改基础资料'").fetchone()[0], 1)

    def test_purchase_detail_error_retains_contract_rows_and_revision(self):
        from portal_tools.materials_erp.inventory_store import add_master
        from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval
        from portal_tools.materials_erp.purchase_contract import decode
        product = add_master(self.db, 'product', code='KEEP', name='保留商品', unit='个', actor_id=7)
        order = create_purchase_order(self.db, order_no='KEEP-DETAIL', supplier='原供应商', currency='USD', actor_id=7,
                                      lines=[dict(product_id=product, quantity='2', tax_price='3'), dict(product_id=product, quantity='4', tax_price='5')])
        url = f'/materials-erp/v2/purchase/{order}'
        with connect(self.db) as db:
            ids = [str(r[0]) for r in db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=? ORDER BY id', (order,))]
        form = {'csrf_token':'csrf', 'action':'save', 'revision':'0', 'line_id':ids, 'remove':ids[1],
                'supplier':'新供应商', 'currency':'EUR', 'contract_present':'1', 'order_on':'2026-10-29',
                'buyer_contact':'合同联系人', 'payment_terms':'保留付款条款 <script>alert(1)</script>',
                f'product_id:{ids[0]}':str(product), f'quantity:{ids[0]}':'bad-number', f'tax_price:{ids[0]}':'1.2345', f'tax_rate:{ids[0]}':'13',
                f'notes:{ids[0]}':'保留原行备注', 'product_id:new1':str(product), 'quantity:new1':'7',
                'tax_price:new1':'2', 'tax_rate:new1':'0', 'details:new1':'保留新增描述'}
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        for value in ('data-has-submitted="1"', 'name="revision" value="0"', 'value="bad-number"',
                      'value="新供应商"', 'value="EUR"', 'value="合同联系人"', 'value="保留原行备注"',
                      'value="保留新增描述"', '&lt;script&gt;', 'aria-label="删除第 2 行" checked',
                      'data-purchase-action', 'materials_erp_purchase_edit.js'):
            self.assertIn(value, page)
        self.assertNotIn('<script>alert(1)</script>', page)
        with connect(self.db) as db:
            self.assertEqual(tuple(db.execute('SELECT supplier,currency,revision FROM erp_purchase_orders_v2 WHERE id=?', (order,)).fetchone()), ('原供应商','USD',0))
            self.assertEqual([r[0] for r in db.execute('SELECT quantity FROM erp_purchase_lines_v2 WHERE order_id=? ORDER BY id', (order,))], ['2','4'])
        form[f'quantity:{ids[0]}'] = '3'
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        with connect(self.db) as db:
            saved = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (order,)).fetchone()
            self.assertEqual((saved['supplier'], saved['currency'], saved['revision']), ('新供应商','EUR',1))
            self.assertEqual(decode(saved['contract_json'])['payment_terms'], form['payment_terms'])
            self.assertEqual([r[0] for r in db.execute('SELECT quantity FROM erp_purchase_lines_v2 WHERE order_id=? ORDER BY id', (order,))], ['3','7'])
        # The old page cannot adopt the latest revision or silently replace changed rows.
        form['supplier'] = '过期提交'
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        self.assertIn('name="revision" value="0"', response.get_data(as_text=True))
        self.assertIn('value="过期提交"', response.get_data(as_text=True))
        self.assertIn(f'name="line_id" value="{ids[1]}"', response.get_data(as_text=True))
        self.assertEqual(self.client.post(url, data={**form, 'csrf_token':'bad'}).status_code, 403)
        self.allowed = False
        self.assertEqual(self.client.post(url, data=form).status_code, 403)
        self.allowed = True
        set_purchase_approval(self.db, order, approve=True, actor_id=7)
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        self.assertIn('<fieldset disabled>', response.get_data(as_text=True))
        self.assertNotIn('>保存订单</button>', response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(tuple(db.execute('SELECT supplier,status,revision FROM erp_purchase_orders_v2 WHERE id=?', (order,)).fetchone()), ('新供应商','已审核',2))

    def test_purchase_detail_partial_new_row_is_not_silently_ignored(self):
        from portal_tools.materials_erp.inventory_store import add_master
        from portal_tools.materials_erp.purchase_store import create_purchase_order
        product = add_master(self.db, 'product', code='PARTIAL', name='不完整新增行', unit='个', actor_id=7)
        order = create_purchase_order(self.db, order_no='PARTIAL', supplier='供应商', currency='USD', actor_id=7,
                                      lines=[dict(product_id=product, quantity='2', tax_price='3')])
        with connect(self.db) as db:
            key = str(db.execute('SELECT id FROM erp_purchase_lines_v2').fetchone()[0])
        form = {'csrf_token':'csrf','revision':'0','line_id':key,'supplier':'供应商','currency':'USD',
                f'product_id:{key}':str(product),f'quantity:{key}':'9',f'tax_price:{key}':'3',f'tax_rate:{key}':'0',
                'quantity:new1':'8','tax_price:new1':'2','tax_rate:new1':'0'}
        response = self.client.post(f'/materials-erp/v2/purchase/{order}', data=form)
        self.assertEqual(response.status_code, 400)
        self.assertIn('name="quantity:new1" aria-label="新增第 1 行数量" inputmode="decimal" value="8"', response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT quantity FROM erp_purchase_lines_v2').fetchone()[0], '2')
            self.assertEqual(db.execute('SELECT revision FROM erp_purchase_orders_v2').fetchone()[0], 0)

    def test_master_and_purchase_web_flow_and_permissions(self):
        self.assertEqual(self.client.post('/materials-erp/v2/master', data={'kind': 'product', 'category': 'CP', 'code': 'M', 'name': '原料', 'unit': '米', 'csrf_token': 'bad'}).status_code, 403)
        self.allowed = False
        self.assertEqual(self.client.post('/materials-erp/v2/master', data={'kind': 'product', 'category': 'CP', 'code': 'M', 'name': '原料', 'unit': '米', 'csrf_token': 'csrf'}).status_code, 403)
        self.allowed = True
        result = self.client.post('/materials-erp/v2/master', data={'kind': 'product', 'category': 'CP', 'code': 'M', 'name': '原料', 'unit': '米', 'csrf_token': 'csrf'})
        self.assertEqual(result.status_code, 302)
        with connect(self.db) as db:
            product = db.execute('SELECT id FROM erp_products_v2').fetchone()[0]
        self.client.post('/materials-erp/v2/master', data={'csrf_token': 'csrf', 'kind': 'warehouse', 'code': 'W', 'name': '仓库'})
        with connect(self.db) as db:
            warehouse = db.execute('SELECT id FROM erp_warehouses_v2').fetchone()[0]
        self.client.post('/materials-erp/v2/master', data={'csrf_token': 'csrf', 'kind': 'location', 'warehouse_id': str(warehouse), 'code': 'L', 'name': '仓位'})
        with connect(self.db) as db:
            location = db.execute('SELECT id FROM erp_locations_v2').fetchone()[0]
        result = self.client.post('/materials-erp/v2/purchase', data={'csrf_token': 'csrf', 'order_no': 'P1', 'supplier': '供应商', 'currency': '人民币', 'product_id': [str(product), ''], 'quantity': ['10', ''], 'tax_price': ['2', ''], 'tax_rate': ['13', '']})
        self.assertEqual(result.status_code, 302)
        with connect(self.db) as db:
            order = db.execute('SELECT id FROM erp_purchase_orders_v2').fetchone()[0]
        self.assertIn('P1', self.client.get('/materials-erp/v2/purchase').get_data(as_text=True))
        detail = f'/materials-erp/v2/purchase/{order}'
        with connect(self.db) as db:
            purchase_line = db.execute('SELECT id FROM erp_purchase_lines_v2').fetchone()[0]
        form = {'csrf_token': 'csrf', 'revision': '0', 'supplier': '供应商', 'currency': 'USD', 'line_id': str(purchase_line), f'product_id:{purchase_line}': str(product), f'quantity:{purchase_line}': '10', f'tax_price:{purchase_line}': '2.5', f'tax_rate:{purchase_line}': '13'}
        self.assertIn('P1', self.client.get(detail).get_data(as_text=True))
        self.assertEqual(self.client.post(detail, data=form).status_code, 302)
        self.assertIn('25.00 USD', self.client.get(detail).get_data(as_text=True))
        self.assertEqual(self.client.post(detail, data=form).status_code, 400)
        self.assertEqual(self.client.post(f'/materials-erp/v2/purchase/{order}/approval', data={'csrf_token': 'csrf', 'action': '审核'}).status_code, 302)
        self.assertEqual(self.client.post(detail, data={'csrf_token': 'csrf', 'revision': '2', 'action': 'delete'}).status_code, 400)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT status FROM erp_purchase_orders_v2').fetchone()[0], '已审核')
            line = db.execute('SELECT id FROM erp_purchase_lines_v2').fetchone()[0]
        result = self.client.post('/materials-erp/v2/inventory', data={'csrf_token': 'csrf', 'doc_no': 'R1', 'kind': '采购入库', 'product_id': str(product), 'location_id': str(location), 'quantity': '5', 'purchase_line_id': str(line)})
        self.assertEqual(result.status_code, 302)
        with connect(self.db) as db:
            receipt = db.execute('SELECT id FROM erp_inventory_docs_v2').fetchone()[0]
        self.assertEqual(self.client.post(f'/materials-erp/v2/inventory/inventory/{receipt}/approval', data={'csrf_token': 'csrf', 'action': '审核'}).status_code, 302)
        page = self.client.get('/materials-erp/v2/inventory?kind=采购入库')
        self.assertEqual(page.status_code, 200)
        self.assertIn('R1', page.get_data(as_text=True))
        result = self.client.post('/materials-erp/v2/inventory', data={'csrf_token': 'csrf', 'doc_no': 'C1', 'kind': '物料清点', 'product_id': str(product), 'location_id': str(location), 'quantity': '4'})
        self.assertEqual(result.status_code, 302)
        with connect(self.db) as db:
            count = db.execute('SELECT id FROM erp_stocktakes_v2').fetchone()[0]
        self.assertEqual(self.client.post(f'/materials-erp/v2/inventory/stocktake/{count}/approval', data={'csrf_token': 'csrf', 'action': '审核'}).status_code, 302)


    def test_production_from_approved_sales(self):
        for code in ('F', 'M'):
            self.assertEqual(self.client.post('/materials-erp/v2/master', data={'kind': 'product', 'category': 'CP', 'code': code, 'name': code, 'unit': '个', 'csrf_token': 'csrf'}).status_code, 302)
        self.client.post('/materials-erp/v2/master', data={'kind': 'warehouse', 'code': 'W', 'name': '库', 'csrf_token': 'csrf'})
        with connect(self.db) as db:
            ids = {r['code']: r['id'] for r in db.execute('SELECT id,code FROM erp_products_v2')}
            warehouse = db.execute('SELECT id FROM erp_warehouses_v2').fetchone()[0]
        item = {'source_row': 2, 'order_no': 'S1', 'order_on': '2026-10-01', 'customer_code': 'C', 'customer_name': '客户', 'po_number': '', 'currency': '人民币', 'notes': '', 'product_code': 'F', 'product_name': 'F', 'unit': '个', 'quantity': '10', 'tax_price': '1', 'delivery_on': '2026-11-01'}
        import_orders(self.db, {'items': [item], 'errors': []}, mode='新增', actor_id=7)
        with connect(self.db) as db:
            order = db.execute('SELECT id FROM sales_orders_v2').fetchone()[0]
            sales_line = db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0]
        set_order_approval(self.db, order, approve=True, actor_id=7)
        res = self.client.post('/materials-erp/v2/production', data={'csrf_token': 'csrf', 'action': '新建BOM', 'product_id': str(ids['F']), 'version': '1', 'material_id': [str(ids['M']), ''], 'usage': ['2', '']})
        self.assertEqual(res.status_code, 302)
        with connect(self.db) as db:
            bom = db.execute('SELECT id FROM erp_boms_v2').fetchone()[0]
        detail = f'/materials-erp/v2/production/bom/{bom}'
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.assertEqual(self.client.post(detail, data={'csrf_token': 'csrf', 'revision': '0', 'version': '1', 'material_id': str(ids['M']), 'usage': '2'}).status_code, 302)
        self.assertEqual(self.client.post('/materials-erp/v2/production', data={'csrf_token': 'csrf', 'action': '审核BOM', 'bom_id': bom}).status_code, 302)
        res = self.client.post('/materials-erp/v2/production', data={'csrf_token': 'csrf', 'action': '新建任务', 'task_no': 'T1', 'sales_line_id': sales_line, 'bom_id': bom, 'warehouse_id': warehouse, 'quantity': '10'})
        self.assertEqual(res.status_code, 302)
        with connect(self.db) as db:
            task = db.execute('SELECT id FROM erp_production_tasks_v2').fetchone()[0]
        self.assertEqual(self.client.post('/materials-erp/v2/production', data={'csrf_token': 'csrf', 'action': '审核任务', 'task_id': task}).status_code, 302)
        self.assertIn('T1', self.client.get('/materials-erp/v2/production').get_data(as_text=True))
        task_page = self.client.get(f'/materials-erp/v2/production/task/{task}')
        self.assertEqual(task_page.status_code, 200)
        self.assertIn('任务用料', task_page.get_data(as_text=True))
        self.assertIn('20', task_page.get_data(as_text=True))
        shortage = self.client.post('/materials-erp/v2/production/shortage', data={'csrf_token': 'csrf', 'task_id': task})
        self.assertEqual(shortage.status_code, 200)
        self.assertIn('20', shortage.get_data(as_text=True))
        token = unescape(re.search(r'name="plan_token" value="([^"]+)"', shortage.get_data(as_text=True)).group(1))
        key = f"{task}:{ids['M']}:{warehouse}"
        data = {'csrf_token': 'csrf', 'plan_token': token, 'order_no': 'P-PLAN', 'supplier': '供应商', 'currency': '人民币', f'quantity:{key}': '18', f'tax_price:{key}': '3', f'tax_rate:{key}': '13'}
        self.assertEqual(self.client.post('/materials-erp/v2/production/shortage/create', data=data).status_code, 302)
        self.assertEqual(self.client.post('/materials-erp/v2/production/shortage/create', data=data).status_code, 400)
        with connect(self.db) as db:
            line = db.execute('SELECT * FROM erp_purchase_lines_v2').fetchone()
            self.assertEqual((line['quantity'], line['production_task_id'], line['planned_warehouse_id']), ('18', task, warehouse))



if __name__ == '__main__':
    unittest.main()
