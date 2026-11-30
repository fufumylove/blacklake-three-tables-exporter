"""Contract fulfillment, payment approvals and immutable supporting records."""
import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from portal_tools.product_workflow.permissions import internal
from .workbooks import encode
from .payment_plan import KINDS, summarize, request_amount

ROLE_NAMES = {'reviewer1_id':'许恒亮','reviewer2_id':'严正','reviewer3_id':'张颖春','finance_id':'李珊珊'}
PAYMENT_LABELS = {'review':'待领导审批','rejected':'退回采购核对','approved':'待财务付款','paid':'本次已付款'}


class Workflow:
    def is_finance(self, actor, settings):
        return internal(actor) and actor['id']==settings.get('finance_id') and actor.get('display_name')=='李珊珊'

    def second_reviewers(self, settings):
        from .service import Rejected
        ids=[settings.get(k) for k in ('reviewer2_id','reviewer3_id')]
        if not all(ids): raise Rejected('请管理员绑定严正、张颖春的本人账号。')
        return ids

    def stage_reviewers(self, c):
        reviewers=c['body'].get('reviewers',[])
        return reviewers[:1] if c['state']=='review1' else (reviewers[1:] if c['state']=='review2' else [])

    def recipient_list(self, db, c):
        from .service import addresses
        s=self.settings(db); emails=s.get('emails',{})
        fields=[('供应商',c['body']['contact'].get('supplier_email',''))]
        fields += [(name,emails.get(str(s.get(key)),'')) for key,name in ROLE_NAMES.items() if key!='finance_id']
        fields.append(('采购员',emails.get(str(c['owner']),'')))
        missing=[name for name,value in fields if not value]
        recipients=['sales1@orientgrow.com','sales2@orientgrow.com']
        for _,value in fields: recipients+=addresses(value)
        recipients+=addresses(c['body']['contact'].get('cc',''))
        recipients=list(dict.fromkeys(recipients))
        if len(recipients)>20: missing.append('收件人数超过 20 个')
        return recipients,missing

    def require_file(self, db, ident, kind=None, contract_id=None):
        from .service import Rejected
        row=db.execute('SELECT * FROM files WHERE id=?',(ident or '',)).fetchone()
        if not row or (kind and row['kind']!=kind) or (contract_id is not None and row['contract_id']!=contract_id):
            raise Rejected('必需附件缺失，请负责人补齐。')
        path=self.store.root/'files'/row['id']
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=row['hash']:
            raise Rejected('附件缺失或校验不一致，请负责人核实。')
        return dict(row)

    def archive_source(self, db, actor, content, import_id, hashes):
        from .service import now
        rawhash=hashlib.sha256(content).hexdigest()
        last=db.execute('SELECT * FROM plan_sources ORDER BY id DESC LIMIT 1').fetchone()
        if last and json.loads(last['body'])['raw_hash']==rawhash: return
        file_id=self._file(db,'','plan_source',f'采购计划原表-{import_id}.xlsx',content)
        source_id=db.execute('INSERT INTO plan_sources(import_id,file_id,body,created) VALUES(?,?,?,?)',
            (import_id,file_id,encode({'raw_hash':rawhash,'suppliers':hashes}),now())).lastrowid
        for row in db.execute("SELECT * FROM contracts WHERE state!='cancelled'").fetchall():
            body=json.loads(row['body'])
            if body.get('shipment_hash') and body.get('reviewed_source_hash',body['shipment_hash'])!=hashes.get(row['supplier']):
                # A supplier's other buyers/history also affects this attachment.
                self._mark_changed(db,row['id'],actor['id'])
        self.event(db,actor['id'],'完整采购原表已存档',body={'source_id':source_id,'import_id':import_id})

    def attach_shipment(self, db, ident, supplier, body):
        from .service import Rejected
        from .shipments import inspect_source
        source=db.execute('SELECT * FROM plan_sources ORDER BY id DESC LIMIT 1').fetchone()
        if not source: raise Rejected('历史导入缺少完整原表，请总表上传人重新上传；相同内容不会重复产生待办。')
        file=self.require_file(db,source['file_id'],'plan_source')
        content,fp,count=inspect_source((self.store.root/'files'/file['id']).read_bytes(),supplier)
        file_id=self._file(db,ident,'shipment',f'供应商出运明细-v{body["version"]}.xlsx',content)
        body.update(shipment_file_id=file_id,shipment_hash=fp,source_id=source['id'],shipment_rows=count)

    def validate_attachment_current(self, db, c):
        from .service import Rejected
        body=c['body']
        self.require_file(db,body.get('shipment_file_id'),'shipment',c['id'])
        latest=db.execute('SELECT body FROM plan_sources ORDER BY id DESC LIMIT 1').fetchone()
        if not latest or json.loads(latest['body'])['suppliers'].get(c['supplier'])!=body.get('shipment_hash'):
            raise Rejected('出运明细已受总表更新影响，请重新生成并核对合同和附件。')

    def supplier_documents(self, db, supplier):
        return [dict(r) for r in db.execute('SELECT d.*,f.name FROM supplier_documents d JOIN files f ON f.id=d.file_id WHERE supplier=? ORDER BY d.created DESC',(supplier,))]

    def upload_document(self, actor, supplier, name, content, expected):
        from .service import Rejected, now, uid
        self.validate_document(name,content)
        with self.store.connect(True) as db:
            if not self.allowed(actor,db): raise Rejected('无权维护供应商资料。',403)
            contact=self._contact(db,actor['id'],supplier)
            if self.contact_revision(db,supplier)!=expected: raise Rejected('供应商资料已变化，请刷新后重新上传。',409)
            ident=uid(); file_id=self._file(db,'','billing',Path(name.replace('\\','/')).name,content)
            db.execute('INSERT INTO supplier_documents VALUES(?,?,?,?,?)',(ident,supplier,file_id,actor['id'],now()))
            self.event(db,actor['id'],'供应商开票资料已存档',body={'supplier':supplier,'file_id':file_id})

    def validate_document(self, name, content):
        from .service import Rejected
        if not content or len(content)>20*1024*1024 or Path(name).suffix.lower() not in ('.pdf','.xlsx','.png','.jpg','.jpeg'):
            raise Rejected('依据文件请使用 PDF、Excel 或图片，大小不超过 20 MB。')
        if Path(name).suffix.lower()=='.xlsx':
            from .workbooks import safe_archive
            with safe_archive(content): pass
        elif Path(name).suffix.lower()=='.pdf':
            from io import BytesIO
            from pypdf import PdfReader
            try:
                reader=PdfReader(BytesIO(content))
                if reader.is_encrypted or not len(reader.pages): raise ValueError()
            except Exception: raise Rejected('PDF 文件无法读取。') from None
        else:
            from io import BytesIO
            from PIL import Image
            try:
                with Image.open(BytesIO(content)) as img: img.verify()
            except Exception: raise Rejected('图片无法读取。') from None

    def can_upload_return(self, actor, c):
        return (internal(actor) and actor['id'] == c['owner'] and
                not c['body'].get('deleted_at') and not c['body'].get('q8_id') and
                bool(c['body'].get('stamped_file_id')) and
                c['state'] in ('waiting_return', 'return_review', 'fulfillment', 'settled'))

    def upload_return(self, actor, ident, attachments, revision, version, note=''):
        from .service import Rejected, now, uid
        if not attachments or len(attachments) > 10:
            raise Rejected('请选择回签文件，每次最多 10 个。')
        if sum(len(content) for _, content in attachments) > 20 * 1024 * 1024:
            raise Rejected('回签文件总大小不能超过 20 MB。')
        with self.store.connect(True) as db:
            c = self.get_contract(db, ident)
            if not self.allowed(actor, db) or not self.can_upload_return(actor, c):
                raise Rejected('仅本合同采购员可在等待回签或后续阶段补传回签文件。', 403)
            if revision != c['revision'] or version != c['body']['version']:
                raise Rejected('合同已更新，请刷新后重新上传。', 409)
            self.require_file(db, c['body']['stamped_file_id'], 'stamped', ident)
            prepared = []
            for name, content in attachments:
                name = Path(name.replace('\\', '/')).name[:180]
                if not name or any(ord(ch) < 32 for ch in name):
                    raise Rejected('回签文件名无效。')
                self.validate_document(name, content)
                prepared.append((name, content))
            files = [{'id': self._file(db, ident, 'returned', name, content), 'name': name}
                     for name, content in prepared]
            rid = uid()
            body = dict(source_kind='manual', uploaded_by=actor['id'],
                        uploader=actor.get('display_name') or actor['username'],
                        received=now(), files=files, note=str(note).strip()[:4000])
            db.execute('INSERT INTO returns VALUES(?,?,?,?,?,?)',
                       (rid, ident, version, 'manual:' + rid, encode(body), 'pending'))
            state = 'return_review' if c['state'] == 'waiting_return' else c['state']
            db.execute('UPDATE contracts SET state=?,revision=revision+1 WHERE id=?', (state, ident))
            self.event(db, actor['id'], '采购手动上传回签文件，待确认', ident,
                       {'version': version, 'return_id': rid, 'note': body['note']})
            return rid

    def payment_snapshot(self, db, c):
        from .service import Rejected
        contact=self._contact(db,c['owner'],c['supplier'])
        names={'full':'供应商全称','tax':'税号','bank':'开户银行','account_holder':'收款户名','account':'银行账号'}
        missing=[label for key,label in names.items() if not contact.get(key)]
        docs=self.supplier_documents(db,c['supplier'])
        if not docs: missing.append('开票资料附件')
        if missing: raise Rejected('请先补齐共享供应商资料：'+'、'.join(missing))
        for d in docs: self.require_file(db,d['file_id'],'billing')
        return {key:contact[key] for key in names}|{'documents':docs}

    def fulfillment_ready(self, db, c):
        from .service import Rejected
        b=c['body']
        if b.get('deleted_at') or c['state'] not in ('fulfillment','settled') or not b.get('confirmed_return'):
            raise Rejected('请先由采购确认有效签章回传并留档。')
        if b.get('amendment_pending'): raise Rejected('合同变更待生效，付款和出货暂停，请先处理变更。')
        if b.get('plan_changed') or b.get('change_pending'): raise Rejected('合同变更尚未核实，付款暂停。')
        if c['state']=='settled': raise Rejected('合同已全部结清。',409)
        self.require_file(db,b.get('file_id'),'generated',c['id'])
        self.require_file(db,b.get('stamped_file_id'),'stamped',c['id'])
        ret=db.execute("SELECT body FROM returns WHERE id=? AND contract_id=? AND status='confirmed'",(b['confirmed_return'],c['id'])).fetchone()
        if not ret: raise Rejected('有效回签记录缺失。')
        files=json.loads(ret['body']).get('files',[])
        if not files: raise Rejected('有效回签附件缺失。')
        for f in files: self.require_file(db,f['id'],'returned',c['id'])

    def payment_records(self, db, ident):
        rows = db.execute('SELECT * FROM payments WHERE contract_id=? ORDER BY rowid DESC', (ident,))
        return [dict(row) | {'body': json.loads(row['body'])} for row in rows]

    def settlement_ready(self, db, c, excluding=''):
        from .service import Rejected
        self.fulfillment_ready(db,c)
        if Decimal(c['body'].get('amendment_overpaid','0')) > 0: raise Rejected('存在变更多付金额，须核对退款或抵扣；测试版暂不支持该登记。')
        if not c['body'].get('shipped_at'): raise Rejected('须采购确认整份合同已出货，才可全部结清。')
        if db.execute("SELECT 1 FROM payments WHERE contract_id=? AND id!=? AND state IN ('approved','review')",(c['id'],excluding)).fetchone():
            raise Rejected('还有未完成的付款申请，不能全部结清。')
        if not db.execute("SELECT 1 FROM payments WHERE contract_id=? AND (state='paid' OR id=?)",(c['id'],excluding)).fetchone():
            raise Rejected('尚无已确认付款，请先确认本次已付款。')

        payments = self.payment_records(db, c['id'])
        for payment in payments:
            if payment['id'] == excluding:
                payment['state'] = 'paid'
        if summarize(c, payments)['balance'] > 0:
            raise Rejected('合同还有剩余应付金额，请先完成尾款。')

    def lifecycle(self, actor, ident, payload, attachment=None):
        from .service import Rejected, now, uid
        action=payload.get('action'); note=str(payload.get('note','')).strip()[:4000]
        with self.store.connect(True) as db:
            c=self.get_contract(db,ident); b=c['body']; s=self.settings(db)
            if not self.readable(actor,c,db): raise Rejected('无权访问合同。',403)
            if b.get('deleted_at'): raise Rejected('合同已删除。',409)
            if payload.get('revision')!=c['revision']: raise Rejected('合同进度已变化，请刷新后操作。',409)
            targets=[c['owner']]; event={}; state=c['state']
            if action=='ship':
                if actor['id']!=c['owner']: raise Rejected('仅本合同采购员可以确认出货。',403)
                self.fulfillment_ready(db,c)
                if b.get('shipped_at'): raise Rejected('已记录出货，请勿重复提交。',409)
                if payload.get('confirmed')!='yes': raise Rejected('请勾选确认整份合同已出货。')
                b.update(shipped_at=now(),shipped_by=actor['id']); kind='采购确认整份合同已出货'
            elif action in ('payment_submit','payment_resubmit'):
                if actor['id']!=c['owner']: raise Rejected('仅本合同采购员可以申请付款。',403)
                self.fulfillment_ready(db,c)
                paykind=payload.get('kind')
                plan = summarize(c, self.payment_records(db, ident))
                if plan['resubmit_only'] and action == 'payment_submit':
                    raise Rejected('请修改已退回的付款申请后重新送审。')
                try:
                    amounts = request_amount(payload, plan)
                except ValueError as exc:
                    raise Rejected(str(exc)) from None
                try:
                    expected = date.fromisoformat(str(payload.get('expected_date',''))).isoformat()
                except ValueError:
                    raise Rejected('请填写有效的期望付款日期。') from None
                reviewers=self.second_reviewers(s)
                if not s.get('finance_id'): raise Rejected('请管理员先绑定李珊珊的财务账号。')
                effective=b.get('effective_change_id')
                if effective:
                    change=db.execute("SELECT body FROM changes WHERE id=? AND contract_id=? AND state='approved'",(effective,ident)).fetchone()
                    if not change: raise Rejected('有效变更文件记录缺失。')
                    self.require_file(db,json.loads(change['body'])['file_id'],'change_evidence',ident)
                data={'kind':paykind,**amounts,'expected_date':expected,'note':note,
                      'account':self.payment_snapshot(db,c),'reviewers':reviewers,'finance_id':s['finance_id'],
                      'submitted_at':now(),'submitted_by':actor['id'],'contract_version':b['version'],
                      'effective_change_id':b.get('effective_change_id','')}
                if action=='payment_resubmit':
                    p=db.execute('SELECT * FROM payments WHERE id=? AND contract_id=?',(payload.get('payment_id'),ident)).fetchone()
                    if not p or p['state']!='rejected' or p['revision']!=int(payload.get('payment_revision') or 0): raise Rejected('付款申请已变化，请刷新。',409)
                    old=json.loads(p['body']); data['history']=old.get('history',[])+[{k:v for k,v in old.items() if k!='history'}]
                    pid=p['id']; db.execute("UPDATE payments SET state='review',revision=revision+1,body=? WHERE id=?",(encode(data),pid))
                else:
                    token=str(payload.get('token',''))
                    if not re.fullmatch('[a-f0-9]{32}',token): raise Rejected('表单已失效，请刷新。')
                    if db.execute('SELECT 1 FROM payments WHERE token=?',(token,)).fetchone(): raise Rejected('本次申请已提交，请勿重复提交。',409)
                    pid=uid(); db.execute('INSERT INTO payments VALUES(?,?,?,?,?,?)',(pid,ident,'review',1,token,encode(data)))
                targets=reviewers; event={'payment_id':pid,'amount':data['amount']}; kind='付款申请已送审'
            elif action in ('payment_approve','payment_reject','paid'):
                p=db.execute('SELECT * FROM payments WHERE id=? AND contract_id=?',(payload.get('payment_id'),ident)).fetchone()
                if not p or p['revision']!=int(payload.get('payment_revision') or 0): raise Rejected('付款申请已更新，请刷新。',409)
                data=json.loads(p['body'])
                self.fulfillment_ready(db,c)
                if action=='paid':
                    if not self.is_finance(actor,s) or actor['id']!=data['finance_id']: raise Rejected('仅指定财务李珊珊可以确认实际付款。',403)
                    if p['state']!='approved': raise Rejected('本次申请未待付款或已经确认，请刷新。',409)
                    if payload.get('confirmed')!='yes': raise Rejected('请确认已在线下完成本次付款。')
                    for doc in data['account']['documents']: self.require_file(db,doc['file_id'],'billing')
                    if payload.get('settle')=='yes':
                        self.settlement_ready(db,c,p['id']); b.update(settled_at=now(),settled_by=actor['id']); state='settled'
                    data.update(paid_at=now(),paid_by=actor['id']); pstate='paid'; kind='财务确认本次已付款'
                else:
                    if not internal(actor) or actor.get('display_name') not in ('严正','张颖春') or actor['id'] not in data['reviewers']:
                        raise Rejected('仅本轮严正或张颖春可审批付款。',403)
                    if p['state']!='review': raise Rejected('本轮付款审批已结束，请刷新。',409)
                    if action=='payment_reject' and not note: raise Rejected('请填写退回原因。')
                    data.update(decided_at=now(),decided_by=actor['id'],decision_note=note)
                    pstate='approved' if action=='payment_approve' else 'rejected'
                    kind='付款审批通过' if pstate=='approved' else '付款已退回采购'
                    if pstate=='approved': targets=[data['finance_id']]
                db.execute('UPDATE payments SET state=?,revision=revision+1,body=? WHERE id=?',(pstate,encode(data),p['id']))
                event={'payment_id':p['id'],'amount':data['amount']}
            elif action=='payment_receipt':
                p=db.execute('SELECT * FROM payments WHERE id=? AND contract_id=?',(payload.get('payment_id'),ident)).fetchone()
                if not p or p['revision']!=int(payload.get('payment_revision') or 0):
                    raise Rejected('付款记录已更新，请刷新后上传。',409)
                data=json.loads(p['body'])
                if not self.is_finance(actor,s) or actor['id']!=data['finance_id']:
                    raise Rejected('仅指定财务可以上传付款凭证。',403)
                if p['state'] not in ('approved','paid'):
                    raise Rejected('仅待财务付款或已付款记录可以上传凭证。',409)
                if not attachment: raise Rejected('请选择付款凭证图片。')
                name=Path(attachment[0].replace('\\','/')).name[:180]
                if not name or any(ord(ch)<32 for ch in name) or Path(name).suffix.lower() not in ('.png','.jpg','.jpeg'):
                    raise Rejected('付款凭证请使用 PNG 或 JPG 图片，大小不超过 20 MB。')
                self.validate_document(name,attachment[1])
                from io import BytesIO
                from PIL import Image
                with Image.open(BytesIO(attachment[1])) as img:
                    expected='PNG' if Path(name).suffix.lower()=='.png' else 'JPEG'
                    if img.format!=expected: raise Rejected('图片格式与文件名不一致，请使用原始 PNG 或 JPG 图片。')
                file_id=self._file(db,ident,'payment_receipt',name,attachment[1])
                receipt={'file_id':file_id,'name':name,'uploaded_at':now(),'uploaded_by':actor['id']}
                data['receipts']=data.get('receipts',[])+[receipt]
                db.execute('UPDATE payments SET revision=revision+1,body=? WHERE id=?',(encode(data),p['id']))
                kind='财务上传付款凭证'; event={'payment_id':p['id'],'file_id':file_id}
            elif action=='settle':
                if not self.is_finance(actor,s): raise Rejected('仅李珊珊可确认全部付清。',403)
                if payload.get('confirmed')!='yes': raise Rejected('请勾选确认全部付清。')
                self.settlement_ready(db,c); b.update(settled_at=now(),settled_by=actor['id']); state='settled'; kind='财务确认全部付清'
            elif action=='change_submit':
                if actor['id']!=c['owner']: raise Rejected('仅本合同采购员可提交变更处理依据。',403)
                if not b.get('change_pending'): raise Rejected('当前没有待处理的已发送合同变更。')
                if not note or payload.get('resolution') not in ('original','amendment') or not attachment: raise Rejected('请填写线下处理说明、合同使用结论并上传依据。')
                self.validate_document(*attachment)
                reviewers=self.second_reviewers(s)
                file_id=self._file(db,ident,'change_evidence',Path(attachment[0].replace('\\','/')).name,attachment[1])
                cid=uid(); data={'note':note,'resolution':payload['resolution'],'file_id':file_id,'reviewers':reviewers,
                      'generation':b.get('change_generation',0),'submitted_at':now(),'submitted_by':actor['id']}
                db.execute("UPDATE changes SET state='superseded',revision=revision+1 WHERE contract_id=? AND state='review'",(ident,))
                db.execute('INSERT INTO changes VALUES(?,?,?,?,?)',(cid,ident,'review',1,encode(data)))
                targets=reviewers; kind='合同变更处理待领导核实'; event={'change_id':cid}
            elif action in ('change_approve','change_reject'):
                r=db.execute('SELECT * FROM changes WHERE id=? AND contract_id=?',(payload.get('change_id'),ident)).fetchone()
                if not r or r['state']!='review' or r['revision']!=int(payload.get('change_revision') or 0): raise Rejected('该轮变更核实已结束，请刷新。',409)
                data=json.loads(r['body'])
                if not internal(actor) or actor.get('display_name') not in ('严正','张颖春') or actor['id'] not in data['reviewers']: raise Rejected('仅本轮严正或张颖春可以核实。',403)
                if data['generation']!=b.get('change_generation',0): raise Rejected('总表再次变化，请采购重新提交处理依据。',409)
                if action=='change_reject' and not note: raise Rejected('请填写退回原因。')
                self.require_file(db,data['file_id'],'change_evidence',ident)
                data.update(decided_at=now(),decided_by=actor['id'],decision_note=note)
                approved=action=='change_approve'
                db.execute('UPDATE changes SET state=?,revision=revision+1,body=? WHERE id=?',('approved' if approved else 'rejected',encode(data),r['id']))
                if approved:
                    b.update(change_pending=False,plan_changed=False)
                    source=db.execute('SELECT body FROM plan_sources ORDER BY id DESC LIMIT 1').fetchone()
                    b['reviewed_source_hash']=json.loads(source['body'])['suppliers'].get(c['supplier']) if source else None
                    b['last_change_id']=r['id']
                    if data['resolution']=='amendment': b['effective_change_id']=r['id']
                    else: b.pop('effective_change_id',None)
                    for p in db.execute("SELECT * FROM payments WHERE contract_id=? AND state!='paid'",(ident,)).fetchall():
                        pay=json.loads(p['body']); pay['decision_note']='合同变更已核实，请重新核对付款资料后提交。'
                        db.execute("UPDATE payments SET state='rejected',revision=revision+1,body=? WHERE id=?",(encode(pay),p['id']))
                kind='合同变更处理已核实' if approved else '合同变更处理已退回'; event={'change_id':r['id']}
            else: raise Rejected('不支持此操作。')
            db.execute('UPDATE contracts SET state=?,body=?,revision=revision+1 WHERE id=?',(state,encode(b),ident))
            self.event(db,actor['id'],kind,ident,event|{'number':c['number'],'note':note},targets)

    def workflow_detail(self, db, c, actor):
        c['submit_direct_to_final'] = c['owner'] == self.settings(db).get('reviewer1_id')
        from .service import uid
        c['payments'] = self.payment_records(db, c['id'])
        c['payment_plan'] = summarize(c, c['payments'])
        c['payment_kinds'] = KINDS
        c['changes']=[dict(r)|{'body':json.loads(r['body'])} for r in db.execute('SELECT * FROM changes WHERE contract_id=? ORDER BY rowid DESC',(c['id'],))]
        c['billing']=self.supplier_documents(db,c['supplier'])
        c['payment_labels']=PAYMENT_LABELS; c['payment_token']=uid()
        for field, key in [('total', 'total'), ('paid_total', 'paid'), ('balance', 'balance')]:
            c[field] = str(c['payment_plan'][key])
        c['recipients'],c['missing_emails']=self.recipient_list(db,c)
        if c['body'].get('recipients'): c['recipients']=c['body']['recipients']; c['missing_emails']=[]
        c['can_approve']=internal(actor) and actor['id'] in self.stage_reviewers(c)
        c['stamp_configured']=bool(self.settings(db).get('stamp'))
        c['can_upload_return']=self.can_upload_return(actor,c)
        return c

    def workflow_queues(self, actor):
        with self.store.connect() as db:
            s=self.settings(db); payments=[]; changes=[]; settle=[]
            for r in db.execute('SELECT * FROM payments ORDER BY rowid DESC'):
                p=dict(r); p['body']=json.loads(p['body']); c=self.get_contract(db,p['contract_id'])
                if not self.readable(actor,c,db): continue
                if (p['state']=='review' and actor['id'] in p['body']['reviewers']) or (p['state']=='approved' and self.is_finance(actor,s)) or (p['state']=='rejected' and actor['id']==c['owner']):
                    payments.append(p|{'kind_label':KINDS[p['body']['kind']],'number':c['number'],'paused':bool(c['body'].get('plan_changed'))})
            for r in db.execute("SELECT * FROM changes WHERE state='review' ORDER BY rowid DESC"):
                d=dict(r); d['body']=json.loads(d['body'])
                if actor['id'] in d['body']['reviewers']:
                    contract = self.get_contract(db, d['contract_id'])
                    changes.append(d | {'number': contract['number'], 'contract': contract})
            if self.is_finance(actor,s):
                for r in db.execute("SELECT * FROM contracts WHERE state='fulfillment'"):
                    c=dict(r); c['body']=json.loads(c['body']); settle.append(c)
            return {'payments':payments,'changes':changes,'settlement':settle}
