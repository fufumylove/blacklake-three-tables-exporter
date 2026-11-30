import copy
from pathlib import Path
import tempfile
import unittest
from flask import Flask
from portal_tools.materials_erp.q8_sync import sync, initialize, fingerprint
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.q8_web import register_q8_sync


def fixture():
    return {'salesorders':[dict(rid='s1',SalesOrderNo='SO1',OrderDate='2026-11-12',SalesOrderStatus='待确认',CustomerNo='C1',CustomerShortName='客户',CustomerContractNo='PO1',Currency='USD',Remark='')],
            'salesordersline':[dict(rid='sl1',pid='s1',sort_id=1,ItemNo='P1',CHNItemName='商品',Unit='PCS',OrderQty=10,SalesPrice='1.20',DeliveryDate='2026-12-01')],
            'purchaseorders':[dict(rid='p1',PurchaseOrderNo='PO1',OrderDate='2026-11-12',PurchaseOrderStatus='待确认',SupplierNo='G1',SupplierShortName='供方',Currency='USD',PurchaseCurrency='CNY',Remark='')],
            'purchaseordersline':[dict(rid='pl1',pid='p1',sort_id=1,ItemNo='P1',CHNItemName='商品',Unit='PCS',OrderQty=10,PurchasePrice='3.20',DeliveryDate='2026-12-01')]}


class Q8SyncTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'erp.db';self.data=fixture()

    def test_idempotent_draft_import_uses_purchase_currency_no_stock(self):
        first=sync(self.path,self.data,'one');self.assertEqual(first['sales_created'],1)
        self.assertEqual(sync(self.path,self.data,'one'),first)
        second=sync(self.path,self.data,'two');self.assertEqual(second['purchase_unchanged'],1)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT status,currency FROM erp_purchase_orders_v2').fetchone()[:],('未审核','CNY'))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_stock_movements_v2').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sales_orders_v2').fetchone()[0],1)

    def test_source_change_updates_only_managed_draft(self):
        sync(self.path,self.data,'one');self.data['salesordersline'][0]['OrderQty']=12
        result=sync(self.path,self.data,'two');self.assertEqual(result['sales_updated'],1)
        with connect(self.path) as db:self.assertEqual(db.execute('SELECT quantity FROM sales_order_lines_v2').fetchone()[0],'12')

    def test_first_link_preserves_erp_purchaser_and_tax(self):
        sync(self.path,self.data,'one')
        with connect(self.path) as db:
            db.execute("DELETE FROM erp_q8_links WHERE kind='sales'")
            db.execute("UPDATE sales_order_lines_v2 SET purchaser='原采购员',tax_rate='13'")
        self.data['salesordersline'][0]['OrderQty']=12
        self.assertEqual(sync(self.path,self.data,'two')['sales_updated'],1)
        with connect(self.path) as db:self.assertEqual(db.execute('SELECT purchaser,tax_rate,quantity FROM sales_order_lines_v2').fetchone()[:],('原采购员','13','12'))

    def test_approved_and_manual_edits_remain_unchanged(self):
        sync(self.path,self.data,'one')
        with connect(self.path) as db:
            db.execute("UPDATE sales_orders_v2 SET status='已审核'")
            db.execute("UPDATE erp_purchase_orders_v2 SET supplier='人工修改'")
            before=[fingerprint(db,k,1) for k in ('sales','purchase')]
        self.data['salesordersline'][0]['OrderQty']=12;self.data['purchaseordersline'][0]['OrderQty']=15
        result=sync(self.path,self.data,'two');self.assertEqual(result['sales_review'],1);self.assertEqual(result['purchase_review'],1)
        with connect(self.path) as db:self.assertEqual(before,[fingerprint(db,k,1) for k in ('sales','purchase')])

    def test_execution_protects_draft(self):
        sync(self.path,self.data,'one')
        with connect(self.path) as db:
            db.execute("INSERT INTO erp_warehouses_v2(id,code,name) VALUES(1,'W','仓库')")
            db.execute("INSERT INTO erp_locations_v2(id,warehouse_id,code,name) VALUES(1,1,'L','仓位')")
            db.execute("INSERT INTO erp_inventory_docs_v2(id,doc_no,kind,created_by) VALUES(1,'OUT','销售出库',1)")
            db.execute("INSERT INTO erp_inventory_lines_v2(doc_id,product_id,warehouse_id,location_id,quantity,sales_line_id) VALUES(1,1,1,1,'1',1)")
        self.data['salesordersline'][0]['OrderQty']=12
        self.assertEqual(sync(self.path,self.data,'two')['sales_review'],1)
        with connect(self.path) as db:self.assertEqual(db.execute('SELECT quantity FROM sales_order_lines_v2 WHERE id=1').fetchone()[0],'10')

    def test_invalid_line_rolls_back_entire_order_and_new_masters(self):
        line=copy.deepcopy(self.data['purchaseordersline'][0]);line.update(rid='pl2',ItemNo='P2',Unit='KG')
        self.data['purchaseordersline'].append(line)
        initialize(self.path)
        with connect(self.path) as db:db.execute("INSERT INTO erp_products_v2(code,name,unit) VALUES('P2','已有商品','PCS')")
        self.assertEqual(sync(self.path,self.data,'one')['purchase_review'],1)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM erp_basic_records_v2 WHERE kind='supplier'").fetchone()[0],0)

    def test_duplicate_and_removed_source_never_delete_erp(self):
        sync(self.path,self.data,'one')
        other=copy.deepcopy(self.data['purchaseorders'][0]);other['rid']='p2';self.data['purchaseorders'].append(other)
        self.data['purchaseorders'][0]['Remark']='变更';self.data['salesorders']=[]
        result=sync(self.path,self.data,'two');self.assertEqual(result['purchase_review'],2);self.assertEqual(result['sales_review'],1)
        with connect(self.path) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM sales_orders_v2').fetchone()[0],1)

    def test_review_page_permissions_and_escaping(self):
        self.data['salesorders'][0]['SalesOrderNo']='<script>bad</script>'
        self.data['salesordersline'][0]['OrderQty']=-1
        sync(self.path,self.data,'one')
        app=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'));app.secret_key='test'
        allowed={'sales'}
        register_q8_sync(app,db_path=lambda:self.path,require_access=lambda *_:None,current_user_id=lambda:1,can_action=lambda kind,action:kind in allowed)
        for endpoint in ['materials_erp_v2_workspace','materials_erp_sales_v2','materials_erp_v2_purchase','materials_erp_v2_production','materials_erp_v2_inventory','materials_erp_v2_master','materials_erp_v2_settings']:
            app.add_url_rule('/stub/'+endpoint,endpoint,lambda:'')
        client=app.test_client()
        self.assertEqual(client.get('/materials-erp/v2/q8-sync?kind=purchase').status_code,403)
        response=client.get('/materials-erp/v2/q8-sync');self.assertEqual(response.status_code,200)
        self.assertIn('&lt;script&gt;bad&lt;/script&gt;',response.text);self.assertNotIn('<script>bad</script>',response.text)
        self.assertEqual(client.post('/materials-erp/v2/q8-sync').status_code,405)


if __name__=='__main__':unittest.main()
