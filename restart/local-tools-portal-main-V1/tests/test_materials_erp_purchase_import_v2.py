import csv
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from flask import Flask
from openpyxl import Workbook

from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.purchase_import import HEADERS, TEMPLATE_HEADERS, parse_purchase_file, preview_purchase, commit_purchase
from portal_tools.materials_erp.purchase_contract import decode


class PurchaseImportTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.db'
        self.product = add_master(self.path, 'product', code='001', name='原料', unit='米', actor_id=1)
        self.actor = 1
        self.permissions = True
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        register_operations_v2(app, db_path=lambda:self.path, require_access=lambda *_:None,
                               current_user_id=lambda:self.actor, csrf_token=lambda:'csrf-test', can_write=lambda:True,
                               can_action=lambda *_:self.permissions)
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda:'sales')
        self.client = app.test_client()
        self.row = ['PO-1', '供应商甲', '人民币', '001', '3', '1.125', '13']

    def file(self, rows, headers=HEADERS):
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
        return ('\ufeff' + output.getvalue()).encode('utf-8')

    def preview(self, rows):
        return self.client.post('/materials-erp/v2/purchase/import', data={'csrf_token':'csrf-test', 'file':(io.BytesIO(self.file(rows)), 'purchase.csv')})

    def test_template_xlsx_csv_validation_and_contract_atomicity(self):
        template = self.client.get('/materials-erp/v2/purchase/import/template')
        self.assertEqual(template.status_code, 200)
        self.assertEqual(next(csv.reader(io.StringIO(template.data.decode('utf-8-sig')))), list(TEMPLATE_HEADERS))
        workbook = Workbook()
        workbook.active.append(HEADERS)
        workbook.active.append(self.row)
        stream = io.BytesIO()
        workbook.save(stream)
        parsed = parse_purchase_file(stream.getvalue(), 'orders.xlsx')
        self.assertEqual(parsed['items'][0]['product_code'], '001')
        bad = self.row.copy()
        bad[4] = 'bad'
        good = self.row.copy()
        good[0] = 'PO-2'
        parsed = parse_purchase_file(self.file([self.row, bad, good]), 'orders.csv')
        with connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            result = commit_purchase(db, parsed, 1)
        self.assertEqual(result['imported'], ['PO-2'])
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT quantity FROM erp_purchase_lines_v2').fetchone()[0], '3')
        with self.assertRaises(ValueError):
            parse_purchase_file(b'wrong,headers\n1,2\n', 'orders.csv')
        formula = self.row.copy()
        formula[4] = '=1+1'
        self.assertIn('公式', parse_purchase_file(self.file([formula]), 'orders.csv')['errors'][0]['reason'])

    def test_missing_product_blocks_whole_order_and_conflicting_headers(self):
        bad = self.row.copy()
        bad[3] = 'MISSING'
        parsed = parse_purchase_file(self.file([self.row, bad]), 'orders.csv')
        with connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            result = commit_purchase(db, parsed, 1)
            self.assertEqual(result['imported'], [])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_lines_v2').fetchone()[0], 0)
        conflict = self.row.copy()
        conflict[2] = 'USD'
        parsed = parse_purchase_file(self.file([self.row, conflict]), 'orders.csv')
        with connect(self.path) as db:
            self.assertIn('币别不一致', preview_purchase(db, parsed)['errors'][0]['reason'])

    def test_web_preview_commit_permissions_ownership_and_replay(self):
        preview = self.preview([self.row, self.row])
        self.assertEqual(preview.status_code, 302)
        self.assertIn('2 条可识别明细', self.client.get(preview.location).get_data(as_text=True))
        self.assertEqual(self.client.post(preview.location, data={'csrf_token':'wrong'}).status_code, 403)
        self.actor = 2
        self.assertEqual(self.client.get(preview.location).status_code, 404)
        self.assertEqual(self.client.get(preview.location + '/errors').status_code, 404)
        self.actor = 1
        self.assertEqual(self.client.post(preview.location, data={'csrf_token':'csrf-test'}).status_code, 302)
        self.assertIn('已新增 1 张采购订单', self.client.get(preview.location).get_data(as_text=True))
        self.assertEqual(self.client.post(preview.location, data={'csrf_token':'csrf-test'}).status_code, 409)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_lines_v2').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT status FROM erp_purchase_orders_v2').fetchone()[0], '未审核')
        repeated = self.preview([self.row])
        self.assertIn('采购单号已存在', self.client.get(repeated.location).get_data(as_text=True))
        self.client.post(repeated.location, data={'csrf_token':'csrf-test'})
        self.assertIn('不能重复导入', self.client.get(repeated.location + '/errors').get_data(as_text=True))
        self.permissions = False
        for path in ('/materials-erp/v2/purchase/import', '/materials-erp/v2/purchase/import/template', preview.location, preview.location + '/errors'):
            self.assertEqual(self.client.get(path).status_code, 403)

    def test_commit_rechecks_master_and_expiry(self):
        preview = self.preview([self.row])
        with connect(self.path) as db:
            db.execute('UPDATE erp_products_v2 SET active=0 WHERE id=?', (self.product,))
        self.client.post(preview.location, data={'csrf_token':'csrf-test'})
        self.assertIn('已新增 0 张采购订单', self.client.get(preview.location).get_data(as_text=True))
        self.assertIn('已停用', self.client.get(preview.location + '/errors').get_data(as_text=True))
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0], 0)
            db.execute('UPDATE erp_purchase_import_batches_v2 SET created_at=0')
        self.assertEqual(self.client.get(preview.location).status_code, 404)

    def supplier(self, code='0007', name='供应商甲'):
        return add_master(self.path, 'supplier', code=code, name=name, actor_id=1,
            fields={'contact_name':'导入联系人', 'phone':'000-123456', 'address':'演示地址', 'payment_terms':'验收后 30 天'})

    def linked_preview(self, rows):
        return self.client.post('/materials-erp/v2/purchase/import', data={'csrf_token':'csrf-test',
            'file':(io.BytesIO(self.file(rows, TEMPLATE_HEADERS)), 'purchase.csv')})

    def test_supplier_code_links_and_freezes_previewed_contract(self):
        supplier = self.supplier()
        self.supplier('0008')  # Same name must not make explicit code ambiguous.
        response = self.linked_preview([self.row + ['0007'], self.row + ['0007']])
        self.assertEqual(response.status_code,302)
        page = self.client.get(response.location).get_data(as_text=True)
        for marker in ('导入联系人','验收后 30 天','可新增 1 张采购订单','0007'):
            self.assertIn(marker,page)
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET contact_name='以后联系人',payment_terms='以后条款' WHERE id=?",(supplier,))
        page = self.client.get(response.location).get_data(as_text=True)
        self.assertIn('验收后 30 天',page)
        self.assertNotIn('以后条款',page)
        self.assertEqual(self.client.post(response.location,data={'csrf_token':'csrf-test'}).status_code,302)
        with connect(self.path) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2').fetchone()
            self.assertEqual(order['supplier_id'],supplier)
            self.assertEqual(decode(order['contract_json'])['payment_terms'],'验收后 30 天')
            self.assertEqual(decode(order['contract_json'])['supplier_contact'],'导入联系人')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_lines_v2').fetchone()[0],2)
        result = self.client.get(response.location).get_data(as_text=True)
        self.assertIn(f'/materials-erp/v2/purchase/{order["id"]}',result)
        self.assertEqual(self.client.post(response.location,data={'csrf_token':'csrf-test'}).status_code,409)

    def test_blank_code_remains_manual_and_legacy_template_supported(self):
        self.supplier()
        self.supplier('0008')
        for number, headers, suffix in [('LEGACY',HEADERS,[]),('MANUAL',TEMPLATE_HEADERS,[''])]:
            data = self.file([[number]+self.row[1:]+suffix,], headers)
            response = self.client.post('/materials-erp/v2/purchase/import',data={'csrf_token':'csrf-test','file':(io.BytesIO(data),'orders.csv')})
            self.assertEqual(self.client.post(response.location,data={'csrf_token':'csrf-test'}).status_code,302)
        with connect(self.path) as db:
            orders = db.execute('SELECT * FROM erp_purchase_orders_v2').fetchall()
            self.assertEqual(len(orders),2)
            for order in orders:
                self.assertIsNone(order['supplier_id'])
                self.assertEqual(decode(order['contract_json'])['supplier_contact'],'')

    def test_bad_or_conflicting_codes_block_whole_order_and_preview_button(self):
        supplier = self.supplier()
        self.supplier('0008')
        for second in [self.row+['9999'], self.row+['0008'], self.row+[''], [self.row[0],'错误名称']+self.row[2:]+['0007']]:
            response = self.linked_preview([self.row+['0007'],second])
            page = self.client.get(response.location).get_data(as_text=True)
            self.assertIn('可新增 0 张采购订单',page)
            self.assertIn('disabled>确认新增有效采购单',page)
            self.client.post(response.location,data={'csrf_token':'csrf-test'})
            with connect(self.path) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0],0)
        response = self.linked_preview([self.row+['0007']])
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?',(supplier,))
        self.client.post(response.location,data={'csrf_token':'csrf-test'})
        self.assertIn('不存在或已停用',self.client.get(response.location+'/errors').get_data(as_text=True))
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_lines_v2').fetchone()[0],0)

    def test_supplier_rename_and_replacement_do_not_silently_reassociate(self):
        supplier = self.supplier()
        response = self.linked_preview([self.row+['0007']])
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='改名后' WHERE id=?",(supplier,))
        self.client.post(response.location,data={'csrf_token':'csrf-test'})
        self.assertIn('名称不一致',self.client.get(response.location+'/errors').get_data(as_text=True))
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='供应商甲' WHERE id=?",(supplier,))
        response = self.linked_preview([self.row+['0007']])
        # Simulate an external master replacement with the same code/name.
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET code='OLD' WHERE id=?",(supplier,))
        self.supplier()
        self.client.post(response.location,data={'csrf_token':'csrf-test'})
        self.assertIn('资料已变化',self.client.get(response.location+'/errors').get_data(as_text=True))
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0],0)

    def test_optional_code_xlsx_leading_zeros_formula_and_upload_errors(self):
        workbook = Workbook()
        workbook.active.append(TEMPLATE_HEADERS)
        workbook.active.append(self.row+['0007'])
        stream = io.BytesIO()
        workbook.save(stream)
        parsed = parse_purchase_file(stream.getvalue(),'orders.xlsx')
        self.assertEqual(parsed['items'][0]['supplier_code'],'0007')
        parsed = parse_purchase_file(self.file([self.row+['=1+1']],TEMPLATE_HEADERS),'orders.csv')
        self.assertIn('公式',parsed['errors'][0]['reason'])
        for data in [{'csrf_token':'csrf-test'}, {'csrf_token':'csrf-test','file':(io.BytesIO(b'bad,headers\n1,2'),'bad.csv')}]:
            response = self.client.post('/materials-erp/v2/purchase/import',data=data)
            self.assertEqual(response.status_code,400)
            page = response.get_data(as_text=True)
            self.assertIn('采购订单引入',page)
            self.assertIn('role="alert"',page)
            self.assertIn('上传并预览',page)
