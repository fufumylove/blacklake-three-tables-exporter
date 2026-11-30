import io
import json
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from portal_tools.purchase_contracts.q8_contracts import prepare, workbook, import_source, original_contract
from portal_tools.purchase_contracts.service import Service, Rejected
from portal_tools.purchase_contracts.store import Store


def source():
    return {
        'purchaseorders': [dict(sid=1,cid='tenant',rid='order-1',PurchaseOrderNo='PO-1',
            SupplierNo='S1',SupplierShortName='供应商',PurchasingAgent='采购甲',Exporter='需方',
            PurchaseCurrency='CNY',OrderDate='2026-11-16 00:00:00',SalesOrderNo='SALE-1',
            PurchaseOrderStatus='待确认',TotalOrderAmount='25',TotalQty='10')],
        'purchaseordersline': [dict(sid=1,cid='tenant',rid='line-1',pid='order-1',sort_id=1,
            SalesOrderNo='SALE-1',CHNItemName='杯',ItemNo='0001',OrderQty='10',PurchasePrice='2.5',
            PurchaseAmount='25',Unit='PCS',PromiseDate='2027-03-09 00:00:00',Memo='第一批')],
        'suppliers': [dict(sid=1,cid='tenant',rid='supplier-1',SupplierNo='S1',
            SupplierCorpName='供方公司',Address='供应地址',ClearingWay='按供应商约定结算',
            LegalRepresentative='法人资料',Account='原账号',Bank='原银行')],
        'suppliercontacts': [dict(sid=1,cid='tenant',pid='supplier-1',Name='第一联系人',Phone='123')],
        'salesorders': [dict(sid=1,cid='tenant',SalesOrderNo='SALE-1',CustomerContractNo='CUSTOMER-1')],
        'dic_consigner': [dict(sid=1,cid='tenant',CHNName='需方',CHNAddress='需方地址')],
        'dic_sales': [dict(sid=1,cid='tenant',SalesMan='采购甲',Phone='456')],
    }


class Q8ContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.store.initialize()
        self.admin = dict(id=1,role='admin',account_type='internal',is_active=True,display_name='管理员')
        self.buyer = dict(id=2,role='user',account_type='internal',is_active=True,department_id='purchase',display_name='采购甲')
        self.other = self.buyer | dict(id=3,display_name='采购乙')
        self.service = Service(self.store, lambda: [self.admin,self.buyer,self.other], Path('unused'))
        with self.store.connect(True) as db:
            db.execute('UPDATE settings SET body=?', (json.dumps({'buyers':{'采购甲':2,'采购乙':3}}),))

    def test_template_bindings_and_cached_calculations(self):
        data = source()
        first = data['purchaseordersline'][0]
        data['purchaseordersline'].append(first | dict(sid=2,rid='line-2',sort_id=2,
            SalesOrderNo='SALE-2',OrderQty='4',PromiseDate='2027-04-13'))
        data['salesorders'].append(dict(sid=2,cid='tenant',SalesOrderNo='SALE-2',CustomerContractNo='CUSTOMER-2'))
        records, orphans = prepare(data)
        self.assertEqual(orphans, [])
        body = records[0][-1]
        content = workbook(body, 'cny')
        sheet = load_workbook(io.BytesIO(content)).active
        cached = load_workbook(io.BytesIO(content),data_only=True).active
        self.assertEqual(sheet['A10'].value,'SALE-2')
        self.assertEqual(sheet['E10'].value,'CUSTOMER-2')
        self.assertEqual(sheet['J10'].value,'2027-04-13')
        self.assertEqual(sheet['C26'].value,'按供应商约定结算')
        self.assertEqual(sheet['H43'].value,'第一联系人')
        self.assertEqual(sheet['H47'].value,'')
        self.assertEqual(sheet['H49'].value,'')
        self.assertEqual(sheet['I12'].value,'=SUM(I8:I11)')
        self.assertEqual(cached['I12'].value,35)
        self.assertEqual(cached['I10'].value,10)
        self.assertEqual(sheet['C50'].value,'2026-11-16')
        self.assertIn('$K$51',str(sheet.print_area))
        self.assertIsNone(sheet['B3'].comment)

    def test_contract_layout_preserves_full_names_and_original_records(self):
        import copy
        name = '亚克力四件套高杯（透明）完整产品名称测试'
        for key in ('cny', 'usd'):
            for count in (1, 42, 80):
                data = source()
                first = data['purchaseordersline'][0]
                data['purchaseordersline'] = [first | dict(sid=i+1, CHNItemName=name,
                    ItemNo='43717279（72455883*6A）' if i % 2 == 0 else '0000123(pack)') for i in range(count)]
                body = prepare(data)[0][0][-1]
                original = copy.deepcopy(body)
                book = load_workbook(io.BytesIO(workbook(body, key)), data_only=True)
                sheet = book.active
                self.assertEqual(body, original)
                for i in range(count):
                    self.assertEqual(sheet.cell(9+i, 3).value, name)
                    self.assertEqual(sheet.cell(9+i, 4).value, '43717279' if i % 2 == 0 else '0000123')
                    self.assertTrue(sheet.cell(9+i, 3).alignment.wrap_text)
                    self.assertGreater(sheet.row_dimensions[9+i].height, 25)
                self.assertEqual(sheet.column_dimensions['C'].width, 36)
                self.assertEqual(sheet.cell(48+count, 2).value, '签订日期：')
                self.assertEqual(sheet.cell(49+count, 2).value, '需方盖章：')
                self.assertEqual(sheet.cell(49+count, 7).value, '供方盖章：')
                self.assertGreaterEqual(sheet.row_dimensions[49+count].height, 120)
                book.close()

    def test_routes_render_download_and_enforce_ownership(self):
        from flask import Flask
        from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
        from portal_tools.purchase_contracts.routes import create_blueprint
        from portal_tools.purchase_contracts.shipment_tracking import sync_rows
        root = Path(__file__).resolve().parents[1]
        actor = [self.admin]
        app = Flask(__name__, static_folder=str(root / 'static'))
        app.secret_key = 'test-only'
        app.jinja_loader = ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}), FileSystemLoader(str(root / 'templates'))])
        app.register_blueprint(create_blueprint(self.store, lambda: [self.admin, self.buyer, self.other], lambda: actor[0], Path('unused'), lambda: {}))
        shipment = {'采购合同': 'PO-1', '分配采购员': '采购乙'}
        with self.store.connect(True) as db:
            sync_rows(db, list(shipment), [shipment])
        report = import_source(self.service, self.admin, source(), 'snapshot')
        self.assertEqual(report['matching']['number'], 1)
        ident = self.service.overview(self.admin)['contracts'][0]['id']
        client = app.test_client()
        path = '/purchase-contracts/contracts'
        self.assertIn('PO-1', client.get(path).text)
        self.assertIn('CUSTOMER-1', client.get(path + '/' + ident).text)
        progress_url = path + '/' + ident + '?view=progress'
        self.assertIn('data-contract-progress', client.get(path).text)
        fragment = client.get(progress_url, headers={'X-Contract-View': 'timeline'})
        self.assertIn('无历史记录', fragment.text)
        self.assertIn('财务确认全部结清', fragment.text)
        self.assertNotIn('snapshot', fragment.text)
        self.assertNotIn('<html', fragment.text)
        self.assertIn('返回合同进度', client.get(progress_url).text)
        response = client.get(path + '/' + ident + '/download')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(load_workbook(io.BytesIO(response.data), data_only=True).active['I11'].value, 25)
        self.assertEqual(client.get(path + '/' + ident + '/download?template=../../bad').status_code, 400)
        from unittest.mock import patch
        with patch('portal_tools.purchase_contracts.preview.workbook_pdf', return_value=io.BytesIO(b'%PDF-test')):
            preview = client.get(path + '/' + ident + '/download?view=preview')
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.mimetype, 'application/pdf')
            self.assertTrue(preview.headers['Content-Disposition'].startswith('inline;'))
        actor[0] = self.buyer
        self.assertIn('PO-1', client.get(path).text)
        self.assertEqual(client.get(progress_url).status_code, 200)
        actor[0] = self.other
        self.assertNotIn('PO-1', client.get(path).text)
        self.assertEqual(client.get(progress_url).status_code, 403)
        self.assertEqual(client.get(path + '/' + ident).status_code, 403)
        self.assertEqual(client.get(path + '/' + ident + '/download').status_code, 403)
        self.assertEqual(client.get(path + '/' + ident + '/download?view=preview').status_code, 403)

    def test_usd_keeps_supplied_terms(self):
        body = prepare(source())[0][0][-1]
        sheet = load_workbook(io.BytesIO(workbook(body,'usd'))).active
        self.assertIn('费用由需方承担',sheet['B19'].value)
        self.assertEqual(sheet['B27'].value,'供方逾期交货的，造成的相应损失由供方承担。')
        self.assertIsNone(sheet['J11'].value)
        self.assertEqual(sheet['E11'].value,'贰拾伍元整')

    def test_duplicate_identity_permissions_and_idempotency(self):
        data = source()
        data['purchaseorders'].append(data['purchaseorders'][0] | dict(sid=2,rid='order-2',PurchasingAgent='采购乙'))
        result = import_source(self.service,self.admin,data,'2026-11-16T14:27:31+08:00')
        self.assertEqual(result['contracts'],2)
        self.assertTrue(import_source(self.service,self.admin,data,'same')['duplicate'])
        self.assertEqual(self.service.overview(self.admin)['contract_count'],2)
        mine = self.service.overview(self.buyer)
        self.assertEqual(mine['contract_count'],1)
        ident = mine['contracts'][0]['id']
        self.assertEqual(self.service.detail(self.buyer,ident)['number'],'PO-1')
        with self.assertRaises(Rejected): self.service.detail(self.other,ident)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM contracts').fetchone()[0],2)
        data['purchaseorders'][0]['TotalQty']='99'
        with self.assertRaises(Rejected): import_source(self.service,self.admin,data,'later')
        self.assertEqual(original_contract(self.service,self.buyer,ident)[1]['order']['TotalQty'],'10')

    def test_orphans_empty_unknown_currency_and_cross_tenant(self):
        data=source()
        data['purchaseorders'][0]['PurchaseCurrency']=''
        data['purchaseordersline'][0]['cid']='another'
        data['suppliers'][0]['cid']='another'
        records, orphans=prepare(data)
        self.assertEqual(len(orphans),1)
        body=records[0][-1]
        self.assertEqual(body['template'],'')
        self.assertEqual(body['cells']['B4'],'')
        self.assertEqual(body['rows'],[])
        with self.assertRaises(Rejected): workbook(body,'')
        self.assertEqual(load_workbook(io.BytesIO(workbook(body,'cny')),data_only=True).active['I11'].value,0)

    def test_paging_search_and_remapped_buyer(self):
        data=source()
        original=data['purchaseorders'][0]
        data['purchaseorders']=[original | dict(sid=i,rid=f'order-{i}',PurchaseOrderNo=f'PO-{i}') for i in range(1,103)]
        import_source(self.service,self.admin,data,'snapshot')
        self.assertEqual(len(self.service.overview(self.admin,page=1)['contracts']),100)
        self.assertEqual(len(self.service.overview(self.admin,page=2)['contracts']),2)
        self.assertEqual(self.service.overview(self.buyer,query='PO-102')['contract_count'],1)
        with self.store.connect(True) as db: db.execute('UPDATE settings SET body=?', ('{"buyers":{}}',))
        self.assertEqual(self.service.overview(self.buyer)['contract_count'],0)

    def test_existing_shipment_and_plan_links_survive_refresh(self):
        from portal_tools.purchase_contracts.shipment_tracking import sync_rows, overview as shipments, set_status
        row = {'采购合同':'PO-1','销售合同':'SALE-1','产品编号':'0001','厂商编号':'S1','分配采购员':'采购乙','合同数量':'10'}
        with self.store.connect(True) as db:
            sync_rows(db, list(row), [row])
            db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?,?)', ('p','fp',json.dumps([row]),'采购乙','供应商',1,'baseline',''))
        result = import_source(self.service,self.admin,source(),'snapshot')
        self.assertEqual(result['matching']['number'],1)
        self.assertEqual(result['matching']['plans'],1)
        linked = shipments(self.service,self.other)['rows'][0]
        self.assertIsNone(linked['contract_link'])
        ident = shipments(self.service,self.admin)['rows'][0]['contract_link']['contract_id']
        self.assertEqual(self.service.detail(self.buyer,ident)['linked_shipments'][0]['id'],linked['id'])
        set_status(self.service,self.other,linked['id'],'yes',linked['revision'])
        with self.store.connect(True) as db:
            sync_rows(db,list(row),[row | {'合同数量':'12'}])
            self.assertEqual(db.execute('SELECT contract_id FROM plans').fetchone()[0],ident)
            db.execute("UPDATE plans SET task='changed' WHERE key='p'")
        self.assertEqual(self.service.detail(self.buyer,ident)['linked_shipments'][0]['shipped'],'yes')
        mine = self.service.overview(self.other)
        self.assertEqual(mine['contract_count'],0)
        self.assertFalse(mine['plans'][0]['can_open_contract'])
        # A blank contract number can use a unique sales/item/supplier match.
        with self.store.connect(True) as db: sync_rows(db,list(row),[row | {'采购合同':''}])
        self.assertEqual(shipments(self.service,self.admin)['rows'][0]['contract_link']['method'],'fields')
        self.assertIsNone(shipments(self.service,self.other)['rows'][0]['contract_link'])



if __name__ == '__main__': unittest.main()
