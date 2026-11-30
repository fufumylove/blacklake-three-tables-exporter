from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from openpyxl import load_workbook
from openpyxl.styles import PatternFill
from PIL import Image
from pypdf import PdfReader, PdfWriter
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader

from tests import test_purchase_contracts as fixtures
from tests.test_purchase_contracts import plan, workbook, ROOT, TEMPLATE
from portal_tools.purchase_contracts.service import Rejected, uid
from portal_tools.purchase_contracts.workbooks import encode, digest
from portal_tools.purchase_contracts.integrations import Integrations
from portal_tools.purchase_contracts.stamps import configure_stamp, process_pending, stamp_pdf
from portal_tools.purchase_contracts.routes import create_blueprint
from portal_tools.dingtalk.notifier import DingTalkBotConfig


def pdf():
    writer=PdfWriter();writer.add_blank_page(width=595,height=842);stream=io.BytesIO();writer.write(stream);return stream.getvalue()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.PurchaseContractTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.s=self.f.service;self.store=self.f.store

    def call(self, actor, ident, action, **payload):
        c=self.s.detail(actor,ident)
        return self.s.lifecycle(actor,ident,{'revision':c['revision'],'action':action}|payload)

    def signed(self):
        ident=self.f.generate();self.f.approve(ident)
        with self.store.connect(True) as db:
            c=self.s.get_contract(db,ident);c['body']['stamped_file_id']=self.s._file(db,ident,'stamped','盖章.pdf',pdf())
            db.execute('UPDATE contracts SET body=? WHERE id=?',(encode(c['body']),ident))
            fid=self.s._file(db,ident,'returned','回签.pdf',pdf()); rid=uid()
            db.execute('INSERT INTO returns VALUES(?,?,?,?,?,?)',(rid,ident,1,'isolated-'+rid,encode({'files':[{'id':fid,'name':'回签.pdf'}]}),'pending'))
            db.execute("UPDATE contracts SET state='return_review' WHERE id=?",(ident,))
        self.f.command(self.f.buyer,ident,'confirm_return',return_id=rid,confirmed=True)
        with self.store.connect() as db: revision=self.s.contact_revision(db,'甲厂')
        self.s.upload_document(self.f.buyer,'甲厂','开票资料.pdf',pdf(),revision)
        return ident

    def request(self,ident,kind='deposit',amount='10'):
        self.call(self.f.buyer,ident,'payment_submit',token=uid(),kind=kind,amount=amount,expected_date='2026-11-30',note='核对后付款')
        return self.s.detail(self.f.buyer,ident)['payments'][0]

    def decision(self,actor,ident,p,action,**extra):
        return self.call(actor,ident,action,payment_id=p['id'],payment_revision=p['revision'],**extra)

    def test_timeline_keeps_approval_rounds_separate(self):
        from portal_tools.purchase_contracts.progress import timeline
        ident = self.f.generate()
        self.f.command(self.f.buyer, ident, 'submit', confirmed=True)
        self.f.command(self.f.first, ident, 'approve')
        self.f.command(self.f.second, ident, 'reject', note='重新核对')
        result = timeline(self.s.detail(self.f.buyer, ident))
        steps = {r['title']: r for r in result['steps']}
        self.assertTrue(steps['许恒亮初审']['at'])
        self.assertEqual(steps['严正或张颖春终审']['status'], '已退回')
        self.f.command(self.f.buyer, ident, 'regenerate')
        result = timeline(self.s.detail(self.f.buyer, ident))
        steps = {r['title']: r for r in result['steps']}
        self.assertEqual(steps['许恒亮初审']['at'], '')
        self.assertEqual(steps['采购确认并送审']['status'], '待采购确认')
        self.assertIn(('审批退回', 1), [(e['title'], e['version']) for e in result['history']])

    def test_second_reviewers_race_and_legacy_snapshot(self):
        ident=self.f.generate();self.f.command(self.f.buyer,ident,'submit',confirmed=True);self.f.command(self.f.first,ident,'approve')
        c=self.s.detail(self.f.buyer,ident)
        for actor in (self.f.admin,self.f.buyer,self.f.first):
            with self.assertRaises(Rejected):self.s.transition(actor,ident,{'revision':c['revision'],'action':'approve'})
        def act(actor):
            try: return self.s.transition(actor,ident,{'revision':c['revision'],'action':'approve'})
            except Rejected as exc:return exc.status
        with ThreadPoolExecutor(2) as pool: result=list(pool.map(act,[self.f.second,self.f.third]))
        self.assertCountEqual(result,['stamp_pending',409])
        # Existing two-person snapshot remains two-person after new roles configured.
        with self.store.connect(True) as db:
            c=self.s.get_contract(db,ident);c['body']['reviewers']=[4,5]
            db.execute("UPDATE contracts SET state='review2',body=? WHERE id=?",(encode(c['body']),ident))
        with self.assertRaises(Rejected):self.f.command(self.f.third,ident,'approve')
        self.f.command(self.f.second,ident,'approve')

    def test_supplier_snapshot_cross_buyers_duplicates_style_and_raw_backfill(self):
        rows=[plan(),plan(**{'厂商简称':'乙厂','产品编号':'OTHER'}),plan(),plan(**{'分配采购员':'采购乙','产品编号':'OLD'})]
        wb=load_workbook(io.BytesIO(workbook(rows)));ws=wb.active;ws.cell(1,15,'额外内容');ws.cell(2,15,'保留备注');ws['A2'].fill=PatternFill('solid',fgColor='00FF00');ws.column_dimensions['A'].width=29;ws.row_dimensions[5].height=36
        stream=io.BytesIO();wb.save(stream);wb.close();raw=stream.getvalue()
        self.s.import_plan(self.f.uploader,raw)
        with self.store.connect() as db: keys=[r[0] for r in db.execute("SELECT key FROM plans WHERE buyer='采购甲' AND supplier='甲厂'")]
        self.s.historical(self.f.buyer,keys);ident=self.s.generate(self.f.buyer,{'supplier':'甲厂','number':'SCOPE'})
        c=self.s.detail(self.f.buyer,ident);self.assertEqual(len(c['body']['rows']),2);self.assertEqual(c['body']['shipment_rows'],3)
        out=load_workbook(io.BytesIO((self.store.root/'files'/c['body']['shipment_file_id']).read_bytes()))
        self.assertEqual(out.active.max_row,4);self.assertEqual(out.active['O2'].value,'保留备注');self.assertEqual(out.active['A2'].fill.fgColor.rgb,'0000FF00');self.assertEqual(out.active.column_dimensions['A'].width,29);self.assertEqual(out.active.row_dimensions[4].height,36);out.close()
        with self.store.connect(True) as db:db.execute('DELETE FROM plan_sources')
        with self.assertRaisesRegex(Rejected,'完整原表'):self.f.command(self.f.buyer,ident,'regenerate')
        self.assertTrue(self.s.import_plan(self.f.uploader,raw)['duplicate'])
        self.f.command(self.f.buyer,ident,'regenerate')
        wb=load_workbook(io.BytesIO(raw));wb.active['O5']='另一采购员历史记录变化';stream=io.BytesIO();wb.save(stream);wb.close()
        result=self.s.import_plan(self.f.uploader,stream.getvalue());self.assertTrue(result['duplicate'])
        self.assertTrue(self.s.detail(self.f.buyer,ident)['body']['plan_changed'])

    def test_last_page_stamp_uses_buyer_area_below_dates(self):
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.lib.units import mm
        pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
        stream = io.BytesIO()
        page = canvas.Canvas(stream, pagesize=(595, 842))
        page.setFont('STSong-Light', 12)
        page.drawString(310, 600, '供方盖章：')
        page.drawString(40, 630, '签订日期：2026-11-23')
        page.drawString(40, 600, '需方盖章：')
        page.save()
        image = io.BytesIO(); Image.new('RGBA', (20, 20), 'red').save(image, format='PNG')
        config = dict(pages='last', x=180, y=10, width=30, height=30)
        with patch('portal_tools.purchase_contracts.stamps.canvas.Canvas.drawImage', autospec=True, side_effect=canvas.Canvas.drawImage) as draw:
            stamp_pdf(stream.getvalue(), image.getvalue(), config)
            self.assertEqual(draw.call_count, 1)
            self.assertAlmostEqual(draw.call_args.args[2], 105)
            self.assertAlmostEqual(draw.call_args.args[3], 600-10-30*mm)
        # Explicit page coordinates retain their configured meaning.
        with patch('portal_tools.purchase_contracts.stamps.canvas.Canvas.drawImage', autospec=True, side_effect=canvas.Canvas.drawImage) as draw:
            stamp_pdf(stream.getvalue(), image.getvalue(), config | dict(pages='1', x=20))
            self.assertAlmostEqual(draw.call_args.args[2], 20*mm)

    def test_real_stamp_dual_attachments_and_fixed_recipients(self):
        ident=self.f.generate();self.f.approve(ident)
        gateway=Mock();gateway.send_reply.return_value=SimpleNamespace(accepted_recipients=[])
        credentials=SimpleNamespace(account_email='it@orientgrow.com',authorization_code='test-only')
        integration=Integrations(self.s,DingTalkBotConfig(enabled=False),'https://example.com',lambda:(gateway,credentials))
        self.assertEqual(process_pending(integration),0)
        self.assertIn('待配置印章',self.s.detail(self.f.buyer,ident)['body']['processing_error'])
        img=io.BytesIO();Image.new('RGBA',(30,30),(255,0,0,180)).save(img,format='PNG')
        with self.store.connect() as db: revision=digest(self.s.settings(db))
        configure_stamp(self.s,self.f.admin,{'config_revision':revision,'pages':'last','x':'100','y':'180','width':'30','height':'30'},img.getvalue())
        source=self.store.root/'source.pdf';source.write_bytes(pdf())
        with patch('portal_tools.purchase_contracts.preview.preview_pdf',return_value=source):self.assertEqual(process_pending(integration),1)
        c=self.s.detail(self.f.buyer,ident)
        stamped=(self.store.root/'files'/c['body']['stamped_file_id']).read_bytes()
        self.assertNotEqual(stamped,pdf());self.assertIn('/XObject',PdfReader(io.BytesIO(stamped)).pages[0]['/Resources'])
        self.assertEqual(integration.send_pending(),1);self.assertEqual(integration.send_pending(),0)
        args=gateway.send_reply.call_args.kwargs
        self.assertEqual(len(args['attachments']),2)
        self.assertEqual(set(args['to']),{'supplier@example.com','sales1@orientgrow.com','sales2@orientgrow.com','person3@example.com','person4@example.com','person5@example.com','person7@example.com'})
        self.assertEqual(len(args['to']),len(set(args['to'])))
        with self.assertRaises(Rejected):stamp_pdf(pdf(),img.getvalue(),{'pages':'2','x':0,'y':0,'width':10,'height':10})

    def test_deposit_balance_payment_reject_resubmit_finance_manual_settlement(self):
        ident=self.signed()
        for kind, amount in [('full', '25'), ('balance','25'), ('deposit','25')]:
            with self.assertRaises(Rejected):self.request(ident,kind,amount)
        with self.assertRaises(Rejected):
            self.call(self.f.buyer,ident,'payment_submit',token=uid(),kind='deposit',amount='5',basis='percent',percent='30',expected_date='2026-11-30')
        p=self.request(ident)
        for actor in (self.f.first,self.f.admin,self.f.buyer):
            with self.assertRaises(Rejected):self.decision(actor,ident,p,'payment_approve')
        self.decision(self.f.third,ident,p,'payment_reject',note='请核实金额')
        p=self.s.detail(self.f.buyer,ident)['payments'][0]
        self.call(self.f.buyer,ident,'payment_resubmit',payment_id=p['id'],payment_revision=p['revision'],kind='deposit',amount='7.50',basis='percent',percent='30',expected_date='2026-11-30',note='已核实')
        p=self.s.detail(self.f.buyer,ident)['payments'][0];self.assertEqual(len(p['body']['history']),1)
        self.decision(self.f.second,ident,p,'payment_approve')
        with self.assertRaises(Rejected):self.decision(self.f.third,ident,p,'payment_reject',note='过期页面')
        p=self.s.detail(self.f.buyer,ident)['payments'][0]
        with self.assertRaises(Rejected):self.decision(self.f.admin,ident,p,'paid',confirmed='yes')
        with self.assertRaises(Rejected):self.decision(self.f.finance,ident,p,'paid',confirmed='yes',settle='yes')
        self.decision(self.f.finance,ident,p,'paid',confirmed='yes')
        with self.assertRaises(Rejected):self.decision(self.f.finance,ident,p,'paid',confirmed='yes')
        c=self.s.detail(self.f.buyer,ident);self.assertEqual(c['state'],'fulfillment');self.assertEqual(c['paid_total'],'7.50')
        self.call(self.f.buyer,ident,'ship',confirmed='yes')
        with self.assertRaises(Rejected):self.call(self.f.finance,ident,'settle',confirmed='yes')
        for kind,amount in [('deposit','1'),('full','25'),('balance','1')]:
            with self.assertRaises(Rejected):self.request(ident,kind,amount)
        p=self.request(ident,'balance','17.50');self.decision(self.f.third,ident,p,'payment_approve')
        with self.assertRaises(Rejected):self.call(self.f.finance,ident,'settle',confirmed='yes')
        p=self.s.detail(self.f.buyer,ident)['payments'][0];self.decision(self.f.finance,ident,p,'paid',confirmed='yes')
        self.call(self.f.finance,ident,'settle',confirmed='yes')
        c=self.s.detail(self.f.finance,ident);self.assertEqual(c['state'],'settled');self.assertEqual(c['paid_total'],'25.00')
        with self.assertRaises(Rejected):self.request(ident)

    def test_change_freezes_outstanding_then_requires_reapproval_preserves_paid(self):
        ident=self.signed();p=self.request(ident);self.decision(self.f.second,ident,p,'payment_approve')
        p=self.s.detail(self.f.buyer,ident)['payments'][0];self.decision(self.f.finance,ident,p,'paid',confirmed='yes')
        self.call(self.f.buyer,ident,'ship',confirmed='yes')
        unpaid=self.request(ident,'balance','15');self.decision(self.f.third,ident,unpaid,'payment_approve')
        self.s.import_plan(self.f.uploader,workbook([plan(**{'采购总价':'30','合同数量':'12'})]))
        c=self.s.detail(self.f.buyer,ident);self.assertTrue(c['body']['change_pending'])
        unpaid=c['payments'][0]
        with self.assertRaises(Rejected):self.decision(self.f.finance,ident,unpaid,'paid',confirmed='yes')
        with self.assertRaises(Rejected):self.request(ident)
        self.s.lifecycle(self.f.buyer,ident,{'revision':c['revision'],'action':'change_submit','resolution':'amendment','note':'线下有效补充协议'},('变更.pdf',pdf()))
        c=self.s.detail(self.f.buyer,ident);change=c['changes'][0]
        self.call(self.f.third,ident,'change_approve',change_id=change['id'],change_revision=change['revision'])
        c=self.s.detail(self.f.buyer,ident)
        self.assertEqual(c['paid_total'],'10.00');self.assertEqual(c['payments'][0]['state'],'rejected');self.assertFalse(c['body']['plan_changed'])
        self.assertEqual(c['body']['effective_change_id'],change['id']);self.assertEqual(c['body']['version'],1)
        # Identical reupload and unrelated supplier changes do not reopen the resolved case.
        self.s.import_plan(self.f.uploader,workbook([plan(**{'采购总价':'30','合同数量':'12'})]))
        self.assertFalse(self.s.detail(self.f.buyer,ident)['body']['plan_changed'])

    def test_payment_receipts_upload_preview_and_previous_payment_summary(self):
        ident=self.signed(); p=self.request(ident)
        self.decision(self.f.second,ident,p,'payment_approve')
        actor=[self.f.finance]
        app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='isolated-test'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.f.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client(); path='/purchase-contracts/contracts/'+ident
        self.assertEqual(client.get(path).status_code,200)
        with client.session_transaction() as session: csrf=session['purchase_contracts_csrf']
        c=self.s.detail(self.f.finance,ident);p=c['payments'][0]
        stream=io.BytesIO();Image.new('RGB',(40,20),'white').save(stream,format='PNG');image=stream.getvalue()
        payload={'action':'payment_receipt','revision':c['revision'],'payment_id':p['id'],'payment_revision':p['revision'],'csrf_token':csrf}
        result=client.post(path+'/workflow',data=payload|{'file':(io.BytesIO(image),'付款凭证.png')},follow_redirects=True)
        self.assertEqual(result.status_code,200)
        c=self.s.detail(self.f.finance,ident);p=c['payments'][0]
        self.assertEqual(p['state'],'approved');self.assertEqual(c['paid_total'],'0.00')
        receipt=p['body']['receipts'][0];preview='/purchase-contracts/files/'+receipt['file_id']+'/preview'
        self.assertIn('<img src="'+preview, result.text)
        response=client.get(preview);self.assertEqual(response.mimetype,'image/png');self.assertEqual(response.data,image)
        actor[0]=self.f.other;self.assertEqual(client.get(preview).status_code,403)
        actor[0]=self.f.buyer;self.assertEqual(client.get(preview).status_code,200)
        self.decision(self.f.finance,ident,p,'paid',confirmed='yes')
        self.call(self.f.buyer,ident,'ship',confirmed='yes')
        balance=self.request(ident,'balance','15');self.decision(self.f.second,ident,balance,'payment_approve')
        actor[0]=self.f.finance;page=client.get(path).text
        left=page.split('aria-label="付款核对"',1)[1].split('</section>',1)[0]
        self.assertIn('已付款 · 定金 · 10.00',left);self.assertIn('15.00',left);self.assertIn(preview,left)
        c=self.s.detail(self.f.finance,ident);balance=c['payments'][0]
        self.decision(self.f.finance,ident,balance,'paid',confirmed='yes',settle='yes')
        # Backfill a legacy paid receipt after settlement without changing paid totals/state.
        c=self.s.detail(self.f.finance,ident);balance=c['payments'][0]
        self.s.lifecycle(self.f.finance,ident,{'action':'payment_receipt','revision':c['revision'],'payment_id':balance['id'],'payment_revision':balance['revision']},('尾款.png',image))
        c=self.s.detail(self.f.finance,ident)
        self.assertEqual(c['state'],'settled');self.assertEqual(c['paid_total'],'25.00')
        self.assertEqual(len(c['payments'][1]['body']['receipts']),1)
        self.assertEqual(len(c['payments'][0]['body']['receipts']),1)

    def test_payment_receipts_reject_wrong_role_state_file_and_stale_forms(self):
        ident=self.signed();p=self.request(ident)
        stream=io.BytesIO();Image.new('RGB',(2,2)).save(stream,format='PNG');image=stream.getvalue()
        def upload(actor,attachment=('凭证.png',image),payment_revision=None):
            c=self.s.detail(self.f.finance,ident);payment=c['payments'][0]
            return self.s.lifecycle(actor,ident,{'action':'payment_receipt','revision':c['revision'],'payment_id':payment['id'],'payment_revision':payment['revision'] if payment_revision is None else payment_revision},attachment)
        with self.assertRaises(Rejected):upload(self.f.finance)
        self.decision(self.f.second,ident,p,'payment_approve')
        for actor in (self.f.admin,self.f.buyer,self.f.second):
            with self.assertRaises(Rejected):upload(actor)
        for attachment in (None,('x.pdf',pdf()),('x.png',b'bad image'),('x.jpg',image),('x.png',b'x'*(20*1024*1024+1))):
            with self.assertRaises(Rejected):upload(self.f.finance,attachment)
        stale=self.s.detail(self.f.finance,ident)['payments'][0]['revision']
        upload(self.f.finance)
        with self.assertRaises(Rejected):upload(self.f.finance,payment_revision=stale)
        c=self.s.detail(self.f.finance,ident)
        self.assertEqual(len(c['payments'][0]['body']['receipts']),1);self.assertEqual(c['paid_total'],'0.00')

    def test_migration_no_inferred_shipping_or_payment_and_role_routes(self):
        ident=self.signed()
        with self.store.connect(True) as db:
            db.execute("DELETE FROM migrations WHERE name='fulfillment-v1'")
            db.execute("UPDATE contracts SET state='complete' WHERE id=?",(ident,))
        self.store.initialize();self.store.initialize()
        c=self.s.detail(self.f.buyer,ident);self.assertEqual(c['state'],'fulfillment');self.assertFalse(c['body'].get('shipped_at'));self.assertEqual(c['payments'],[])
        actor=[self.f.finance];app=Flask(__name__,static_folder=str(ROOT/'static'));app.secret_key='isolated-test'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.store,lambda:self.f.users,lambda:actor[0],TEMPLATE,lambda:{}));client=app.test_client()
        self.assertEqual(client.get('/purchase-contracts/finance').status_code,200)
        self.assertEqual(client.get('/purchase-contracts/approvals').status_code,403)
        self.assertEqual(client.get('/purchase-contracts/contracts/'+ident).status_code,200)
        actor[0]=self.f.third;self.assertEqual(client.get('/purchase-contracts/approvals').status_code,200)
        actor[0]=self.f.admin;self.assertEqual(client.get('/purchase-contracts/approvals').status_code,403);self.assertEqual(client.get('/purchase-contracts/finance').status_code,403)
        actor[0]=self.f.buyer;self.assertEqual(client.get('/purchase-contracts/finance').status_code,403)
        self.assertEqual(client.post('/purchase-contracts/contracts/'+ident+'/workflow',data={'action':'ship'}).status_code,403)
        self.assertIn('开票资料',client.get('/purchase-contracts/suppliers?supplier=甲厂').text)

    def test_missing_email_snapshot_and_documents_block_before_actions(self):
        ident=self.f.generate()
        with self.store.connect(True) as db:
            settings=self.s.settings(db);settings['emails'].pop('7')
            db.execute('UPDATE settings SET body=? WHERE id=1',(encode(settings),))
        with self.assertRaisesRegex(Rejected,'张颖春'):self.f.command(self.f.buyer,ident,'submit',confirmed=True)
        with self.store.connect(True) as db:
            settings['emails']['7']='person7@example.com';db.execute('UPDATE settings SET body=? WHERE id=1',(encode(settings),))
        self.f.command(self.f.buyer,ident,'submit',confirmed=True)
        with self.store.connect(True) as db:
            settings['emails']['3']='changed@example.com';db.execute('UPDATE settings SET body=? WHERE id=1',(encode(settings),))
        self.assertIn('person3@example.com',self.s.detail(self.f.buyer,ident)['recipients'])
        with self.assertRaises(Rejected):self.request(ident)

    def test_payment_approval_race_and_receiving_account_snapshot(self):
        ident=self.signed();p=self.request(ident);c=self.s.detail(self.f.buyer,ident)
        def act(actor):
            try:
                self.s.lifecycle(actor,ident,{'revision':c['revision'],'action':'payment_approve','payment_id':p['id'],'payment_revision':p['revision']});return 'approved'
            except Rejected as exc:return exc.status
        with ThreadPoolExecutor(2) as pool: result=list(pool.map(act,[self.f.second,self.f.third]))
        self.assertCountEqual(result,['approved',409])
        self.s.save_contacts(self.f.buyer,[self.f.contact|{'account':'NEW-ACCOUNT'}])
        p=self.s.detail(self.f.buyer,ident)['payments'][0]
        self.assertEqual(p['body']['account']['account'],'已填写')
        self.decision(self.f.finance,ident,p,'paid',confirmed='yes')
        self.assertEqual(self.s.detail(self.f.finance,ident)['paid_total'],'10.00')

    def test_new_change_invalidates_pending_verification_and_paid_settle_atomic(self):
        ident=self.signed();self.call(self.f.buyer,ident,'ship',confirmed='yes');p=self.request(ident,'full','25')
        self.decision(self.f.third,ident,p,'payment_approve')
        p=self.s.detail(self.f.buyer,ident)['payments'][0]
        self.decision(self.f.finance,ident,p,'paid',confirmed='yes',settle='yes')
        self.assertEqual(self.s.detail(self.f.finance,ident)['state'],'settled')
        self.s.import_plan(self.f.uploader,workbook([plan(**{'采购总价':'30','合同数量':'12'})]))
        c=self.s.detail(self.f.buyer,ident);self.assertEqual(c['state'],'fulfillment');self.assertEqual(c['paid_total'],'25.00')
        self.s.lifecycle(self.f.buyer,ident,{'revision':c['revision'],'action':'change_submit','resolution':'original','note':'保留原合同'},('依据.pdf',pdf()))
        c=self.s.detail(self.f.buyer,ident);change=c['changes'][0]
        self.s.import_plan(self.f.uploader,workbook([plan(**{'采购总价':'35','合同数量':'14'})]))
        with self.assertRaisesRegex(Rejected,'再次变化'):
            self.call(self.f.second,ident,'change_approve',change_id=change['id'],change_revision=change['revision'])
        self.assertTrue(self.s.detail(self.f.buyer,ident)['body']['change_pending'])

    def test_change_before_send_cancels_pending_delivery_and_allows_new_review(self):
        ident=self.f.generate();self.f.approve(ident)
        with self.store.connect() as db:
            c=self.s.get_contract(db,ident);source=db.execute('SELECT hash FROM files WHERE id=?',(c['body']['file_id'],)).fetchone()[0]
        integration=Integrations(self.s,DingTalkBotConfig(enabled=False),'https://example.com')
        integration.accept_stamped_pdf(ident,1,pdf(),source)
        self.s.import_plan(self.f.uploader,workbook([plan(**{'合同数量':'12','采购总价':'30'})]))
        c=self.s.detail(self.f.buyer,ident);self.assertEqual(c['state'],'rejected');self.assertFalse(c['body'].get('change_pending'))
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT state FROM mail_jobs').fetchone()[0],'cancelled')
        self.f.command(self.f.buyer,ident,'regenerate')
        self.assertEqual(self.s.detail(self.f.buyer,ident)['body']['version'],2)
        self.f.approve(ident)

    def test_notification_requires_real_binding_and_never_mentions_plain_name(self):
        with self.store.connect(True) as db:self.s.event(db,1,'隔离审批通知',targets=[5,7])
        self.f.second['dingtalk_userid']='严正';self.f.third['dingtalk_userid']='张颖春'
        integration=Integrations(self.s,DingTalkBotConfig(webhook='https://example.com/robot'),'https://example.com')
        with patch('portal_tools.purchase_contracts.integrations.send_markdown_message') as send:
            self.assertEqual(integration.notify(),0);send.assert_not_called()
        with self.store.connect(True) as db:
            row=db.execute('SELECT status,error FROM outbox').fetchone()
            self.assertEqual(row['status'],'failed');self.assertIn('普通姓名',row['error'])
            db.execute('UPDATE outbox SET next_attempt=0')
        self.f.second['dingtalk_userid']='isolated-user-5';self.f.third['dingtalk_userid']='isolated-user-7'
        with patch('portal_tools.purchase_contracts.integrations.send_markdown_message',return_value=SimpleNamespace(status='sent')) as send:
            self.assertEqual(integration.notify(),1)
            self.assertEqual(set(send.call_args.kwargs['at_user_ids']),{'isolated-user-5','isolated-user-7'})
