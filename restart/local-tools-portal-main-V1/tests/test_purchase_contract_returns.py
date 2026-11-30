import io
import json
import unittest
from unittest.mock import patch
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from tests.test_purchase_contract_lifecycle import pdf
from tests import test_purchase_contracts as fixtures
from tests.test_purchase_contracts import ROOT, TEMPLATE
from portal_tools.purchase_contracts.routes import create_blueprint
from portal_tools.purchase_contracts.service import Rejected
from portal_tools.purchase_contracts.workbooks import encode
from portal_tools.purchase_contracts.workspace import document_files
from portal_tools.purchase_contracts.progress import timeline


class ReturnTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.PurchaseContractTests(); self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.s = self.f.service
        self.ident = self.f.generate(); self.f.approve(self.ident)
        with self.f.store.connect(True) as db:
            c = self.s.get_contract(db, self.ident)
            c['body']['stamped_file_id'] = self.s._file(db, self.ident, 'stamped', '我方.pdf', pdf())
            db.execute("UPDATE contracts SET state='waiting_return',body=? WHERE id=?", (encode(c['body']), self.ident))

    def detail(self): return self.s.detail(self.f.buyer, self.ident)

    def upload(self, actor=None, attachments=None, **overrides):
        c = self.detail()
        args = dict(revision=c['revision'], version=c['body']['version'], note='微信回签') | overrides
        return self.s.upload_return(actor or self.f.buyer, self.ident,
            attachments if attachments is not None else [('回签.pdf', pdf())], **args)

    def test_upload_confirm_and_supplement_preserve_fulfillment(self):
        rid = self.upload(attachments=[('../../回签.pdf', pdf()), ('第二页.pdf', pdf())])
        c = self.detail(); self.assertEqual(c['state'], 'return_review'); self.assertNotIn('confirmed_return', c['body'])
        self.assertEqual(c['returns'][0]['body']['files'][0]['name'], '回签.pdf')
        self.assertEqual(c['returns'][0]['body']['uploaded_by'], self.f.buyer['id'])
        self.f.command(self.f.buyer, self.ident, 'confirm_return', return_id=rid, confirmed=True)
        with self.f.store.connect(True) as db:
            c = self.s.get_contract(db,self.ident); c['body'].update(shipped_at='2026-11-23', settled_at='2026-11-23')
            db.execute("UPDATE contracts SET state='settled',body=? WHERE id=?", (encode(c['body']),self.ident))
        extra = self.upload()
        self.assertEqual(self.detail()['body']['confirmed_return'], rid)
        self.f.command(self.f.buyer,self.ident,'confirm_return',return_id=extra,confirmed=True)
        c = self.detail(); self.assertEqual(c['state'],'settled'); self.assertEqual(c['body']['shipped_at'],'2026-11-23')
        self.assertEqual(c['body']['confirmed_return'],extra); self.assertEqual(len(c['returns']),2)
        selected = next(d for d in document_files(c) if d['active'])
        self.assertEqual(selected['id'],c['returns'][0]['body']['files'][0]['id'])
        self.assertEqual(selected['label'],'回签合同（已确认）')
        receipt_step=next(row for row in timeline(c)['steps'] if row['title']=='供应商回传签章件')
        self.assertEqual(receipt_step['note'],'采购手动上传')
        pending=self.upload()
        self.f.command(self.f.buyer,self.ident,'reject_return',return_id=pending,note='不清晰')
        self.assertEqual(self.detail()['state'],'settled')
        self.assertEqual(self.detail()['body']['confirmed_return'],extra)

    def test_permissions_revision_versions_invalid_files_and_rollback(self):
        for actor in (self.f.admin,self.f.first,self.f.other):
            with self.assertRaises(Rejected): self.upload(actor)
        for args in ({'revision':0},{'version':2}):
            with self.assertRaises(Rejected): self.upload(**args)
        for files in ([], [('bad.pdf',b'not a pdf')], [('script.html',b'<script>')], [('x.pdf',pdf())]*11,
                      [('x.pdf',b'x'*(20*1024*1024+1))], [('x.pdf',pdf()),('bad.png',b'bad')]):
            with self.assertRaises(Rejected): self.upload(attachments=files)
        before = set((self.f.store.root/'files').iterdir())
        with patch.object(self.s, 'event', side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError): self.upload()
        self.assertEqual(before,set((self.f.store.root/'files').iterdir()))
        self.assertEqual(self.detail()['returns'],[])
        revision=self.detail()['revision']; self.upload(revision=revision)
        with self.assertRaises(Rejected): self.upload(revision=revision)
        self.assertEqual(len(self.detail()['returns']),1)

    def test_preview_excludes_old_rejected_returns(self):
        rid=self.upload(); self.f.command(self.f.buyer,self.ident,'reject_return',return_id=rid,note='无供应商章')
        self.assertFalse(any('回签合同' in d['label'] for d in document_files(self.detail())))
        rid=self.upload()
        with self.f.store.connect(True) as db: db.execute('UPDATE returns SET version=0 WHERE id=?',(rid,))
        self.assertFalse(any('回签合同' in d['label'] for d in document_files(self.detail())))
        with self.assertRaises(Rejected): self.f.command(self.f.buyer,self.ident,'confirm_return',return_id=rid,confirmed=True)

    def test_route_csrf_file_access_and_complete_sidebar(self):
        actor=[self.f.buyer]; app=Flask(__name__,static_folder=str(ROOT/'static')); app.secret_key='test-only'
        app.jinja_loader=ChoiceLoader([DictLoader({'_auth_bar.html':'','_favicon.html':''}),FileSystemLoader(str(ROOT/'templates'))])
        app.register_blueprint(create_blueprint(self.f.store,lambda:self.f.users,lambda:actor[0],TEMPLATE,lambda:{}))
        client=app.test_client(); path='/purchase-contracts/contracts/'+self.ident
        html=client.get(path).text
        side=html.split('<aside class="pc-review-panel">')[1].split('</aside>')[0]
        for label in ('供应商回传签章件','采购确认有效回签','整份合同出货确认','李珊珊确认付款','财务确认全部结清'):
            self.assertIn(label,side)
        self.assertEqual(client.post(path+'/returns/upload').status_code,403)
        with client.session_transaction() as sess: token=sess['purchase_contracts_csrf']
        c=self.detail()
        data=dict(csrf_token=token,revision=c['revision'],version=1,files=(io.BytesIO(pdf()),'回签.pdf'))
        self.assertEqual(client.post(path+'/returns/upload',data=data).status_code,302)
        c=self.detail(); fid=c['returns'][0]['body']['files'][0]['id']
        html=client.get(path).text
        self.assertIn('回签合同（待确认）',html)
        self.assertIn('src="/purchase-contracts/files/'+fid+'/preview#',html)
        self.assertEqual(client.get('/purchase-contracts/files/'+fid).status_code,200)
        actor[0]=self.f.other
        self.assertEqual(client.get('/purchase-contracts/files/'+fid).status_code,403)
        self.assertEqual(client.post(path+'/returns/upload',data=dict(csrf_token=token,revision=c['revision'],version=1,files=(io.BytesIO(pdf()),'回签.pdf'))).status_code,403)

    def test_draft_cannot_upload_or_confirm_missing_file(self):
        with self.f.store.connect(True) as db: db.execute("UPDATE contracts SET state='review' WHERE id=?",(self.ident,))
        with self.assertRaises(Rejected): self.upload()
        with self.f.store.connect(True) as db: db.execute("UPDATE contracts SET state='waiting_return' WHERE id=?",(self.ident,))
        rid=self.upload(); c=self.detail(); fid=c['returns'][0]['body']['files'][0]['id']
        (self.f.store.root/'files'/fid).unlink()
        with self.assertRaises(Rejected): self.f.command(self.f.buyer,self.ident,'confirm_return',return_id=rid,confirmed=True)
        self.assertEqual(self.detail()['state'],'return_review')
