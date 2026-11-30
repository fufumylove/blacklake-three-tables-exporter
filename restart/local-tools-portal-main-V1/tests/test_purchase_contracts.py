from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from lxml import etree as ET
from openpyxl import Workbook, load_workbook
from pypdf import PdfWriter

from portal_tools.dingtalk.notifier import DingTalkBotConfig
from portal_tools.purchase_contracts.integrations import Integrations
from portal_tools.purchase_contracts.routes import create_blueprint
from portal_tools.purchase_contracts.service import Rejected, Service
from portal_tools.purchase_contracts.store import Store
from portal_tools.purchase_contracts.workbooks import CONTACT_FIELDS, REQUIRED_CONTACT, HEADERS, NS, contract_bytes, encode, money_upper

ROOT=Path(__file__).resolve().parents[1]
TEMPLATE=ROOT/'portal_tools/purchase_contracts/contract_template.xlsx'


def workbook(rows):
    wb=Workbook(); ws=wb.active; ws.append(HEADERS)
    for r in rows: ws.append([r.get(h,'') for h in HEADERS])
    stream=io.BytesIO(); wb.save(stream); return stream.getvalue()


def plan(**changes):
    return {'销售合同':'OG26001','客户合同':'PO001','中文品名':'杯子','产品编号':'00123（456*6A）','合同数量':'10',
        '计量单位':'PCS','分配采购员':'采购甲','采购币种':'CNY','采购单价':'2.5','采购总价':'25',
        '厂商编号':'S01','厂商简称':'甲厂','交货日期':'2026-12-01','采购合同':''}|changes


class PurchaseContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)); self.store.initialize()
        def user(i,name,role='user',department='purchase'):
            return {'id':i,'username':f'user{i}','display_name':name,'role':role,'department_id':department,'account_type':'internal','is_active':True}
        self.admin=user(1,'管理员','admin'); self.uploader=user(2,'上传员'); self.buyer=user(3,'采购甲')
        self.first=user(4,'许恒亮'); self.second=user(5,'严正'); self.other=user(6,'采购乙')
        self.third=user(7,'张颖春',department='sales'); self.finance=user(8,'李珊珊',department='finance')
        self.users=[self.third,self.finance,self.admin,self.uploader,self.buyer,self.first,self.second,self.other]
        self.service=Service(self.store,lambda:self.users,TEMPLATE)
        self.service.configure(self.admin,{'uploader_id':2,'reviewer1_id':4,'reviewer2_id':5,'reviewer3_id':7,'finance_id':8,'emails':{str(i):f'person{i}@example.com' for i in (3,4,5,6,7)},'buyers':{'采购甲':3,'采购乙':6}})
        self.contact={k:'已填写' for k in CONTACT_FIELDS}|{'short':'甲厂','full':'甲方供应有限公司','supplier_email':'supplier@example.com',
            'merchandiser_email':'merch@example.com','buyer_email':'buyer@example.com','cc':'','supplier_signed_date':'2026-11-13'}
        self.service.save_contacts(self.buyer,[self.contact])

    def generate(self,rows=None):
        rows=rows or [plan()]
        self.service.import_plan(self.uploader,workbook(rows))
        with self.store.connect() as db: keys=[r[0] for r in db.execute('SELECT key FROM plans')]
        self.service.historical(self.buyer,keys)
        return self.service.generate(self.buyer,{'supplier':'甲厂','number':'ALX-TEST-1','signed_date':'2026-11-13'})

    def command(self,actor,ident,action,**kwargs):
        c=self.service.detail(actor,ident)
        return self.service.transition(actor,ident,{'revision':c['revision'],'action':action}|kwargs)

    def approve(self,ident):
        self.command(self.buyer,ident,'submit',confirmed=True)
        self.command(self.first,ident,'approve')
        self.command(self.second,ident,'approve')

    def test_delete_release_restore_preserves_files_and_new_contract(self):
        ident=self.generate(); original=self.service.detail(self.buyer,ident)
        file=self.store.root/'files'/original['body']['file_id']; content=file.read_bytes()
        with self.assertRaises(Rejected): self.command(self.buyer,ident,'delete')
        self.assertEqual(self.command(self.buyer,ident,'delete',confirmed=True),'cancelled')
        overview=self.service.overview(self.buyer)
        self.assertEqual(overview['contract_count'],0);self.assertEqual(overview['deleted_count'],1)
        self.assertEqual(overview['personal_contracts'],[])
        self.assertEqual(overview['plans'][0]['contract_id'],'')
        self.assertEqual(overview['plans'][0]['task'],'pending')
        self.assertEqual(file.read_bytes(),content)
        for action in ('delete','submit','regenerate','cancel','approve'):
            with self.assertRaises(Rejected):self.command(self.buyer,ident,action,confirmed=True,note='test')
        with self.assertRaises(Rejected):self.service.generate(self.buyer,{'supplier':'甲厂','number':original['number']})
        new=self.service.generate(self.buyer,{'supplier':'甲厂','number':'ALX-TEST-2'})
        with self.assertRaises(Rejected):self.command(self.admin,ident,'restore')
        self.command(self.buyer,ident,'restore')
        restored=self.service.detail(self.buyer,ident)
        self.assertEqual(restored['state'],'cancelled');self.assertNotIn('deleted_at',restored['body'])
        self.assertEqual(len(restored['versions']),1)
        self.assertEqual(file.read_bytes(),content)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT contract_id FROM plans').fetchone()[0],new)
        # Deleting an old cancelled record never detaches its replacement contract.
        self.command(self.buyer,ident,'delete',confirmed=True)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT contract_id FROM plans').fetchone()[0],new)
        self.assertEqual([c['id'] for c in self.service.overview(self.buyer)['personal_contracts']],[new])

    def test_delete_permissions_states_and_stale_revision(self):
        ident=self.generate();original=self.service.detail(self.buyer,ident)
        for actor in (self.admin,self.first,self.other):
            with self.assertRaises(Rejected):self.command(actor,ident,'delete',confirmed=True)
        self.command(self.buyer,ident,'submit',confirmed=True)
        with self.assertRaises(Rejected):self.command(self.buyer,ident,'delete',confirmed=True)
        self.command(self.first,ident,'reject',note='修改')
        with self.assertRaises(Rejected):self.service.transition(self.buyer,ident,{'revision':original['revision'],'action':'delete','confirmed':True})
        self.command(self.buyer,ident,'delete',confirmed=True)
        self.command(self.buyer,ident,'restore')
        for state in ('review2','stamp_pending','mail_pending','sending','mail_unknown','mail_failed','waiting_return','return_review','complete'):
            with self.store.connect(True) as db:db.execute('UPDATE contracts SET state=? WHERE id=?',(state,ident))
            with self.assertRaises(Rejected):self.command(self.buyer,ident,'delete',confirmed=True)
        with self.store.connect(True) as db:
            db.execute("UPDATE contracts SET state='cancelled' WHERE id=?",(ident,))
            db.execute('INSERT INTO mail_jobs VALUES(?,?,?,?,?)',(ident,1,'sent','<test@example.com>','{}'))
        with self.assertRaises(Rejected):self.command(self.buyer,ident,'delete',confirmed=True)

    def test_delete_routes_csrf_lists_and_restore(self):
        actor=[self.buyer];app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        ident=self.generate();client=app.test_client();path='/purchase-contracts/contracts/'+ident
        self.assertIn('#delete-contract',client.get('/purchase-contracts/contracts').text)
        self.assertIn('确认删除此合同',client.get(path).text)
        data={'action':'delete','confirmed':'yes','revision':self.service.detail(self.buyer,ident)['revision']}
        self.assertEqual(client.post(path+'/action',data=data).status_code,403)
        with client.session_transaction() as session:data['csrf_token']=session['purchase_contracts_csrf']
        response=client.post(path+'/action',data=data)
        self.assertTrue(response.location.endswith('/contracts?deleted=1'))
        self.assertNotIn('ALX-TEST-1',client.get('/purchase-contracts/contracts').text)
        self.assertIn('ALX-TEST-1',client.get('/purchase-contracts/contracts?deleted=1').text)
        self.assertNotIn('ALX-TEST-1',client.get('/purchase-contracts').text)
        self.assertIn('恢复合同记录',client.get(path).text)
        self.assertNotIn('value="submit"',client.get(path).text)
        actor[0]=self.other
        self.assertNotIn('ALX-TEST-1',client.get('/purchase-contracts/contracts?deleted=1').text)
        actor[0]=self.buyer
        data.update(action='restore',revision=self.service.detail(self.buyer,ident)['revision'])
        self.assertEqual(client.post(path+'/action',data=data).status_code,302)
        self.assertIn('ALX-TEST-1',client.get('/purchase-contracts/contracts').text)
        self.assertNotIn('ALX-TEST-1',client.get('/purchase-contracts/contracts?deleted=1').text)

    def test_minimal_contact_and_today_date(self):
        minimal = {key:self.contact[key] for key in REQUIRED_CONTACT}
        with patch('portal_tools.purchase_contracts.service.now', return_value='2026-11-14T00:01:00+08:00'):
            self.service.save_contacts(self.buyer,[minimal])
            ident=self.generate()
        c=self.service.detail(self.buyer,ident)
        self.assertEqual(c['body']['contact']['supplier_signed_date'],'2026-11-14')
        self.assertEqual(c['body']['contact']['supplier_email'],'')
        with self.store.connect() as db:
            file_id=c['body']['file_id']
        wb=load_workbook(io.BytesIO((self.store.root/'files'/file_id).read_bytes()),data_only=True)
        self.assertEqual(wb.active['H48'].value,'2026-11-14')
        self.assertIn(wb.active['H40'].value, (None, ''))
        wb.close()
        with self.assertRaises(Rejected): self.approve(ident)
        for key in REQUIRED_CONTACT:
            with self.assertRaises(Rejected):self.service.save_contacts(self.buyer,[minimal|{key:''}])

    def test_cancel_historical_pending_and_readd(self):
        self.service.import_plan(self.uploader,workbook([plan()]))
        key=self.service.overview(self.buyer,historical=True)['plans'][0]['key']
        self.service.historical(self.buyer,[key])
        self.assertTrue(self.service.overview(self.buyer)['plans'][0]['can_cancel_historical'])
        with self.assertRaises(Rejected):self.service.cancel_historical(self.other,[key])
        with self.assertRaises(Rejected):self.service.cancel_historical(self.buyer,[key,'invalid'])
        self.assertEqual(self.service.overview(self.buyer)['total'],1)
        self.service.cancel_historical(self.buyer,[key])
        self.assertEqual(self.service.overview(self.buyer)['total'],0)
        self.assertEqual(self.service.overview(self.buyer,historical=True)['total'],1)
        self.service.historical(self.buyer,[key])
        self.service.generate(self.buyer,{'supplier':'甲厂','number':'TEST'})
        with self.assertRaises(Rejected):self.service.cancel_historical(self.buyer,[key])

    def test_admin_assigns_history_to_original_buyers_atomically(self):
        self.service.import_plan(self.uploader,workbook([plan(),plan(**{'分配采购员':'采购乙'}),
            plan(**{'分配采购员':'未关联采购员'})]))
        history=self.service.overview(self.admin,historical=True)
        self.assertEqual(history['total'],3)
        by_buyer={p['buyer']:p for p in history['plans']}
        self.assertTrue(by_buyer['未关联采购员']['historical_blocked'])
        self.assertEqual(self.service.overview(self.admin,historical=True,query='采购乙')['total'],1)
        self.assertEqual(self.service.overview(self.buyer,historical=True)['total'],1)
        keys=[by_buyer[name]['key'] for name in ('采购甲','采购乙')]
        with self.assertRaises(Rejected):self.service.historical(self.buyer,[keys[1]])
        with self.assertRaises(Rejected):self.service.historical(self.admin,keys+[by_buyer['未关联采购员']['key']])
        self.assertEqual(self.service.overview(self.buyer)['total'],0)
        self.other['is_active']=False
        with self.assertRaises(Rejected):self.service.historical(self.admin,keys)
        self.other['is_active']=True
        self.service.historical(self.admin,keys+[keys[0]])
        self.assertEqual(self.service.overview(self.admin)['total'],0)
        self.assertEqual(self.service.overview(self.buyer)['plans'][0]['buyer'],'采购甲')
        self.assertEqual(self.service.overview(self.other)['plans'][0]['buyer'],'采购乙')
        with self.assertRaises(Rejected):self.service.historical(self.admin,keys)
        with self.store.connect() as db:
            events=list(db.execute("SELECT actor,body FROM events WHERE kind='历史计划补办'"))
            self.assertEqual(len(events),2)
            self.assertEqual({e['actor'] for e in events},{self.admin['id']})
            self.assertEqual({tuple(json.loads(e['body'])['targets']) for e in events},{(3,),(6,)})
            self.assertTrue(all(len(json.loads(e['body'])['keys'])==1 for e in events))
        self.service.cancel_historical(self.other,[keys[1]])
        self.assertEqual(self.service.overview(self.other)['total'],0)

    def test_admin_history_page_assigns_to_buyer_home(self):
        self.service.import_plan(self.uploader,workbook([plan(),plan(**{'分配采购员':'采购乙','产品编号':'OTHER-KEY'})]))
        actor=[self.admin];app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client()
        page=client.get('/purchase-contracts?historical=1').text
        self.assertIn('全部历史基线 · 管理员补办',page)
        self.assertIn('OTHER-KEY',page)
        key=self.service.overview(self.other,historical=True)['plans'][0]['key']
        self.assertEqual(client.post('/purchase-contracts/historical',data={'key':key}).status_code,403)
        with client.session_transaction() as session:token=session['purchase_contracts_csrf']
        response=client.post('/purchase-contracts/historical',data={'key':key,'csrf_token':token})
        self.assertTrue(response.location.endswith('?historical=1'))
        actor[0]=self.other
        self.assertIn('OTHER-KEY',client.get('/purchase-contracts').text)
        actor[0]=self.buyer
        self.assertNotIn('OTHER-KEY',client.get('/purchase-contracts').text)

    def test_admin_all_contract_progress_and_pagination(self):
        self.service.import_plan(self.uploader,workbook([plan(),plan(**{'分配采购员':'采购乙','产品编号':'OTHER'})]))
        self.service.historical(self.admin,[p['key'] for p in self.service.overview(self.admin,historical=True)['plans']])
        first=self.service.generate(self.buyer,{'supplier':'甲厂','number':'BUYER-A'})
        second=self.service.generate(self.other,{'supplier':'甲厂','number':'BUYER-B'})
        self.assertEqual(self.service.overview(self.admin)['contract_count'],2)
        self.assertEqual(self.service.overview(self.buyer)['contract_count'],1)
        self.assertEqual(self.service.detail(self.admin,second)['owner'],self.other['id'])
        with self.store.connect(True) as db:
            row=dict(db.execute('SELECT * FROM contracts WHERE id=?',(first,)).fetchone())
            for i in range(300):
                clone=row|{'id':f'pagination-{i}','number':f'PAGE-{i}'}
                db.execute('INSERT INTO contracts('+','.join(clone)+') VALUES('+','.join('?' for _ in clone)+')',tuple(clone.values()))
        all_ids=[]
        for page in range(1,5):
            result=self.service.overview(self.admin,page=page)
            self.assertEqual(result['contract_count'],302)
            all_ids.extend(c['id'] for c in result['contracts'])
        self.assertEqual(len(set(all_ids)),302)
        self.assertIn(second,all_ids)
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:self.admin,TEMPLATE,lambda:{}))
        page=app.test_client().get('/purchase-contracts/contracts?stage=review&page=13').text
        self.assertIn('共 302 份',page)
        self.assertIn('BUYER-B',page)
        self.assertIn('上一页',page)
        self.assertIn('按合同阶段筛选',page)
        self.assertIn('下一步：',page)

    def test_workspace_stage_filters_before_pagination_and_preserves_scope(self):
        ident = self.generate()
        with self.store.connect(True) as db:
            original = dict(db.execute('SELECT * FROM contracts WHERE id=?', (ident,)).fetchone())
            for i in range(55):
                item = original | {'id': f'board-{i}', 'number': f'BOARD-{i}',
                    'state': 'waiting_return' if i < 30 else 'review1'}
                db.execute('INSERT INTO contracts('+','.join(item)+') VALUES('+','.join('?' for _ in item)+')', tuple(item.values()))
            other = original | {'id': 'private-board', 'number': 'PRIVATE-BOARD', 'owner': self.other['id']}
            db.execute('INSERT INTO contracts('+','.join(other)+') VALUES('+','.join('?' for _ in other)+')', tuple(other.values()))
        first = self.service.overview(self.buyer, stage='return')['board']
        second = self.service.overview(self.buyer, stage='return', page=2)['board']
        self.assertEqual(first['total'], 30)
        self.assertEqual(len(first['rows']), 24)
        self.assertEqual(len(second['rows']), 6)
        self.assertEqual(len({c['id'] for c in first['rows']+second['rows']}), 30)
        self.assertTrue(all(c['state']=='waiting_return' for c in first['rows']+second['rows']))
        review = self.service.overview(self.buyer, stage='review')['board']
        self.assertEqual(review['total'], 26)
        self.assertNotIn('PRIVATE-BOARD', str(review))
        self.assertEqual(self.service.overview(self.buyer, query='BOARD-0', stage='return')['board']['total'], 1)
        self.assertEqual(self.service.overview(self.buyer, stage='payment')['board']['total'], 0)
        self.assertEqual(self.service.overview(self.buyer, stage='return', page=999)['board']['page'], 2)

    def test_workspace_detail_keeps_preview_and_role_actions(self):
        ident = self.generate()
        self.command(self.buyer, ident, 'submit', confirmed=True)
        actor = [self.first]
        app = Flask(__name__, static_folder=str(ROOT/'static')); app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client(); path='/purchase-contracts/contracts/'+ident
        html=client.get(path).text
        self.assertIn('name="pc-document-frame"', html)
        self.assertIn('target="pc-document-frame"', html)
        self.assertIn('value="approve"', html)
        self.assertIn('name="csrf_token"', html)
        self.assertIn('严正或张颖春终审', html)
        actor[0]=self.buyer
        self.assertNotIn('value="approve"', client.get(path).text)
        actor[0]=self.other
        self.assertEqual(client.get(path).status_code, 403)

    def test_cancel_rejects_incremental_and_changed_plans(self):
        self.service.import_plan(self.uploader,workbook([plan()]))
        key=self.service.overview(self.buyer,historical=True)['plans'][0]['key']
        self.service.historical(self.buyer,[key])
        self.service.import_plan(self.uploader,workbook([plan(**{'合同数量':'11','采购总价':'27.5'}),plan(**{'产品编号':'NEW'})]))
        for row in self.service.overview(self.buyer)['plans']:
            self.assertFalse(row['can_cancel_historical'])
            with self.assertRaises(Rejected):self.service.cancel_historical(self.buyer,[row['key']])

    def test_baseline_incremental_duplicate_revert_and_ownership(self):
        a=workbook([plan(),plan(),plan(**{'分配采购员':'采购乙'})])
        first=self.service.import_plan(self.uploader,a)
        self.assertTrue(first['baseline']); self.assertEqual(first['rows'],3)
        self.assertEqual(self.service.overview(self.buyer)['total'],0)
        self.assertTrue(self.service.import_plan(self.uploader,a)['duplicate'])
        b=workbook([plan(),plan(**{'合同数量':'20','采购总价':'50'}),plan(**{'分配采购员':'采购乙'})])
        second=self.service.import_plan(self.uploader,b)
        self.assertEqual(second['changed'],1)
        mine=self.service.overview(self.buyer)['plans']; self.assertEqual(len(mine),1); self.assertEqual(len(mine[0]['body']),2)
        self.assertEqual(self.service.overview(self.other)['total'],0)
        self.assertEqual(self.service.import_plan(self.uploader,a)['changed'],1)
        with self.assertRaises(Rejected):self.service.import_plan(self.admin,a)

    def test_end_to_end_approval_guards_and_snapshot(self):
        ident=self.generate()
        self.assertEqual(self.service.detail(self.buyer,ident)['state'],'review')
        with self.assertRaises(Rejected):self.command(self.second,ident,'approve')
        with self.assertRaises(Rejected):self.command(self.other,ident,'submit',confirmed=True)
        self.command(self.buyer,ident,'submit',confirmed=True)
        with self.assertRaises(Rejected):self.command(self.admin,ident,'approve')
        self.command(self.first,ident,'approve')
        self.command(self.second,ident,'approve')
        self.assertEqual(self.service.detail(self.buyer,ident)['state'],'stamp_pending')
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0],0)
        self.service.import_plan(self.uploader,workbook([plan(**{'合同数量':'12','采购总价':'30'})]))
        c=self.service.detail(self.buyer,ident)
        self.assertTrue(c['body']['plan_changed']); self.assertEqual(c['body']['rows'][0]['合同数量'],'10')
        self.command(self.buyer,ident,'regenerate')
        c=self.service.detail(self.buyer,ident)
        self.assertEqual(c['body']['rows'][0]['合同数量'],'12'); self.assertEqual(len(c['versions']),2)

    def test_reject_requires_reason_and_restarts_first_stage(self):
        ident=self.generate(); self.command(self.buyer,ident,'submit',confirmed=True); self.command(self.first,ident,'approve')
        with self.assertRaises(Rejected):self.command(self.second,ident,'reject')
        self.command(self.second,ident,'reject',note='修改日期')
        self.command(self.buyer,ident,'regenerate'); self.command(self.buyer,ident,'submit',confirmed=True)
        self.assertEqual(self.service.detail(self.buyer,ident)['state'],'review1')

    def test_missing_contact_currency_and_difference_gate(self):
        self.contact['full']=''
        with self.assertRaisesRegex(Rejected,'供应商全称'):self.service.save_contacts(self.buyer,[self.contact])
        with self.store.connect(True) as db:
            db.execute('UPDATE contacts SET body=?', (encode(self.contact),))
        with self.assertRaisesRegex(Rejected,'供应商全称'):self.generate()
        self.contact['full']='甲方供应有限公司'; self.service.save_contacts(self.buyer,[self.contact])
        ident=self.service.generate(self.buyer,{'supplier':'甲厂','number':'ALX-TEST-1','signed_date':'2026-11-13'})
        self.service.import_plan(self.uploader,workbook([plan(**{'采购总价':'24'})]))
        self.command(self.buyer,ident,'regenerate')
        with self.assertRaisesRegex(Rejected,'差异'):self.command(self.buyer,ident,'submit',confirmed=True)
        self.command(self.buyer,ident,'submit',confirmed=True,note='采购确认折让 1 元')
        with self.assertRaisesRegex(ValueError,'人民币'):contract_bytes(TEMPLATE,[plan(**{'采购币种':'USD'})],self.contact,'采购甲','T','2026-11-13')

    def test_template_preserves_boilerplate_styles_and_expands_rows(self):
        for count in (1,42,80):
            rows=[plan(**{'合同备注':'采购内部备注，不应进入合同'}) for _ in range(count)]
            content=contract_bytes(TEMPLATE,rows,self.contact,'采购甲','ALX1','2026-11-13')
            wb=load_workbook(io.BytesIO(content),data_only=True); ws=wb.active; delta=count-43
            self.assertTrue(all(ws.cell(i+9,12).value in (None,'') for i in range(count)))
            self.assertEqual(rows[0]['合同备注'],'采购内部备注，不应进入合同')
            self.assertEqual(ws['B4'].value,'甲方供应有限公司'); self.assertEqual(ws.cell(84+delta,3).value,'采购甲')
            self.assertEqual(ws.cell(52+delta,9).value,count*25)
            self.assertEqual(ws.cell(9+count,1).value,'金额总计')
            self.assertEqual(ws.max_row,48+count)
            from portal_tools.purchase_contracts.layout import compact_contract
            again=load_workbook(io.BytesIO(compact_contract(content)),data_only=True)
            self.assertEqual(str(again.active.print_area),str(ws.print_area))
            self.assertEqual(ws['D9'].value,'00123')
            self.assertEqual(ws.cell(91+delta,2).value,'需方盖章：')
            self.assertEqual(ws.cell(91+delta,7).value,'供方盖章：')
            self.assertGreaterEqual(ws.row_dimensions[91+delta].height,120)
            self.assertEqual(ws.page_setup.fitToWidth,1)
            self.assertEqual(ws.page_setup.fitToHeight,0)
            self.assertIn(f'$A${80+delta}:$L${91+delta}',str(ws.print_area))
            again.close()
            seed=load_workbook(TEMPLATE,data_only=True)
            for row in range(53,78):
                for col in range(1,13):self.assertEqual(ws.cell(row+delta,col).value,seed.active.cell(row,col).value)
            wb.close();seed.close()
            with zipfile.ZipFile(TEMPLATE) as src,zipfile.ZipFile(io.BytesIO(content)) as out:
                before=ET.fromstring(src.read('xl/styles.xml'));after=ET.fromstring(out.read('xl/styles.xml'))
                self.assertEqual(ET.tostring(before.find('m:fonts',NS)),ET.tostring(after.find('m:fonts',NS)))
                self.assertEqual(ET.tostring(before.find('m:borders',NS)),ET.tostring(after.find('m:borders',NS)))
                for name in src.namelist():
                    if name.startswith('xl/media/'):self.assertEqual(src.read(name),out.read(name))
        self.assertEqual(money_upper('451346.4'),'肆拾伍万壹仟叁佰肆拾陆元肆角')
        self.assertEqual(money_upper('10001.01'),'壹万零壹元零壹分')

    def test_stale_revision_and_duplicate_generate_rejected(self):
        ident=self.generate(); c=self.service.detail(self.buyer,ident)
        self.command(self.buyer,ident,'submit',confirmed=True)
        with self.assertRaises(Rejected):self.service.transition(self.first,ident,{'revision':c['revision'],'action':'approve'})
        with self.assertRaises(Rejected):self.service.generate(self.buyer,{'supplier':'甲厂','number':'OTHER','signed_date':'2026-11-13'})

    def test_source_change_stops_review_and_cancel_releases_current_plans(self):
        ident=self.generate();self.command(self.buyer,ident,'submit',confirmed=True)
        self.service.import_plan(self.uploader,workbook([plan(**{'合同数量':'12','采购总价':'30'})]))
        with self.assertRaisesRegex(Rejected,'计划已变化'):self.command(self.first,ident,'approve')
        self.command(self.first,ident,'reject',note='请核对新计划')
        self.command(self.buyer,ident,'cancel',note='改用新的合同编号')
        self.assertEqual(self.service.detail(self.buyer,ident)['state'],'cancelled')
        new=self.service.generate(self.buyer,{'supplier':'甲厂','number':'ALX-TEST-2','signed_date':'2026-11-13'})
        self.assertEqual(self.service.detail(self.buyer,new)['body']['rows'][0]['合同数量'],'12')

    def test_duplicate_keys_retain_rows_and_reorder_is_noop(self):
        a=plan();b=plan(**{'合同数量':'20','采购总价':'50'})
        self.service.import_plan(self.uploader,workbook([a,b]))
        self.assertTrue(self.service.import_plan(self.uploader,workbook([b,a]))['duplicate'])
        with self.store.connect() as db:
            row=db.execute('SELECT * FROM plans').fetchone()
            self.assertEqual(len(json.loads(row['body'])),2)

    def test_blank_export_footer_is_not_a_missing_product(self):
        blank={h:' ' for h in HEADERS}
        result=self.service.import_plan(self.uploader,workbook([plan(),blank]))
        self.assertEqual(result['rows'],1)

    def test_invalid_upload_and_injection_addresses_leave_state_unchanged(self):
        with self.assertRaises(ValueError):self.service.import_plan(self.uploader,b'not excel')
        with self.assertRaises(Rejected):self.service.save_contacts(self.buyer,[self.contact|{'supplier_email':'x@example.com\r\nBcc:bad@example.com'}])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM imports').fetchone()[0],0)

    def test_send_return_confirm_and_duplicate_poll(self):
        ident=self.generate(); self.approve(ident)
        gateway=Mock(); creds=SimpleNamespace(account_email='it@orientgrow.com',authorization_code='test-only')
        integration=Integrations(self.service,DingTalkBotConfig(enabled=False),'https://example.com',lambda:(gateway,creds))
        pdf=PdfWriter();pdf.add_blank_page(width=100,height=100);stream=io.BytesIO();pdf.write(stream)
        c=self.service.detail(self.buyer,ident)
        with self.store.connect() as db:sha=db.execute('SELECT hash FROM files WHERE id=?',(c['body']['file_id'],)).fetchone()[0]
        with self.assertRaises(Rejected):integration.accept_stamped_pdf(ident,1,stream.getvalue(),'wrong')
        integration.accept_stamped_pdf(ident,1,stream.getvalue(),sha)
        gateway.send_reply.return_value=SimpleNamespace(accepted_recipients=['supplier@example.com','merch@example.com','buyer@example.com'])
        self.assertEqual(integration.send_pending(),1);self.assertEqual(integration.send_pending(),0)
        self.assertEqual(gateway.send_reply.call_count,1)
        with self.store.connect() as db:message_id=db.execute('SELECT message_id FROM mail_jobs').fetchone()[0]
        sender=SimpleNamespace(address='supplier@example.com')
        gateway.sync_recent.return_value=SimpleNamespace(uid_validity=100,next_before_uid=None,messages=[SimpleNamespace(has_attachments=True,sender=sender,uid=7)])
        gateway.fetch_message.return_value=SimpleNamespace(in_reply_to=message_id,references=[],subject='回复合同',attachments=[SimpleNamespace(inline=False,filename='回传.pdf')],sender=sender,received_at=None,message_id='<reply@example.com>')
        gateway.fetch_attachment.return_value=SimpleNamespace(filename='回传.pdf',data=stream.getvalue())
        self.assertEqual(integration.receive(),1);self.assertEqual(integration.receive(),0)
        c=self.service.detail(self.buyer,ident);self.assertEqual(c['state'],'return_review')
        self.command(self.buyer,ident,'confirm_return',return_id=c['returns'][0]['id'],confirmed=True)
        self.assertEqual(self.service.detail(self.buyer,ident)['state'],'fulfillment')

    def test_unknown_send_is_not_retried_and_wrong_sender_fails_closed(self):
        ident=self.generate();self.approve(ident)
        gateway=Mock();creds=SimpleNamespace(account_email='wrong@example.com',authorization_code='test-only')
        integration=Integrations(self.service,DingTalkBotConfig(enabled=False),'',lambda:(gateway,creds))
        with self.assertRaises(Rejected):integration.send_pending()
        gateway.send_reply.assert_not_called()
        creds.account_email='it@orientgrow.com'
        with self.store.connect(True) as db:
            db.execute('INSERT INTO mail_jobs VALUES(?,?,?,?,?)',(ident,1,'sending','<test@example.com>','{}'))
        integration.send_pending();integration.send_pending();gateway.send_reply.assert_not_called()
        self.assertEqual(self.service.detail(self.buyer,ident)['state'],'mail_unknown')
        with self.assertRaises(Rejected):self.command(self.buyer,ident,'mail_retry',confirmed=True,note='核实未发送')
        with self.assertRaises(Rejected):self.command(self.admin,ident,'mail_retry',confirmed=True)
        self.command(self.admin,ident,'mail_resolve_sent',confirmed=True,note='核对发件记录，全部收件地址已成功')
        self.assertEqual(self.service.detail(self.buyer,ident)['state'],'waiting_return')
        integration.send_pending();gateway.send_reply.assert_not_called()

    def batch_fixture(self):
        self.service.save_contacts(self.buyer,[self.contact|{'short':'乙厂','full':'乙供应有限公司'}])
        self.service.import_plan(self.uploader,workbook([plan(),plan(**{'厂商简称':'乙厂','产品编号':'002'}),
            plan(**{'厂商简称':'乙厂','分配采购员':'采购乙','产品编号':'003'})]))
        keys=[p['key'] for p in self.service.overview(self.buyer,historical=True)['plans']]
        self.service.historical(self.buyer,keys)
        return [{'supplier':name,'number':'BATCH-'+str(i),'signed_date':'2026-11-13'} for i,name in enumerate(('甲厂','乙厂'),1)]

    def test_auto_numbers_include_original_history_deleted_and_plan_numbers(self):
        entries = [p | {'number': ''} for p in self.batch_fixture()]
        with self.store.connect(True) as db:
            db.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?,?)',
                ('old', 6, 'ALX260594', '旧厂', 'cancelled', 1, encode({'deleted_at':'2026-01-01'})))
            db.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?,?)',
                ('original', 6, 'ALX260595 [Q8 duplicate]', '旧厂', 'imported', 1, encode({'source_number':'ALX260595'})))
            db.execute('INSERT INTO q8_contracts VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('q8', 'alx260596', '采购乙', '旧厂', '历史', 'CNY', '2026-01-01', 'snapshot', 'hash', '{}'))
            row = db.execute("SELECT key,body FROM plans WHERE buyer='采购乙'").fetchone()
            rows = json.loads(row['body']); rows[0]['采购合同'] = 'ALX260597'
            db.execute('UPDATE plans SET body=? WHERE key=?', (encode(rows), row['key']))
        ids = self.service.generate_batch(self.buyer, entries)
        numbers = []
        for ident in ids:
            c = self.service.detail(self.buyer, ident); numbers.append(c['number'])
            wb = load_workbook(io.BytesIO((self.store.root/'files'/c['body']['file_id']).read_bytes()))
            self.assertEqual(wb.active['I4'].value, c['number']); wb.close()
        self.assertEqual(numbers, ['ALX260598','ALX260599'])
        with self.assertRaises(Rejected): self.service.generate_batch(self.buyer, entries)

    def test_auto_numbers_reserve_later_manual_entry_and_reset_by_signing_year(self):
        entries = self.batch_fixture()
        entries[0]['number'] = ''
        entries[1]['number'] = 'ALX260595'
        ids = self.service.generate_batch(self.buyer, entries)
        self.assertEqual([self.service.detail(self.buyer, i)['number'] for i in ids], ['ALX260596','ALX260595'])
        self.command(self.buyer, ids[0], 'regenerate', signed_date='2027-01-01')
        self.assertEqual(self.service.detail(self.buyer, ids[0])['number'], 'ALX260596')
        keys = [p['key'] for p in self.service.overview(self.other,historical=True)['plans']]
        self.service.historical(self.other, keys)
        ident = self.service.generate(self.other, {'supplier':'乙厂','signed_date':'2027-01-01'})
        self.assertEqual(self.service.detail(self.other, ident)['number'], 'ALX270001')

    def test_auto_number_batch_failure_does_not_consume_or_partially_create(self):
        entries = [p | {'number': ''} for p in self.batch_fixture()]
        with patch('portal_tools.purchase_contracts.service.contract_bytes', side_effect=[b'test',ValueError('模拟转换失败')]):
            with self.assertRaisesRegex(Rejected, '本批未生成'): self.service.generate_batch(self.buyer, entries)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM contracts').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files WHERE kind!='plan_source'").fetchone()[0], 0)
        ids = self.service.generate_batch(self.buyer, entries)
        self.assertEqual([self.service.detail(self.buyer, i)['number'] for i in ids], ['ALX260001','ALX260002'])

    def test_concurrent_buyers_get_distinct_numbers(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        self.batch_fixture()
        keys = [p['key'] for p in self.service.overview(self.other,historical=True)['plans']]
        self.service.historical(self.other, keys)
        ready = Barrier(2)
        def generate(actor, supplier):
            ready.wait(timeout=5)
            ident = self.service.generate(actor, {'supplier':supplier,'signed_date':'2026-11-23'})
            return self.service.detail(actor, ident)['number']
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(generate, self.buyer, '甲厂')
            b = pool.submit(generate, self.other, '乙厂')
            self.assertEqual({a.result(timeout=20), b.result(timeout=20)}, {'ALX260001','ALX260002'})

    def test_auto_number_exhaustion_and_manual_collision_reject_atomically(self):
        entries = [p | {'number': ''} for p in self.batch_fixture()]
        with self.store.connect(True) as db:
            db.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?,?)',
                ('last', 6, 'ALX269999', '旧厂', 'cancelled', 1, '{}'))
        with self.assertRaisesRegex(Rejected, '流水号已用完'): self.service.generate_batch(self.buyer, entries)
        with self.assertRaisesRegex(Rejected, '编号已存在'):
            self.service.generate(self.buyer, entries[0] | {'number':'alx269999'})
        with self.assertRaisesRegex(Rejected, '签订日期'):
            self.service.generate(self.buyer, entries[0] | {'signed_date':'2026-13-01'})
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM contracts').fetchone()[0], 1)

    def test_batch_form_generates_with_no_numbers(self):
        self.batch_fixture()
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:self.buyer,TEMPLATE,lambda:{}))
        client=app.test_client();page=client.get('/purchase-contracts').text
        import re
        token=re.search('name="csrf_token" value="([^"]+)"',page)[1]
        self.assertIn('留空自动编号',page)
        result=client.post('/purchase-contracts/generate',data={'csrf_token':token,'mode':'batch','supplier':['甲厂','乙厂'],'signed_date':'2026-11-23'})
        self.assertEqual(result.status_code,302)
        with self.store.connect() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT number FROM contracts ORDER BY number')], ['ALX260001','ALX260002'])

    def test_batch_generation_ownership_and_repeated_submit(self):
        entries=self.batch_fixture()
        identifiers=self.service.generate_batch(self.buyer,entries)
        self.assertEqual(len(identifiers),2)
        for ident in identifiers:
            c=self.service.detail(self.buyer,ident)
            self.assertEqual(c['state'],'review')
            self.assertEqual(len(c['body']['rows']),1)
            self.assertEqual(c['body']['buyer'],'采购甲')
        with self.assertRaises(Rejected):self.service.generate_batch(self.buyer,entries)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM contracts').fetchone()[0],2)
            self.assertEqual(db.execute("SELECT task FROM plans WHERE buyer='采购乙'").fetchone()[0],'baseline')

    def test_batch_validation_and_render_failure_roll_back(self):
        entries=self.batch_fixture()
        invalid=[entries[0],entries[1]|{'number':entries[0]['number']}]
        with self.assertRaisesRegex(Rejected,'重复'):self.service.generate_batch(self.buyer,invalid)
        self.service.save_contacts(self.buyer,[self.contact|{'short':'甲厂'}])
        with self.store.connect(True) as db:
            db.execute("DELETE FROM contacts WHERE short='乙厂'")
        with self.assertRaisesRegex(Rejected,'乙厂.*供应商资料'):self.service.generate_batch(self.buyer,entries)
        self.service.save_contacts(self.buyer,[self.contact|{'short':'乙厂'}])
        with patch('portal_tools.purchase_contracts.service.contract_bytes',side_effect=[b'test',ValueError('模拟转换失败')]):
            with self.assertRaisesRegex(Rejected,'本批未生成'):self.service.generate_batch(self.buyer,entries)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM contracts').fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files WHERE kind!='plan_source'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='合同已生成，待采购确认'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM plans WHERE task='pending'").fetchone()[0],2)
        self.assertEqual(len(list((self.store.root/'files').iterdir())),1)
        with self.assertRaises(Rejected):self.service.generate_batch(self.other,entries)
        with self.assertRaises(Rejected):self.service.generate_batch(self.buyer,[])

    def test_batch_form_retains_input_and_submits_selected_only(self):
        self.batch_fixture()
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:self.buyer,TEMPLATE,lambda:{}))
        client=app.test_client();html=client.get('/purchase-contracts').get_data(as_text=True)
        import re
        token=re.search('name="csrf_token" value="([^"]+)"',html)[1]
        self.assertIn('id="pc-batch-all"',html)
        self.assertEqual(client.post('/purchase-contracts/generate',data={'mode':'batch','supplier':['甲厂','乙厂']}).status_code,403)
        data={'csrf_token':token,'mode':'batch','supplier':['甲厂','乙厂'],'number:甲厂':'FORM-A','number:乙厂':'invalid number','signed_date':'2026-11-13'}
        result=client.post('/purchase-contracts/generate',data=data)
        self.assertEqual(result.status_code,400)
        self.assertIn('value="FORM-A"',result.get_data(as_text=True))
        self.assertIn('本批尚未生成',result.get_data(as_text=True))
        data['supplier']=['甲厂']
        result=client.post('/purchase-contracts/generate',data=data)
        self.assertEqual(result.status_code,302)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT supplier FROM contracts').fetchone()[0],'甲厂')
            self.assertEqual(db.execute("SELECT task FROM plans WHERE supplier='乙厂' AND buyer='采购甲'").fetchone()[0],'pending')

    def test_shared_supplier_updates_and_snapshot(self):
        ident=self.generate()
        contact=self.service.overview(self.other)['contacts'][0]
        self.assertEqual(contact['full'],self.contact['full'])
        self.service.save_contacts(self.other,[self.contact|{'full':'共同维护的新全称'}],expected=contact['_revision'])
        self.assertEqual(self.service.overview(self.buyer)['contacts'][0]['full'],'共同维护的新全称')
        self.assertEqual(self.service.detail(self.buyer,ident)['body']['contact']['full'],self.contact['full'])
        with self.assertRaisesRegex(Rejected,'已更新'):
            self.service.save_contacts(self.buyer,[self.contact],expected=contact['_revision'])
        guest=dict(self.other,account_type='guest')
        with self.assertRaises(Rejected):self.service.save_contacts(guest,[self.contact])
        with self.store.connect() as db:
            self.assertEqual(self.service._contact(db,self.other['id'],'甲厂')['full'],'共同维护的新全称')

    def test_legacy_supplier_conflicts_preserved(self):
        with self.store.connect(True) as db:
            db.execute('DELETE FROM contacts')
            db.execute('INSERT INTO contacts VALUES(?,?,?)',(3,'甲厂',encode(self.contact)))
            db.execute('INSERT INTO contacts VALUES(?,?,?)',(6,'甲厂',encode(self.contact|{'full':'另一个全称'})))
        merged=self.service.overview(self.buyer)['contacts'][0]
        self.assertEqual(merged['full'],'')
        self.assertIn('供应商全称',merged['_conflicts'])
        with self.store.connect() as db:
            with self.assertRaisesRegex(Rejected,'冲突'):self.service._contact(db,3,'甲厂')
        self.service.save_contacts(self.other,[self.contact],expected=merged['_revision'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM contacts WHERE owner>0').fetchone()[0],2)
            self.assertEqual(self.service._contact(db,3,'甲厂')['full'],self.contact['full'])

    def test_separate_pages_and_leader_queues(self):
        actor=[self.buyer];app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client()
        home=client.get('/purchase-contracts/').get_data(as_text=True)
        self.assertIn('id="tasks"',home);self.assertNotIn('id="contacts"',home);self.assertNotIn('id="setup"',home)
        self.assertNotIn('我的审批',home)
        for name in ('contracts','suppliers','setup'):
            self.assertEqual(client.get('/purchase-contracts/'+name+'/').status_code,200)
        for person in (self.buyer,self.admin,self.uploader,self.other):
            actor[0]=person
            self.assertEqual(client.get('/purchase-contracts/approvals/').status_code,403)
        ident=self.generate();self.command(self.buyer,ident,'submit',confirmed=True)
        actor[0]=self.first
        page=client.get('/purchase-contracts/approvals').get_data(as_text=True)
        self.assertIn('ALX-TEST-1',page);self.assertIn('查看并审批',page)
        actor[0]=self.second
        for path in ('/purchase-contracts', '/purchase-contracts?historical=1', '/purchase-contracts/approvals'):
            page=client.get(path).get_data(as_text=True)
            self.assertNotIn('批量生成合同',page)
            self.assertNotIn('计划明细',page)
            self.assertNotIn('我的审批',page)
            self.assertIn('<h2>我的待办</h2>',page)
            self.assertIn('href="/purchase-contracts/approvals" class="is-active"',page)
            self.assertIn('付款审批',page)
        self.assertNotIn('ALX-TEST-1',client.get('/purchase-contracts/approvals').get_data(as_text=True))
        with self.assertRaises(Rejected):self.command(self.admin,ident,'approve')
        self.command(self.first,ident,'approve')
        self.assertIn('ALX-TEST-1',client.get('/purchase-contracts/approvals').get_data(as_text=True))
        actor[0]=self.first
        self.assertNotIn('ALX-TEST-1',client.get('/purchase-contracts/approvals').get_data(as_text=True))

    def test_procurement_manager_has_personal_plans_and_approval_queue(self):
        actor=[self.first]
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client()
        self.assertIn('计划明细',client.get('/purchase-contracts').text)
        with self.store.connect() as db: settings=self.service.settings(db)
        self.service.configure(self.admin,settings|{'buyers':settings['buyers']|{'许恒亮':self.first['id']}})
        self.service.import_plan(self.uploader,workbook([plan()]))
        self.service.import_plan(self.uploader,workbook([plan(),plan(**{'分配采购员':'许恒亮','产品编号':'XU-OWN'})]))
        self.assertEqual({p['buyer'] for p in self.service.overview(self.first)['plans']},{'许恒亮'})
        self.assertNotIn('XU-OWN',str(self.service.overview(self.buyer)['plans']))
        ident=self.service.generate(self.first,{'supplier':'甲厂','number':'XU-CONTRACT'})
        home=client.get('/purchase-contracts').text
        for label in ('个人待办','计划明细','批量生成合同','我的审批','XU-CONTRACT'):
            self.assertIn(label,home)
        self.assertEqual(self.service.detail(self.first,ident)['owner'],self.first['id'])
        self.assertIn('确认并送严总或张总终审',client.get('/purchase-contracts/contracts/'+ident).text)
        self.command(self.first,ident,'submit',confirmed=True)
        self.assertNotIn('XU-CONTRACT',client.get('/purchase-contracts/approvals').text)
        self.assertEqual(self.service.detail(self.first,ident)['state'],'review2')
        with self.assertRaises(Rejected): self.command(self.first,ident,'approve')
        with self.assertRaises(Rejected): self.command(self.first,ident,'reject',note='不能自己退回')
        from portal_tools.purchase_contracts.progress import timeline
        detail=self.service.detail(self.first,ident)
        submit=next(e for e in detail['events'] if e['kind']=='采购已确认送审')
        self.assertEqual(submit['body']['targets'],[self.second['id'],self.third['id']])
        self.assertTrue(detail['versions'][0]['body']['first_review_skipped'])
        self.assertEqual(next(s for s in timeline(detail)['steps'] if s['title']=='许恒亮初审')['status'],'无需初审')
        for reviewer in (self.second,self.third):
            actor[0]=reviewer
            self.assertIn('XU-CONTRACT',client.get('/purchase-contracts/approvals').text)
        self.command(self.second,ident,'reject',note='请调整')
        steps=timeline(self.service.detail(self.first,ident))['steps']
        self.assertEqual(next(s for s in steps if s['title']=='严正或张颖春终审')['status'],'已退回')
        self.command(self.first,ident,'regenerate')
        self.command(self.first,ident,'submit',confirmed=True)
        self.assertEqual(self.service.detail(self.first,ident)['state'],'review2')
        self.command(self.third,ident,'approve')
        self.assertEqual(self.service.detail(self.first,ident)['state'],'stamp_pending')
        with self.assertRaises(Rejected): self.command(self.second,ident,'approve')
        actor[0]=self.second
        self.assertNotIn('计划明细',client.get('/purchase-contracts').text)

    def test_mounted_links_forms_and_legacy_redirects(self):
        from portal_tools.path_mount import install_path_mount
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        install_path_mount(app,prefix='/tools',trust_proxy=True)
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:self.buyer,TEMPLATE,lambda:{}))
        client=app.test_client();headers={'X-Portal-Path-Prefix':'/tools'}
        for suffix in ('','/'):
            with self.subTest(mounted_home=suffix):
                self.assertEqual(client.get('/purchase-contracts'+suffix,headers=headers).status_code,200)
                old=client.get('/tools/purchase-contracts'+suffix+'?historical=1',headers=headers)
                self.assertEqual(old.status_code,308)
                self.assertEqual(old.location,'/tools/purchase-contracts?historical=1')
        suppliers=client.get('/purchase-contracts/suppliers/',headers=headers)
        self.assertIn('href="/tools/purchase-contracts/contacts/download"',suppliers.get_data(as_text=True))
        page=client.get('/purchase-contracts',headers=headers)
        self.assertEqual(page.status_code,200)
        html=page.get_data(as_text=True)
        self.assertIn('action="/tools/purchase-contracts/generate"',html)
        self.assertIn('href="/tools/purchase-contracts/suppliers"',html)
        self.assertNotIn('/tools/tools/purchase-contracts',html)
        old=client.get('/tools/purchase-contracts?historical=1',headers=headers)
        self.assertEqual(old.status_code,308)
        self.assertEqual(old.location,'/tools/purchase-contracts?historical=1')
        cookie=client.get_cookie('session_tools',path='/tools')
        client.set_cookie('session_tools',cookie.value,path='/')
        import re
        token=re.search('name="csrf_token" value="([^"]+)"',html)[1]
        response=client.post('/purchase-contracts/generate',data={'csrf_token':token},headers=headers)
        self.assertEqual(response.status_code,302)
        self.assertEqual(response.location,'/tools/purchase-contracts')
        self.assertEqual(client.get('/tools/purchase-contracts/contacts/download',headers=headers).location,
                         '/tools/purchase-contracts/contacts/download')

    def test_pdf_cache_and_source_integrity(self):
        from portal_tools.purchase_contracts.preview import preview_pdf
        ident=self.generate();c=self.service.detail(self.buyer,ident)
        source=self.store.root/'files'/c['body']['file_id']
        import hashlib
        sha=hashlib.sha256(source.read_bytes()).hexdigest()
        def convert(xlsx, output):
            pdf=output/'contract.pdf';pdf.write_bytes(b'%PDF-1.4\n%%EOF');return pdf
        converter=Mock(side_effect=convert)
        with patch.dict('sys.modules',{'processors.purchase_dispatch':SimpleNamespace(convert_office_file_to_pdf=converter)}):
            first=preview_pdf(self.store.root,source,sha)
            self.assertEqual(preview_pdf(self.store.root,source,sha),first)
            converter.assert_called_once()
            with self.assertRaises(ValueError):preview_pdf(self.store.root,source,'wrong')
        self.assertFalse(list((self.store.root/'pdf_previews').glob('convert-*')))

    def test_existing_generated_download_compacts_without_changing_snapshot(self):
        import hashlib
        actor=[self.buyer];app=Flask(__name__);app.secret_key='test-only'
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        ident=self.generate();c=self.service.detail(self.buyer,ident);fid=c['body']['file_id']
        # A stored pre-fix contract has the template's unused product rows.
        source=self.store.root/'files'/fid;original=TEMPLATE.read_bytes();source.write_bytes(original)
        sha=hashlib.sha256(original).hexdigest()
        with self.store.connect(True) as db:db.execute('UPDATE files SET hash=? WHERE id=?',(sha,fid))
        client=app.test_client();response=client.get('/purchase-contracts/files/'+fid)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.mimetype,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertTrue(response.headers['Content-Disposition'].startswith('attachment;'))
        wb=load_workbook(io.BytesIO(response.data),data_only=True);ws=wb.active
        total=next(r for r in range(9,ws.max_row+1) if ws.cell(r,1).value=='金额总计')
        self.assertTrue(all(any(ws.cell(r,col).value not in (None,'') for col in range(1,13)) for r in range(9,total)))
        self.assertLess(ws.max_row,90);wb.close();response.close()
        self.assertEqual(source.read_bytes(),original)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT hash FROM files WHERE id=?',(fid,)).fetchone()[0],sha)
        actor[0]=self.other
        self.assertEqual(client.get('/purchase-contracts/files/'+fid).status_code,403)
        actor[0]=self.buyer
        source.write_bytes(b'corrupt')
        self.assertEqual(client.get('/purchase-contracts/files/'+fid).status_code,400)
        # Uploaded / signed attachments must continue to download byte-for-byte.
        with self.store.connect(True) as db:db.execute("UPDATE files SET kind='returned' WHERE id=?",(fid,))
        response=client.get('/purchase-contracts/files/'+fid)
        self.assertEqual(response.data,b'corrupt');response.close()

    def test_shipment_preview_continuous_snapshot_and_permissions(self):
        actor = [self.buyer]
        app = Flask(__name__, static_folder=str(ROOT/'static'))
        app.jinja_loader = FileSystemLoader(str(ROOT/'templates'))
        app.register_blueprint(create_blueprint(self.store, lambda: self.users, lambda: actor[0], TEMPLATE, lambda: {}))
        ident = self.generate([plan(**{'中文品名': '<script>alert(1)</script>完整长品名'})])
        contract = self.service.detail(self.buyer, ident)
        fid = contract['body']['shipment_file_id']
        original = (self.store.root/'files'/fid).read_bytes()
        # A later upload must not change the attachment being reviewed.
        self.service.import_plan(self.uploader, workbook([plan(**{'中文品名': '新版产品不能混入旧附件'})]))
        client = app.test_client()
        url = '/purchase-contracts/files/' + fid
        with patch('portal_tools.purchase_contracts.preview.workbook_pdf') as convert:
            response = client.get(url + '/preview')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'text/html')
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
            html = response.get_data(as_text=True)
            self.assertEqual(html.count('<table>'), 1)
            for header in HEADERS:
                self.assertIn(header, html)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;完整长品名', html)
            self.assertNotIn('<script>', html)
            self.assertNotIn('新版产品不能混入旧附件', html)
            self.assertIn('下载原始 Excel', html)
            with client.get(url) as download:
                self.assertEqual(download.data, original)
            actor[0] = self.other
            self.assertEqual(client.get(url + '/preview').status_code, 403)
            actor[0] = self.first
            self.assertEqual(client.get(url + '/preview').status_code, 200)
            actor[0] = dict(self.buyer, account_type='guest')
            self.assertEqual(client.get(url + '/preview').status_code, 403)
            actor[0] = self.buyer
            (self.store.root/'files'/fid).write_bytes(b'corrupt')
            self.assertEqual(client.get(url + '/preview').status_code, 400)
            convert.assert_not_called()

    def test_shipment_table_preserves_all_columns_duplicates_and_title(self):
        from portal_tools.purchase_contracts.shipment_preview import shipment_table
        from datetime import datetime
        wb = Workbook(); ws = wb.active
        ws.append(['供应商完整出运记录'])
        ws.append(['厂商简称', '品名', '', '额外备注', '日期'])
        values = ['甲厂', '完整产品名称' * 20, '无列名也保留', '=literal', datetime(2026, 12, 1)]
        ws.append(values); ws.append(values)
        ws['D3'].data_type = 's'; ws['D4'].data_type = 's'
        for i in range(150): ws.append(['甲厂', f'产品{i}'])
        stream = io.BytesIO(); wb.save(stream); wb.close()
        table = shipment_table(stream.getvalue())
        self.assertEqual(table['preamble'], ['供应商完整出运记录'])
        self.assertEqual(len(table['headers']), 5)
        self.assertEqual(len(table['rows']), 152)
        self.assertEqual(table['rows'][0], table['rows'][1])
        self.assertEqual(table['rows'][0][1], '完整产品名称' * 20)
        self.assertEqual(table['rows'][0][2:], ['无列名也保留', '=literal', '2026-12-01'])
        self.assertEqual(table['rows'][-1], ['甲厂', '产品149', '', '', ''])

    def test_shipment_table_rejects_invalid_and_handles_empty_table(self):
        from portal_tools.purchase_contracts.shipment_preview import shipment_table
        with self.assertRaises(ValueError): shipment_table(b'not a workbook')
        wb = Workbook(); ws = wb.active; ws.append(['无效表头'])
        stream = io.BytesIO(); wb.save(stream)
        with self.assertRaises(ValueError): shipment_table(stream.getvalue())
        ws['A1'] = '厂商简称'; stream = io.BytesIO(); wb.save(stream); wb.close()
        self.assertEqual(shipment_table(stream.getvalue())['rows'], [])

    def test_pages_csrf_and_file_authorization(self):
        actor=[self.buyer];app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client();self.assertEqual(client.get('/purchase-contracts').status_code,200)
        for suffix in ('','/'):
            with self.subTest(root_home=suffix):
                self.assertEqual(client.get('/purchase-contracts'+suffix).status_code,200)
                old=client.get('/tools/purchase-contracts'+suffix+'?historical=1')
                self.assertEqual(old.status_code,308)
                self.assertEqual(old.location,'/purchase-contracts?historical=1')
                self.assertEqual(client.get(old.location).status_code,200)
        self.assertEqual(client.post('/purchase-contracts/generate').status_code,403)
        ident=self.generate();c=self.service.detail(self.buyer,ident)
        self.assertEqual(client.get('/purchase-contracts/contracts/'+ident).status_code,200)
        fake_pdf=self.store.root/'test-preview.pdf';fake_pdf.write_bytes(b'%PDF-1.4\n%%EOF')
        with patch('portal_tools.purchase_contracts.preview.preview_pdf',return_value=fake_pdf) as render:
            preview=client.get('/purchase-contracts/files/'+c['body']['file_id']+'/preview')
            self.assertEqual(preview.status_code,200)
            self.assertEqual(preview.mimetype,'application/pdf')
            self.assertTrue(preview.headers['Content-Disposition'].startswith('inline;'))
            self.assertIn('ALX-TEST-1.pdf',preview.headers['Content-Disposition'])
            actor[0]=self.other
            self.assertEqual(client.get('/purchase-contracts/files/'+c['body']['file_id']+'/preview').status_code,403)
            render.assert_called_once()
            preview.close()
        with self.store.connect(True) as db:
            signed = self.service._file(db, ident, 'returned', '回签.pdf', fake_pdf.read_bytes())
        signed_url = '/purchase-contracts/files/' + signed
        self.assertEqual(client.get(signed_url + '/preview').status_code, 403)
        actor[0] = self.buyer
        with client.get(signed_url + '/preview') as attachment:
            self.assertEqual(attachment.data, fake_pdf.read_bytes())
            self.assertTrue(attachment.headers['Content-Disposition'].startswith('inline;'))
            self.assertEqual(attachment.mimetype, 'application/pdf')
        with client.get(signed_url) as download:
            self.assertTrue(download.headers['Content-Disposition'].startswith('attachment;'))
        actor[0]=self.other
        self.assertEqual(client.get('/purchase-contracts/files/'+c['body']['file_id']).status_code,403)
        actor[0]=dict(self.buyer,account_type='guest')
        self.assertEqual(client.get('/purchase-contracts').status_code,403)
        self.assertEqual(client.get('/purchase-contracts/').status_code,403)


    def test_shipment_column_filters_all_rows_and_permissions(self):
        from portal_tools.purchase_contracts.shipment_tracking import overview, filter_options
        rows = [plan(**{'产品编号': str(i), '厂商简称': '甲厂' if i < 51 else '乙厂'}) for i in range(55)]
        rows.append(plan(**{'分配采购员': '采购乙', '厂商简称': '私有厂'}))
        self.service.import_plan(self.uploader, workbook(rows))
        options = filter_options(self.service, self.buyer, '厂商简称')
        self.assertEqual({r['value']: r['count'] for r in options}, {'甲厂': 51, '乙厂': 4})
        filters = encode({'厂商简称': ['乙厂']})
        data = overview(self.service, self.buyer, raw_filters=filters)
        self.assertEqual(data['count'], 4)
        self.assertEqual(len(filter_options(self.service, self.buyer, '产品编号', raw_filters=filters)), 4)
        self.assertEqual(len(filter_options(self.service, self.buyer, '厂商简称', raw_filters=filters)), 2)
        self.assertEqual(overview(self.service, self.buyer, raw_filters=encode({'厂商简称': []}))['count'], 0)
        self.assertEqual(overview(self.service, self.buyer, raw_filters=encode({'已出运': ['']}))['count'], 55)
        self.assertEqual(overview(self.service, self.buyer, raw_filters=encode({'厂商简称': ['乙厂'], '产品编号': ['54']}))['count'], 1)
        for invalid in ('[]', '{', encode({'bad': ['x']}), encode({'厂商简称': '甲厂'})):
            with self.assertRaises(Rejected):
                overview(self.service, self.buyer, raw_filters=invalid)

    def test_reviewers_see_all_shipments_without_editing(self):
        from portal_tools.purchase_contracts.shipment_tracking import overview, filter_options, set_status
        self.service.import_plan(self.uploader, workbook([plan(), plan(**{'分配采购员':'采购乙','产品编号':'OTHER'})]))
        actor=[self.second]
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client()
        for person in (self.second,self.third):
            actor[0]=person
            result=overview(self.service,person)
            self.assertEqual(result['count'],2)
            self.assertTrue(result['mapped'])
            self.assertTrue(all(not row['editable'] for row in result['rows']))
            self.assertEqual({r['value'] for r in filter_options(self.service,person,'分配采购员')},{'采购甲','采购乙'})
            self.assertEqual(overview(self.service,person,query='OTHER')['count'],1)
            page=client.get('/purchase-contracts/shipments').text
            self.assertIn('可查看全部采购员',page)
            self.assertNotIn('name="shipped"',page)
            home=client.get('/purchase-contracts').text
            self.assertIn('<h2>我的待办</h2>',home)
            self.assertNotIn('批量生成合同',home)
            row=result['rows'][0]
            with patch.object(self.service,'buyer_names',return_value=[row['buyer']]):
                self.assertFalse(overview(self.service,person)['rows'][0]['editable'])
                with self.assertRaises(Rejected) as rejected:
                    set_status(self.service,person,row['id'],'yes',row['revision'])
                self.assertEqual(rejected.exception.status,403)
            with client.session_transaction() as session: token=session['purchase_contracts_csrf']
            response=client.post('/purchase-contracts/shipments/'+row['id']+'/status',data={
                'csrf_token':token,'shipped':'yes','revision':row['revision']},follow_redirects=True)
            self.assertIn('不能修改状态',response.text)
            self.assertEqual(overview(self.service,person,status='yes')['count'],0)
        self.assertEqual(overview(self.service,self.buyer)['count'],1)

    def test_procurement_manager_edits_all_shipment_statuses(self):
        from portal_tools.purchase_contracts.shipment_tracking import overview, filter_options, set_status
        rows=[plan(),plan(**{'分配采购员':'采购乙','产品编号':'OTHER'})]
        self.service.import_plan(self.uploader,workbook(rows))
        actor=[self.first]
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client()
        result=overview(self.service,self.first)
        self.assertEqual(result['count'],2);self.assertTrue(result['manager'])
        self.assertTrue(all(row['editable'] for row in result['rows']))
        self.assertEqual({r['value'] for r in filter_options(self.service,self.first,'分配采购员')},{'采购甲','采购乙'})
        page=client.get('/purchase-contracts/shipments').text
        self.assertEqual(page.count('name="shipped"'),2)
        with client.session_transaction() as session: token=session['purchase_contracts_csrf']
        for row in result['rows']:
            response=client.post('/purchase-contracts/shipments/'+row['id']+'/status',data={'csrf_token':token,'shipped':'yes','revision':row['revision']})
            self.assertEqual(response.status_code,302)
            with self.assertRaises(Rejected) as rejected:
                set_status(self.service,self.first,row['id'],'no',row['revision'])
            self.assertEqual(rejected.exception.status,409)
        self.assertEqual(overview(self.service,self.first,status='yes')['count'],2)
        with self.store.connect() as db:
            self.assertEqual({r[0] for r in db.execute('SELECT updated_by FROM shipment_rows')},{self.first['id']})
        # A matching name without the bound manager account cannot acquire access.
        impostor=self.other|{'display_name':'许恒亮'}
        self.assertFalse(overview(self.service,impostor)['manager'])
        with self.assertRaises(Rejected):set_status(self.service,impostor,result['rows'][0]['id'],'no',2)
        self.service.import_plan(self.uploader,workbook(rows))
        self.assertEqual(overview(self.service,self.first,status='yes')['count'],2)

    def test_shipment_status_sync_and_buyer_isolation(self):
        from portal_tools.purchase_contracts.shipment_tracking import overview, set_status
        rows = [plan(), plan(**{'分配采购员': '采购乙', '产品编号': 'OTHER'})]
        self.service.import_plan(self.uploader, workbook(rows))
        mine = overview(self.service, self.buyer)
        self.assertEqual(mine['count'], 1)
        row = mine['rows'][0]
        self.assertEqual(row['shipped'], '')
        with self.assertRaises(Rejected):
            set_status(self.service, self.other, row['id'], 'yes', row['revision'])
        with self.assertRaises(Rejected):
            set_status(self.service, self.admin, row['id'], 'yes', row['revision'])
        set_status(self.service, self.buyer, row['id'], 'yes', row['revision'])
        with self.assertRaises(Rejected):
            set_status(self.service, self.buyer, row['id'], 'no', row['revision'])
        self.service.import_plan(self.uploader, workbook(list(reversed(rows))))
        self.assertEqual(overview(self.service, self.buyer)['rows'][0]['shipped'], 'yes')
        rows[0]['合同数量'] = '12'
        self.service.import_plan(self.uploader, workbook(rows))
        updated = overview(self.service, self.buyer)['rows'][0]
        self.assertEqual(updated['id'], row['id'])
        self.assertEqual(updated['shipped'], 'yes')
        self.assertEqual(updated['body']['合同数量'], '12')
        self.assertEqual(overview(self.service, self.admin)['count'], 2)
        self.assertEqual(overview(self.service, self.buyer, status='blank')['count'], 0)
        set_status(self.service, self.buyer, updated['id'], '', updated['revision'])
        self.assertEqual(overview(self.service, self.buyer, status='blank')['count'], 1)
        self.service.import_plan(self.uploader, workbook(rows[1:]))
        self.assertEqual(overview(self.service, self.buyer)['count'], 0)
        with self.assertRaises(Rejected):
            set_status(self.service, self.buyer, row['id'], 'yes', updated['revision'])

    def test_shipment_duplicate_rows_full_columns_and_migration(self):
        from portal_tools.purchase_contracts.shipment_tracking import overview, set_status
        wb = Workbook()
        sheet = wb.active
        sheet.append(HEADERS + ['产品条码', '修改时间'])
        for quantity in ('10', '20'):
            row = plan(**{'合同数量': quantity})
            sheet.append([row.get(header, '') for header in HEADERS] + ['001234', '2026-11-13 11:20:30'])
        stream = io.BytesIO()
        wb.save(stream)
        self.service.import_plan(self.uploader, stream.getvalue())
        data = overview(self.service, self.buyer)
        self.assertEqual(data['count'], 2)
        self.assertIn('产品条码', data['headers'])
        row = data['rows'][1]
        set_status(self.service, self.buyer, row['id'], 'yes', row['revision'])
        # Extra source-column changes still sync when contract plan content is identical.
        sheet.cell(3, len(HEADERS) + 1, '009999')
        stream = io.BytesIO()
        wb.save(stream)
        result = self.service.import_plan(self.uploader, stream.getvalue())
        self.assertTrue(result['duplicate'])
        data = overview(self.service, self.buyer)
        self.assertEqual(data['rows'][1]['body']['产品条码'], '009999')
        self.assertEqual(data['rows'][1]['shipped'], 'yes')
        self.store.initialize()
        self.assertEqual(overview(self.service, self.buyer)['rows'][1]['shipped'], 'yes')
        with self.store.connect(True) as db:
            db.execute('DELETE FROM shipment_rows')
            db.execute("DELETE FROM migrations WHERE name='shipment-tracking-v1'")
        self.store.initialize()
        migrated = overview(self.service, self.buyer)
        self.assertEqual(migrated['count'], 2)
        self.assertEqual(migrated['rows'][1]['body']['产品条码'], '009999')
        self.assertTrue(all(row['shipped'] == '' for row in migrated['rows']))

    def test_shipment_page_csrf_pagination_and_status(self):
        from portal_tools.purchase_contracts.shipment_tracking import overview
        self.service.import_plan(self.uploader, workbook([plan(**{'产品编号': str(i)}) for i in range(52)]))
        actor = [self.buyer]
        app = Flask(__name__, static_folder=str(ROOT / 'static'))
        app.secret_key = 'test-only'
        app.jinja_loader = ChoiceLoader([DictLoader({'_auth_bar.html': '', '_favicon.html': ''}), FileSystemLoader(str(ROOT / 'templates'))])
        app.register_blueprint(create_blueprint(self.store, lambda: self.users, lambda: actor[0], TEMPLATE, lambda: {}))
        client = app.test_client()
        response = client.get('/purchase-contracts/shipments')
        self.assertEqual(response.status_code, 200)
        self.assertIn('已出运', response.text)
        self.assertIn('下一页', response.text)
        self.assertEqual(len(overview(self.service, self.buyer, page=2)['rows']), 2)
        row = overview(self.service, self.buyer)['rows'][0]
        path = '/purchase-contracts/shipments/' + row['id'] + '/status'
        data = {'shipped': 'no', 'revision': row['revision']}
        self.assertEqual(client.post(path, data=data).status_code, 403)
        with client.session_transaction() as session:
            data['csrf_token'] = session['purchase_contracts_csrf']
        self.assertEqual(client.post(path, data=data).status_code, 302)
        self.assertEqual(overview(self.service, self.buyer, status='no')['count'], 1)
        actor[0] = self.other
        self.assertEqual(overview(self.service, self.other)['count'], 0)
        response = client.post(path, data=data, follow_redirects=True)
        self.assertIn('只能修改本人', response.text)
        actor[0] = dict(self.buyer, account_type='guest')
        self.assertEqual(client.get('/purchase-contracts/shipments').status_code, 403)


if __name__=='__main__':unittest.main()
