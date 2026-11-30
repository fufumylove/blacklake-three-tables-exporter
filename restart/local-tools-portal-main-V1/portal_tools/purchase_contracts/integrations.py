"""Durable deliveries. Invoked by a single locked timer, never by page GETs."""
from __future__ import annotations

import hashlib
import io
import json
import re
import time
from pathlib import Path

from pypdf import PdfReader

from portal_tools.dingtalk.notifier import send_markdown_message
from portal_tools.mailbox.provider_263 import MailboxPartialSendError, MailboxSendUnknownError
from .service import Rejected, addresses, now, uid
from .workbooks import encode


class Integrations:
    def __init__(self, service, bot_config, public_url, mailbox_factory=None):
        self.service, self.store = service, service.store
        self.bot_config, self.public_url = bot_config, public_url.rstrip('/')
        self.mailbox_factory = mailbox_factory

    def status(self, key, message):
        with self.store.connect(True) as db:
            db.execute('INSERT INTO worker_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET body=excluded.body',
                (key,encode({'at':now(),'message':message})))

    def notify(self):
        if not self.bot_config.ready:
            self.status('钉钉','未配置独立采购群机器人，通知保留待发送。'); return 0
        if not self.public_url.startswith('https://') or not self.bot_config.webhook.startswith('https://'):
            self.status('钉钉','站点和机器人地址必须使用 HTTPS。'); return 0
        users = {u['id']:u for u in self.service.users()}
        with self.store.connect() as db:
            pending = [dict(r) for r in db.execute("SELECT * FROM outbox WHERE status IN ('pending','failed') AND next_attempt<=? ORDER BY id LIMIT 30",(time.time(),))]
        count = 0
        for row in pending:
            body = json.loads(row['body']); contacts = [users.get(i,{}) for i in body['targets']]
            mobiles=[]; userids=[]; invalid=False
            for contact in contacts:
                mobile=str(contact.get('dingtalk_mobile') or '').strip()
                user_id=str(contact.get('dingtalk_userid') or '').strip()
                if re.fullmatch(r'\+?[0-9]{7,15}',mobile):
                    mobiles.append(mobile)
                elif (re.fullmatch(r'[A-Za-z0-9_.@-]{1,128}',user_id) and
                      user_id.casefold()!=str(contact.get('display_name','')).strip().casefold()):
                    userids.append(user_id)
                else: invalid=True
            if invalid:
                ok = False; error = '待提醒人员未关联有效钉钉手机号或用户 ID；普通姓名不能作为 @。'
            else:
                link = self.public_url+'/purchase-contracts'+('/contracts/'+body['contract_id'] if body.get('contract_id') else '')
                content = body['kind']+'\n\n'+body.get('number','')+'\n\n'+' '.join('@'+v for v in mobiles+userids)+'\n\n[打开采购合同工作台]('+link+')'
                result = send_markdown_message(self.bot_config,title='采购合同审批',markdown=content,at_mobiles=mobiles,at_user_ids=userids)
                ok = result.status=='sent'; error = '' if ok else '群机器人发送失败，请检查机器人配置。'
            with self.store.connect(True) as db:
                db.execute('UPDATE outbox SET status=?,attempts=attempts+1,error=?,next_attempt=? WHERE id=?',
                    ('sent' if ok else 'failed',error,time.time()+min(3600,30*2**min(row['attempts'],7)),row['id']))
            count += int(ok)
        self.status('钉钉',f'本次发送 {count} 条；失败通知将自动重试。')
        return count

    def accept_stamped_pdf(self, contract_id, version, content, source_hash, stamp_config=None):
        """Internal handoff for the future stamp processor, not a public upload API.

        Requires the generator hash and current approved version. No user-facing
        way to label an arbitrary file as stamped exists before stamp rules ship.
        """
        if len(content)>20*1024*1024 or not content.startswith(b'%PDF-'):
            raise Rejected('盖章产物必须为有效 PDF，且不能超过 20 MB。')
        try:
            reader = PdfReader(io.BytesIO(content))
            if reader.is_encrypted or not len(reader.pages): raise ValueError()
        except Exception: raise Rejected('盖章 PDF 无法读取。') from None
        with self.store.connect(True) as db:
            c = self.service.get_contract(db,contract_id); body=c['body']
            if c['state']!='stamp_pending' or body['version']!=version or body['plan_changed']:
                raise Rejected('合同尚未终审通过，或版本已变化。',409)
            original = db.execute('SELECT hash FROM files WHERE id=?',(body['file_id'],)).fetchone()
            if not original or source_hash != original['hash']: raise Rejected('盖章源文件与审批版本不一致。',409)
            self.service.validate_attachment_current(db,c)
            if stamp_config is not None and self.service.settings(db).get('stamp')!=stamp_config:
                raise Rejected('印章配置已变化，请重新生成盖章文件。',409)
            to=body.get('recipients')
            if not to:
                to,missing=self.service.recipient_list(db,c)
                if missing: raise Rejected('收件邮箱缺失：'+'、'.join(missing))
            if not {'sales1@orientgrow.com','sales2@orientgrow.com'}.issubset(set(to)): raise Rejected('固定业务邮箱不完整，请核实收件人配置。')
            cc=[]
            shipment=self.service.require_file(db,body.get('shipment_file_id'),'shipment',contract_id)
            body['stamp_config']=stamp_config
            body.pop('processing_error',None)
            file_id = self.service._file(db,contract_id,'stamped',c['number'].replace('/','-')+f'-v{version}-盖章.pdf',content)
            body['stamped_file_id'] = file_id
            db.execute('UPDATE versions SET body=? WHERE contract_id=? AND version=?',(encode(body),contract_id,version))
            message_id = '<pc-'+contract_id+'-v'+str(version)+'@orientgrow.com>'
            db.execute('INSERT INTO mail_jobs VALUES(?,?,?,?,?)',(contract_id,version,'pending',message_id,
                encode({'to':to,'cc':cc,'file_id':file_id,'hash':hashlib.sha256(content).hexdigest(),'number':c['number'],'shipment_file_id':shipment['id'],'shipment_hash':shipment['hash'],'supplier_email':body['contact']['supplier_email']})))
            db.execute("UPDATE contracts SET state='mail_pending',body=?,revision=revision+1 WHERE id=?",(encode(body),contract_id))
            self.service.event(db,0,'盖章完成，待发送',contract_id,{'number':c['number']},[c['owner']])

    def _mailbox(self):
        if self.mailbox_factory is None: raise Rejected('it 邮箱尚未配置。')
        gateway, credentials = self.mailbox_factory()
        if credentials.account_email.lower()!='it@orientgrow.com': raise Rejected('发件及回传邮箱必须为 it@orientgrow.com。')
        return gateway,credentials

    def send_pending(self):
        gateway, credentials = self._mailbox()
        # A crash after a send claim is ambiguous: never automatically resend.
        with self.store.connect(True) as db:
            stranded = list(db.execute("SELECT contract_id FROM mail_jobs WHERE state='sending'"))
            db.execute("UPDATE mail_jobs SET state='unknown' WHERE state='sending'")
            for r in stranded:
                db.execute("UPDATE contracts SET state='mail_unknown',revision=revision+1 WHERE id=?",(r[0],))
            jobs = [dict(r) for r in db.execute("SELECT * FROM mail_jobs WHERE state='pending'")]
        count = 0
        for job in jobs:
            data = json.loads(job['body']); ident = job['contract_id']
            with self.store.connect(True) as db:
                c = self.service.get_contract(db,ident)
                if c['state']!='mail_pending' or c['body']['version']!=job['version'] or c['body']['plan_changed']: continue
                file = db.execute('SELECT * FROM files WHERE id=? AND contract_id=? AND kind=?',(data['file_id'],ident,'stamped')).fetchone()
                if not file: continue
                content = (self.store.root/'files'/file['id']).read_bytes()
                if hashlib.sha256(content).hexdigest()!=data['hash']: raise Rejected('盖章文件校验不一致，已停止发送。')
                shipment=self.service.require_file(db,data.get('shipment_file_id'),'shipment',ident)
                shipment_content=(self.store.root/'files'/shipment['id']).read_bytes()
                if shipment['hash']!=data.get('shipment_hash'): raise Rejected('出运明细版本校验失败，停止发送。')
                changed = db.execute("UPDATE mail_jobs SET state='sending' WHERE contract_id=? AND version=? AND state='pending'",(ident,job['version'])).rowcount
                if not changed: continue
                db.execute("UPDATE contracts SET state='sending',revision=revision+1 WHERE id=?",(ident,))
            detail = {}
            try:
                receipt = gateway.send_reply(credentials.account_email,credentials.authorization_code,
                    to=data['to'],cc=data['cc'],subject=f'采购合同 {data["number"]} [PC:{ident}:v{job["version"]}]',
                    body_text='您好，附件分别为审批盖章后的采购合同 PDF 和供应商出运明细 Excel。请核对合同及明细，签章后回复本邮件并附回传件。谢谢。',
                    message_id=job['message_id'],attachments=[(file['name'],content,'application/pdf'),(shipment['name'],shipment_content,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')])
                state='sent'; target='waiting_return'; detail={'accepted':list(receipt.accepted_recipients),'sent_at':now()}; count += 1
            except MailboxPartialSendError as exc:
                state='unknown'; target='mail_unknown'; detail={'message':'部分收件人接收成功，需核查后处理。','accepted':list(exc.accepted_recipients),'refused':list(exc.refused_recipients)}
            except MailboxSendUnknownError:
                state='unknown'; target='mail_unknown'; detail={'message':'连接中断或超时，发送结果未知，请核查已发送邮件。'}
            except Exception:
                # Do not assume arbitrary provider failures are definitely unsent.
                state='unknown'; target='mail_unknown'; detail={'message':'发送未确认完成，请核查邮箱；不会自动重发。'}
            with self.store.connect(True) as db:
                db.execute('UPDATE mail_jobs SET state=?,body=? WHERE contract_id=? AND version=?',(state,encode(data|detail),ident,job['version']))
                db.execute('UPDATE contracts SET state=?,revision=revision+1 WHERE id=?',(target,ident))
                self.service.event(db,0,'合同邮件已发送' if state=='sent' else '合同邮件需核查',ident,detail,[c['owner']])
        self.status('邮件发送',f'本次发送 {count} 份盖章合同。')
        return count

    def receive(self):
        gateway, credentials = self._mailbox()
        with self.store.connect() as db:
            jobs = [dict(r) for r in db.execute("SELECT * FROM mail_jobs WHERE state IN ('sent','unknown')")]
            cursor = db.execute("SELECT body FROM worker_state WHERE key='mail_cursor'").fetchone()
            checkpoint = json.loads(cursor[0]) if cursor else {}
            before = checkpoint.get('before')
            high_water = int(checkpoint.get('high_water',0))
            cycle_top = int(checkpoint.get('cycle_top',0))
            validity = checkpoint.get('validity')
        if not jobs:
            self.status('邮箱回传','暂无已发送合同需要扫描回传。'); return 0
        count = 0
        for _ in range(5):
            page = gateway.sync_recent(credentials.account_email,credentials.authorization_code,limit=50,before_uid=before)
            if validity is not None and validity != page.uid_validity:
                before=None; high_water=0; cycle_top=0; validity=page.uid_validity
                continue
            validity=page.uid_validity
            if before is None: cycle_top=max((h.uid for h in page.messages),default=high_water)
            reached=False
            for header in page.messages:
                if header.uid<=high_water:
                    reached=True; break
                if not header.has_attachments: continue
                # Only examine messages from configured suppliers, never the whole personal inbox.
                candidates = [j for j in jobs if header.sender.address.lower() in addresses(json.loads(j['body']).get('supplier_email',''))]
                if not candidates:
                    with self.store.connect() as db:
                        candidates = [j for j in jobs if header.sender.address.lower() in addresses(self.service.get_contract(db,j['contract_id'])['body']['contact']['supplier_email'])]
                if not candidates: continue
                detail = gateway.fetch_message(credentials.account_email,credentials.authorization_code,uid=header.uid,expected_uid_validity=page.uid_validity)
                matches = [j for j in candidates if j['message_id'] in (detail.in_reply_to,*detail.references) or
                    f'[PC:{j["contract_id"]}:v{j["version"]}]' in detail.subject]
                if not matches:
                    # Number-only replies are candidates only when exactly one sent version matches.
                    matches = [j for j in candidates if re.search(r'(?<![A-Za-z0-9])'+re.escape(json.loads(j['body'])['number'])+r'(?![A-Za-z0-9])',detail.subject)]
                if len(matches)!=1: continue
                job = matches[0]; source=f'{page.uid_validity}:{header.uid}'
                with self.store.connect() as db:
                    if db.execute('SELECT 1 FROM returns WHERE source=?',(source,)).fetchone(): continue
                attachments=[]; total=0
                for index, meta in enumerate(detail.attachments):
                    if meta.inline or Path(meta.filename).suffix.lower() not in ('.pdf','.xlsx','.jpg','.jpeg','.png'): continue
                    downloaded = gateway.fetch_attachment(credentials.account_email,credentials.authorization_code,uid=header.uid,attachment_index=index,expected_uid_validity=page.uid_validity)
                    total += len(downloaded.data)
                    if total>20*1024*1024: raise Rejected('回传附件总大小超过 20 MB。')
                    name=Path(downloaded.filename.replace('\\','/')).name[:180]
                    if not name or any(ord(ch)<32 for ch in name): continue
                    attachments.append((name,downloaded.data))
                if not attachments: continue
                with self.store.connect(True) as db:
                    if db.execute('SELECT 1 FROM returns WHERE source=?',(source,)).fetchone(): continue
                    ident=job['contract_id']; c=self.service.get_contract(db,ident)
                    files=[{'id':self.service._file(db,ident,'returned',name,content),'name':name} for name,content in attachments]
                    data={'subject':detail.subject,'sender':detail.sender.address,'received':detail.received_at.isoformat() if detail.received_at else now(),'files':files,'message_id':detail.message_id}
                    db.execute('INSERT INTO returns VALUES(?,?,?,?,?,?)',(uid(),ident,job['version'],source,encode(data),'pending'))
                    if c['body']['version']==job['version'] and c['state']=='waiting_return':
                        db.execute("UPDATE contracts SET state='return_review',revision=revision+1 WHERE id=?",(ident,))
                    self.service.event(db,0,'收到供应商回传附件，待采购确认',ident,{'number':c['number'],'version':job['version']},[c['owner']]); count+=1
            before=None if reached else page.next_before_uid
            if before is None: high_water=max(high_water,cycle_top)
            with self.store.connect(True) as db:
                db.execute("INSERT INTO worker_state VALUES('mail_cursor',?) ON CONFLICT(key) DO UPDATE SET body=excluded.body",(encode({'before':before,'high_water':high_water,'cycle_top':cycle_top,'validity':validity}),))
            if before is None: break
        self.status('邮箱回传',f'本次接收 {count} 份回传，需采购人工确认。')
        return count
