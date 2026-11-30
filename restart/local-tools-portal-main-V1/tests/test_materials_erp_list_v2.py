"""Document list boundaries: grouping, exact values, and permission-aware controls."""
import tempfile
import unittest
from pathlib import Path
from flask import Flask
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.inventory_store import add_master, create_bom, create_inventory_doc
from portal_tools.materials_erp.purchase_store import create_purchase_order
from portal_tools.materials_erp.list_view import document_grid


class DocumentListTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'test.db'
        self.app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        self.app.secret_key = 'test-only'
        self.app.add_url_rule('/legacy', endpoint='materials_erp_home', view_func=lambda:'')
        self.denied = set()
        opts = dict(db_path=lambda:self.path,require_access=lambda *_:None,current_user_id=lambda:1,csrf_token=lambda:'csrf',can_write=lambda:True,can_action=lambda m,a:(m,a) not in self.denied)
        register_sales_v2(self.app,**opts)
        register_operations_v2(self.app,**opts)
        self.client = self.app.test_client()
        self.p = add_master(self.path,'product',code='P1',name='成品',unit='个',actor_id=1)
        self.m = add_master(self.path,'product',code='M1',name='检索原料',unit='米',actor_id=1)

    def order(self,no,currency='人民币'):
        return create_purchase_order(self.path,order_no=no,supplier='供应商',currency=currency,actor_id=1,lines=[dict(product_id=self.p,quantity='1.234567',tax_price='2.5000'),dict(product_id=self.m,quantity='2.5',tax_price='1')])

    def grid(self,url,kind='purchase'):
        with self.app.test_request_context(url),connect(self.path) as db:
            return document_grid(db,kind)

    def test_search_keeps_whole_document_and_exact_units(self):
        self.order('PO1')
        self.order('PO2','USD')
        g=self.grid('/materials-erp/v2/purchase?q=检索原料')
        self.assertEqual([len(x) for x in g['groups']],[2,2])
        totals={(t['label'],t['unit']):str(t['value']) for t in g['totals']}
        self.assertEqual(totals[('数量','个')],'2.469134')
        self.assertEqual(totals[('数量','米')],'5.0')
        self.assertIn(('含税金额','USD'),totals)
        html=self.client.get('/materials-erp/v2/purchase').get_data(as_text=True)
        self.assertIn('1.234567',html)
        self.assertIn('rowspan="2"',html)

    def test_page_does_not_split_document_and_retains_filter(self):
        for i in range(51): self.order(f'PO{i:03}')
        g=self.grid('/materials-erp/v2/purchase?q=PO&page=2&page_size=50')
        self.assertEqual(g['order_count'],51)
        self.assertEqual(g['line_count'],102)
        self.assertEqual(len(g['groups']),1)
        self.assertEqual(len(g['groups'][0]),2)
        self.assertEqual(g['offset'],100)
        self.assertIn('q=PO',g['previous'])
        self.assertEqual(g['groups'][0][0]['number'],'PO000')

    def test_permissions_hide_action_controls_but_keep_list(self):
        self.order('PO1')
        self.denied.update({('purchase','approve'),('purchase','reverse'),('purchase','print'),('purchase','create')})
        html=self.client.get('/materials-erp/v2/purchase').get_data(as_text=True)
        self.assertIn('PO1',html)
        self.assertNotIn('data-ledger-action="approve"',html)
        self.assertNotIn('data-ledger-link="print"',html)
        self.assertNotIn('id="ledger-create-open"',html)

    def test_bom_category_filters_by_actual_product(self):
        create_bom(self.path,product_id=self.p,version='V1',lines=[dict(material_id=self.m,usage='0.123456')],actor_id=1)
        g=self.grid(f'/materials-erp/v2/production?view=bom&category={self.p}','bom')
        self.assertEqual(g['order_count'],1)
        self.assertEqual(g['groups'][0][0]['display_numbers']['usage'],'0.123456')
        self.assertEqual(self.grid('/materials-erp/v2/production?view=bom&category=999','bom')['order_count'],0)

    def test_inventory_kind_filter_and_merged_lines(self):
        w=add_master(self.path,'warehouse',code='W',name='仓库',actor_id=1)
        l=add_master(self.path,'location',code='L',name='仓位',warehouse_id=w,actor_id=1)
        create_inventory_doc(self.path,doc_no='IN1',kind='其他入库',lines=[dict(product_id=p,warehouse_id=w,location_id=l,quantity='1') for p in (self.p,self.m)],actor_id=1)
        html=self.client.get('/materials-erp/v2/inventory?kind=其他入库').get_data(as_text=True)
        self.assertIn('IN1',html)
        self.assertIn('rowspan="2"',html)
        self.assertNotIn('IN1',self.client.get('/materials-erp/v2/inventory?kind=其他出库').get_data(as_text=True))

    def test_stock_query_approval_exact_units_and_filters(self):
        from portal_tools.materials_erp.inventory_store import approve_inventory_doc
        from portal_tools.materials_erp.stock_query import stock_grid
        from decimal import Decimal
        w=add_master(self.path,'warehouse',code='W',name='仓库',actor_id=1)
        l=add_master(self.path,'location',code='L',name='仓位',warehouse_id=w,actor_id=1)
        doc=create_inventory_doc(self.path,doc_no='IN',kind='其他入库',lines=[dict(product_id=self.p,warehouse_id=w,location_id=l,quantity='1.234567'),dict(product_id=self.m,warehouse_id=w,location_id=l,quantity='2.5')],actor_id=1)
        self.assertIn('暂无符合条件',self.client.get('/materials-erp/v2/inventory').get_data(as_text=True))
        approve_inventory_doc(self.path,doc,1)
        with self.app.test_request_context('/materials-erp/v2/inventory'),connect(self.path) as db:
            g=stock_grid(db)
        self.assertEqual(g['count'],2)
        self.assertEqual(g['totals']['个']['actual'],Decimal('1.234567'))
        self.assertEqual(g['totals']['米']['actual'],Decimal('2.5'))
        html=self.client.get(f'/materials-erp/v2/inventory?q=P1&warehouse={w}&stock_state=available').get_data(as_text=True)
        self.assertIn('1.234567',html)
        self.assertNotIn('检索原料',html)
        self.assertEqual(self.client.get('/materials-erp/v2/inventory?warehouse=999').status_code,400)
        self.assertEqual(self.client.get('/materials-erp/v2/inventory?stock_state=invalid').status_code,400)
        self.denied.add(('master','view'))
        self.assertNotIn('/master/product/',self.client.get('/materials-erp/v2/inventory').get_data(as_text=True))

    def test_stocktake_whole_document_detail_print_and_approval(self):
        from portal_tools.materials_erp.stocktake_store import create_stocktake
        w=add_master(self.path,'warehouse',code='W',name='仓库',actor_id=1)
        l=add_master(self.path,'location',code='L',name='仓位',warehouse_id=w,actor_id=1)
        doc=create_stocktake(self.path,doc_no='COUNT',lines=[dict(product_id=p,warehouse_id=w,location_id=l,counted='1.234567') for p in (self.p,self.m)],actor_id=1)
        g=self.grid('/materials-erp/v2/inventory?kind=物料清点&q=检索原料','物料清点')
        self.assertEqual(len(g['groups'][0]),2)
        self.assertEqual(g['groups'][0][0]['display_numbers']['difference'],'1.234567')
        self.assertIn('/print/stocktake/',g['groups'][0][0]['print_url'])
        html=self.client.get('/materials-erp/v2/inventory?kind=物料清点').get_data(as_text=True)
        self.assertIn('rowspan="2"',html)
        self.assertIn('实盘数量',html)
        self.assertNotIn('name="task_id"',html)
        result=self.client.post(f'/materials-erp/v2/inventory/stocktake/{doc}/approval',data={'csrf_token':'csrf','action':'审核','revision':'0'})
        self.assertEqual(result.status_code,302)
        self.assertIn('kind=',result.location)
        self.assertIn('1.234567',self.client.get('/materials-erp/v2/inventory').get_data(as_text=True))
        stale=self.client.post(f'/materials-erp/v2/inventory/stocktake/{doc}/approval',data={'csrf_token':'csrf','action':'反审核','revision':'0'})
        self.assertEqual(stale.status_code,400)
