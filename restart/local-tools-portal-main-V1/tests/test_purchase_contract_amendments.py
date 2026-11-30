import json
from pathlib import Path
from unittest.mock import patch
import unittest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from tests import test_purchase_contract_lifecycle as lifecycle
from tests.test_purchase_contract_lifecycle import pdf
from tests.test_purchase_contracts import ROOT
from portal_tools.purchase_contracts.amendments import Amendments
from portal_tools.purchase_contracts.routes import create_blueprint
from portal_tools.purchase_contracts.service import Rejected


class AmendmentTests(unittest.TestCase):
    def setUp(self):
        self.fx=lifecycle.LifecycleTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.s=self.fx.s;self.f=self.fx.f;self.a=Amendments(self.s);self.a.initialize()
        self.ident=self.fx.signed()
    def create(self,**extra):
        c=self.s.detail(self.f.buyer,self.ident)
        return self.a.create(self.f.buyer,self.ident,dict(contract_revision=c['revision'],kind='price',row='0',quantity='4',price='3',locked_quantity='2',reason='成本变化',scope='第二批未生产产品')|extra)
    def read(self,cid):
        with self.s.store.connect() as db:return self.a.get(db,cid)
    def act(self,cid,action,actor=None,**kw):return self.a.act(actor or self.f.buyer,cid,action,self.read(cid)['revision'],**kw)
    def effective(self,cid):
        self.act(cid,'submit');self.act(cid,'approve',self.f.second);self.act(cid,'send')
        target=Path(self.f.tmp.name)/'mock.pdf';target.write_bytes(pdf())
        with patch('portal_tools.purchase_contracts.preview.workbook_pdf',return_value=target):self.act(cid,'return')
        self.act(cid,'confirm')
    def test_price_partial_preserves_history_and_blocks_payments_until_effective(self):
        old=self.s.detail(self.f.buyer,self.ident);oldraw=(self.s.store.root/'files'/old['body']['file_id']).read_bytes()
        cid=self.create();self.assertEqual(self.read(cid)['body']['after_total'],'27.00')
        self.assertEqual(self.s.detail(self.f.buyer,self.ident)['total'],'25.00')
        self.act(cid,'submit')
        with self.assertRaises(Rejected):self.fx.request(self.ident)
        self.act(cid,'approve',self.f.second);self.act(cid,'send')
        target=Path(self.f.tmp.name)/'mock.pdf';target.write_bytes(pdf())
        with patch('portal_tools.purchase_contracts.preview.workbook_pdf',return_value=target):self.act(cid,'return')
        self.assertEqual(self.s.detail(self.f.buyer,self.ident)['total'],'25.00')
        self.act(cid,'confirm');new=self.s.detail(self.f.buyer,self.ident)
        self.assertEqual(new['total'],'27.00');self.assertEqual(new['body']['version'],2)
        self.assertEqual((self.s.store.root/'files'/old['body']['file_id']).read_bytes(),oldraw)
        self.assertEqual(len(new['versions']),2)
        with self.assertRaises(Rejected):self.act(cid,'confirm')
    def test_transfer_conserves_quantity_and_paid_stays_with_original(self):
        self.s.save_contacts(self.f.buyer,[self.f.contact|{'short':'乙厂','full':'乙方供应有限公司'}])
        p=self.fx.request(self.ident,amount='10');self.fx.decision(self.f.second,self.ident,p,'payment_approve')
        p=self.s.detail(self.f.buyer,self.ident)['payments'][0];self.fx.decision(self.f.finance,self.ident,p,'paid',confirmed='yes')
        cid=self.create(kind='transfer',supplier='乙厂',delivery='2026-12-20');self.effective(cid)
        d=self.read(cid)['body'];parent=self.s.detail(self.f.buyer,self.ident);child=self.s.detail(self.f.buyer,d['child']['id'])
        self.assertEqual(parent['total'],'15.00');self.assertEqual(child['total'],'12.00')
        self.assertEqual(parent['paid_total'],'10.00');self.assertEqual(child['paid_total'],'0.00')
        self.assertEqual(child['body']['transfer_from'],self.ident)
        self.assertEqual(parent['body']['rows'][0]['合同数量'],'6')
        self.assertEqual(child['body']['rows'][0]['合同数量'],'4')
    def test_fee_overpayment_is_not_silently_settled(self):
        p=self.fx.request(self.ident,amount='20');self.fx.decision(self.f.second,self.ident,p,'payment_approve')
        p=self.s.detail(self.f.buyer,self.ident)['payments'][0];self.fx.decision(self.f.finance,self.ident,p,'paid',confirmed='yes')
        cid=self.create(kind='deduction',fee='10',fee_label='取消彩盒');self.effective(cid)
        self.assertEqual(self.s.detail(self.f.buyer,self.ident)['body']['amendment_overpaid'],'5.00')
        with self.assertRaises(Rejected):self.fx.call(self.f.finance,self.ident,'settle',confirmed='yes')
    def test_reject_cancel_stale_and_permissions(self):
        with self.assertRaises(Rejected):self.create(quantity='9',locked_quantity='2')
        cid=self.create()
        with self.assertRaises(Rejected):self.create()
        self.act(cid,'submit');old=self.read(cid)['revision']
        with self.assertRaises(Rejected):self.act(cid,'approve',self.f.admin)
        self.act(cid,'reject',self.f.third,note='重核价格')
        self.assertNotIn('amendment_pending',self.s.detail(self.f.buyer,self.ident)['body'])
        with self.assertRaises(Rejected):self.a.act(self.f.second,cid,'approve',old)
        self.act(cid,'cancel');cid=self.create();self.act(cid,'submit')
        with self.s.store.connect(True) as db:
            c=self.s.get_contract(db,self.ident);c['body']['plan_changed']=True
            db.execute('UPDATE contracts SET body=? WHERE id=?',(json.dumps(c['body']),self.ident))
        with self.assertRaises(Rejected):self.act(cid,'approve',self.f.second)
    def test_routes_opt_in_csrf_and_render(self):
        app=Flask(__name__,template_folder=str(ROOT/'templates'));app.secret_key='test'
        app.jinja_loader=ChoiceLoader([DictLoader({'_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.s.store,lambda:self.f.users,lambda:self.f.buyer,self.s.template,lambda:{}))
        client=app.test_client();self.assertEqual(client.get('/purchase-contracts/amendments').status_code,404)
        app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO']=True
        self.assertEqual(client.get('/purchase-contracts/amendments').status_code,200)
        cid=self.create();url=f'/purchase-contracts/contracts/{self.ident}/amendments?case={cid}'
        result=client.get(url);self.assertEqual(result.status_code,302)
        self.assertIn(f"/contracts/{self.ident}?amendment={cid}",result.location)
        result=client.get(result.location);self.assertEqual(result.status_code,200)
        self.assertIn(b'id="contract-amendment-dialog"',result.data)
        self.assertIn(b'data-amendment-open',result.data)
        self.assertIn(b'data-auto-open="true"',result.data)
        plain=client.get(f"/purchase-contracts/contracts/{self.ident}")
        self.assertIn(b'data-auto-open="false"',plain.data)
        self.assertIn('原厂新版全文'.encode(),result.data)
        self.assertEqual(client.post(url,data={'action':'submit','case_id':cid,'revision':1}).status_code,403)
        with client.session_transaction() as session:
            csrf=session['purchase_contracts_csrf']
        response=client.post(url,data={'action':'submit','case_id':cid,'revision':self.read(cid)['revision'],'csrf_token':csrf})
        self.assertEqual(response.status_code,302)
        self.assertIn(f'/contracts/{self.ident}?amendment={cid}',response.location)
        self.assertEqual(self.read(cid)['state'],'review')

    def test_submitted_change_reaches_assigned_reviewers_until_decision(self):
        actor = self.f.second
        app = Flask(__name__, template_folder=str(ROOT / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/favicon.ico', endpoint='favicon', view_func=lambda: '')
        app.register_blueprint(create_blueprint(self.s.store, lambda: self.f.users, lambda: actor,
                                                self.s.template, lambda: {}))
        client = app.test_client()
        case_id = self.create()
        link = f'/purchase-contracts/contracts/{self.ident}?amendment={case_id}'

        def inbox():
            response = client.get('/purchase-contracts/approvals')
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True)

        app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO'] = True
        self.assertNotIn(link, inbox())
        self.act(case_id, 'submit')
        for actor in (self.f.second, self.f.third):
            self.assertIn(link, inbox())
            self.assertNotIn('暂无待核实变更', inbox())
            response = client.get(link)
            self.assertIn('批准本次变更', response.get_data(as_text=True))
        actor = self.f.first
        self.assertNotIn(link, inbox())
        actor = self.f.second
        app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO'] = False
        self.assertNotIn(link, inbox())
        app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO'] = True
        self.act(case_id, 'approve', self.f.third)
        for actor in (self.f.second, self.f.third):
            self.assertNotIn(link, inbox())
