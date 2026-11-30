import tempfile
import unittest
from pathlib import Path
from flask import Flask

from portal_tools.materials_erp.print_web import register_print_v2
from portal_tools.materials_erp.inventory_store import add_master, create_bom, approve_bom, create_task_from_sales, approve_task, create_inventory_doc
from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval
from portal_tools.materials_erp.sales_store import import_orders, connect, set_order_approval
from portal_tools.materials_erp.stocktake_store import create_stocktake
from portal_tools.materials_erp.print_settings import save_print_settings


class PrintTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'erp.db'
        self.allowed = True
        self.denied_action = None
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_print_v2(app, db_path=lambda: self.db, require_access=lambda *_: None, current_user_id=lambda: 1, can_action=lambda m,a: self.allowed and a != self.denied_action)
        self.client = app.test_client()
        self.product = add_master(self.db, 'product', code='F', name='成品 <script>alert(1)</script>', unit='个', actor_id=1)
        self.raw = add_master(self.db, 'product', code='M', name='原料', unit='米', actor_id=1)
        self.warehouse = add_master(self.db, 'warehouse', code='W', name='仓库', actor_id=1)
        self.location = add_master(self.db, 'location', code='L', name='仓位', warehouse_id=self.warehouse, actor_id=1)

    def preview(self, kind, identifier, expected):
        response = self.client.get(f'/materials-erp/v2/print/{kind}/{identifier}')
        self.assertEqual(response.status_code, 200)
        self.assertIn(expected, response.get_data(as_text=True))
        self.assertNotIn('<script>alert(1)</script>', response.get_data(as_text=True))
        return response.get_data(as_text=True)

    def test_every_document_prints_from_ledger(self):
        item = dict(source_row=1,order_no='S1',order_on='2026-10-28',customer_code='C',customer_name='客户',po_number='PO',currency='USD',notes='备注',product_code='F',product_name='成品',unit='个',quantity='3',tax_price='1.125',tax_rate='13',delivery_on='2026-11-01')
        import_orders(self.db, {'items':[item], 'errors':[]}, mode='新增', actor_id=1)
        with connect(self.db) as db:
            sales = db.execute('SELECT id FROM sales_orders_v2').fetchone()[0]
            sales_line = db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0]
        html = self.preview('sales', sales, '3.38 USD')
        header = html.split('<thead>')[1].split('</thead>')[0]
        for value in ('S1', '状态：未审核', '币别：USD', '客户：C 客户', 'PO Number：PO'):
            self.assertIn(value, header)
        self.assertIn('客户确认：', html)
        set_order_approval(self.db, sales, approve=True, actor_id=1)
        header = self.preview('sales', sales, '3.38 USD').split('<thead>')[1].split('</thead>')[0]
        self.assertIn('状态：已审核', header)
        self.assertNotIn('状态：未审核', header)
        bom = create_bom(self.db, product_id=self.product, version='1', lines=[{'material_id':self.raw,'usage':'2'}], actor_id=1)
        self.assertIn('复核：', self.preview('bom', bom, '每件用量'))
        approve_bom(self.db, bom, 1)
        task = create_task_from_sales(self.db, sales_line_id=sales_line,bom_id=bom,warehouse_id=self.warehouse,task_no='T',task_quantity='3',actor_id=1)
        approve_task(self.db, task, 1)
        self.assertIn('生产负责人：', self.preview('task', task, '需求数量'))
        purchase = create_purchase_order(self.db,order_no='P',supplier='供应商',currency='USD',lines=[{'product_id':self.raw,'quantity':'6','tax_price':'1.125','tax_rate':'13'}],actor_id=1)
        self.preview('purchase', purchase, '6.75 USD')
        set_purchase_approval(self.db,purchase,approve=True,actor_id=1)
        with connect(self.db) as db:
            purchase_line = db.execute('SELECT id FROM erp_purchase_lines_v2').fetchone()[0]
        signatures = {'采购入库': ('交货人', '收货人'), '销售出库': ('发货人', '客户签收'),
                      '生产领料': ('发料人', '领料人'), '完工入库': ('交货人', '入库验收'),
                      '其他入库': ('交货人', '收货人'), '其他出库': ('发货人', '领用人')}
        for kind, labels in signatures.items():
            line = dict(product_id=self.product if kind in {'销售出库','完工入库'} else self.raw,warehouse_id=self.warehouse,location_id=self.location,quantity='1')
            if kind == '采购入库': line['purchase_line_id'] = purchase_line
            if kind == '销售出库': line['sales_line_id'] = sales_line
            doc = create_inventory_doc(self.db,doc_no=kind,kind=kind,task_id=task if kind in {'生产领料','完工入库'} else None,lines=[line],actor_id=1)
            html = self.preview('inventory', doc, kind+'单')
            for label in labels:
                self.assertIn(f'<b>{label}：</b> <span>____________</span>', html)
            self.assertIn('状态：未审核', html.split('<thead>')[1].split('</thead>')[0])
        count = create_stocktake(self.db,doc_no='COUNT',lines=[dict(product_id=self.raw,warehouse_id=self.warehouse,location_id=self.location,counted='2')],actor_id=1)
        self.assertIn('盘点人：', self.preview('stocktake',count,'差异'))
        self.assertNotIn('aria-label="签字确认"', self.preview('master',0,'基础资料列表'))
        self.allowed = False
        self.assertEqual(self.client.get(f'/materials-erp/v2/print/sales/{sales}').status_code,403)
        self.assertEqual(self.client.get('/materials-erp/v2/print/master/0').status_code,403)
        self.allowed = True
        self.assertEqual(self.client.get('/materials-erp/v2/print/sales/99999').status_code,404)

    def test_paper_settings_and_separate_print_permission(self):
        save_print_settings(self.db, {'company_name':'公司 <script>bad</script>', 'company_address':'测试地址', 'company_phone':'10000', 'paper':'third-a4'}, 1)
        html = self.preview('master', 0, 'size: 210mm 99mm')
        self.assertIn('公司 &lt;script&gt;bad&lt;/script&gt;', html)
        self.assertNotIn('<script>bad</script>', html)
        self.assertIn('北京时间', html)
        response = self.client.get('/materials-erp/v2/print/master/0?paper=a4-portrait')
        self.assertIn('size: A4 portrait', response.get_data(as_text=True))
        self.assertEqual(self.client.get('/materials-erp/v2/print/master/0?paper=untrusted-css').status_code, 400)
        for action in ('view', 'print'):
            self.denied_action = action
            self.assertEqual(self.client.get('/materials-erp/v2/print/master/0').status_code, 403)
        with self.assertRaises(ValueError):
            save_print_settings(self.db, {'paper':'bad'}, 1)


if __name__ == '__main__':
    unittest.main()
