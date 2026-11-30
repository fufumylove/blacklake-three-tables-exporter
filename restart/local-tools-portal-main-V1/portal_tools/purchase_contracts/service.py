from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from portal_tools.product_workflow.permissions import internal
from .workbooks import CONTACT_FIELDS, REQUIRED_CONTACT, contract_bytes, decimal, digest, encode, read_plans, read_table
from .numbering import ContractNumbers

LABELS = {'imported':'畅想历史合同', 'baseline':'历史基线', 'pending':'待生成', 'changed':'计划已变更', 'removed':'计划已移除',
          'contract':'已生成合同', 'review':'待采购确认', 'review1':'待许恒亮审批', 'review2':'待严正或张颖春审批',
          'rejected':'已退回', 'stamp_pending':'审批完成，待盖章', 'mail_pending':'待发送',
          'sending':'发送中', 'mail_unknown':'发送结果待核查', 'mail_failed':'发送失败',
          'waiting_return':'已发送，待回传', 'return_review':'回传待采购确认', 'complete':'历史回签已确认', 'fulfillment':'履行中', 'settled':'财务已结清', 'cancelled':'已作废（未发送）'}


class Rejected(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message); self.status = status


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds')


def uid():
    return uuid.uuid4().hex


def addresses(value):
    values = [s.strip() for s in re.split('[,;；，\n]', value or '') if s.strip()]
    pattern = r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
    if len(values) > 20 or any(len(s)>254 or not re.fullmatch(pattern, s) for s in values):
        raise Rejected('邮箱格式无效，请使用完整邮箱地址，多个地址用分号分开。')
    return list(dict.fromkeys(v.lower() for v in values))


from .workflow import Workflow, ROLE_NAMES


class Service(Workflow):
    def __init__(self, store, users, template):
        self.store, self.users, self.template = store, users, template

    def settings(self, db):
        return json.loads(db.execute('SELECT body FROM settings WHERE id=1').fetchone()[0])

    def allowed(self, actor, db):
        if not internal(actor): return False
        s = self.settings(db)
        return (actor.get('role') == 'admin' or actor.get('department_id') == 'purchase' or
                actor['id'] in [s.get(k) for k in ('uploader_id','reviewer1_id','reviewer2_id','reviewer3_id','finance_id')] or
                actor['id'] in s.get('buyers', {}).values())

    def buyer_names(self, actor, db):
        return [n for n, ident in self.settings(db).get('buyers', {}).items() if ident == actor['id']]

    def readable(self, actor, contract, db):
        s = self.settings(db)
        workflow_roles = ('uploader_id', 'reviewer1_id', 'reviewer2_id', 'reviewer3_id', 'finance_id')
        if actor.get('role') == 'admin' or any(s.get(role) == actor['id'] for role in workflow_roles):
            return True
        if contract['body'].get('q8_id'):
            return s.get('buyers', {}).get(contract['body']['buyer']) == actor['id']
        return contract['owner'] == actor['id'] or actor['id'] in contract['body'].get('reviewers', [])

    def event(self, db, actor, kind, contract_id='', body=None, targets=(), *, notify_dingtalk=True):
        body = dict(body or {}); body['targets'] = sorted(set(x for x in targets if x))
        event_id = db.execute('INSERT INTO events(contract_id,actor,kind,created,body) VALUES(?,?,?,?,?)',
            (contract_id, actor, kind, now(), encode(body))).lastrowid
        if body['targets']:
            if notify_dingtalk:
                db.execute('INSERT INTO outbox(event_id,body) VALUES(?,?)', (event_id, encode(body | {'kind':kind,'contract_id':contract_id})))

            from .wecom import enqueue
            enqueue(db, event_id, kind, contract_id, body['targets'], self.settings(db))

    def configure(self, actor, payload):
        if actor.get('role') != 'admin': raise Rejected('仅管理员可以配置流程人员。',403)
        active = {u['id']:u for u in self.users() if internal(u)}
        result = {}
        for key in ('uploader_id','reviewer1_id','reviewer2_id','reviewer3_id','finance_id'):
            ident = int(payload.get(key) or 0)
            if ident and ident not in active: raise Rejected('请选择有效的内部账号。')
            name = ROLE_NAMES.get(key)
            if ident and name and active[ident].get('display_name') != name:
                raise Rejected(f'{name}审批节点必须绑定其本人账号。')
            result[key] = ident
        mapping = payload.get('buyers', {})
        if not isinstance(mapping, dict) or len(mapping) > 500: raise Rejected('采购员对应关系无效。')
        result['buyers'] = {}
        for name, ident in mapping.items():
            ident = int(ident or 0)
            if ident:
                if ident not in active: raise Rejected('采购员对应账号无效。')
                result['buyers'][str(name).strip()] = ident
        with self.store.connect(True) as db:
            old = self.settings(db)
            if payload.get('config_revision') and payload['config_revision']!=digest(old): raise Rejected('配置已变化，请刷新后保存。',409)
            result = old | result
            if 'emails' in payload:
                result['emails']={}
                for ident,value in payload['emails'].items():
                    if int(ident) not in active: raise Rejected('邮箱对应账号无效。')
                    result['emails'][str(ident)]=';'.join(addresses(str(value)))
            db.execute('UPDATE settings SET body=? WHERE id=1', (encode(result),))
            self.event(db, actor['id'], '流程人员配置更新', body={'before':old,'after':result})
            for name, ident in result['buyers'].items():
                if old.get('buyers',{}).get(name) != ident and db.execute("SELECT 1 FROM plans WHERE buyer=? AND task IN ('pending','changed') LIMIT 1",(name,)).fetchone():
                    self.event(db,actor['id'],'采购计划待办已分配',body={'buyer':name},targets=[ident])

    def import_plan(self, actor, content):
        with self.store.connect() as db:
            if actor['id'] != self.settings(db)['uploader_id']: raise Rejected('仅指定的总表上传人可以上传。',403)
        groups = read_plans(content)
        fingerprint = digest(groups)
        from .shipments import inspect_source
        source_hashes = inspect_source(content)
        from .shipment_tracking import source_rows, sync_rows
        shipment_headers, shipment_rows = source_rows(content)
        with self.store.connect(True) as db:
            settings = self.settings(db)
            if actor['id'] != settings['uploader_id']: raise Rejected('总表上传权限已变更。',403)
            sync_rows(db, shipment_headers, shipment_rows)
            old_import = db.execute('SELECT id,hash,summary FROM imports ORDER BY id DESC LIMIT 1').fetchone()
            if old_import and old_import['hash']==fingerprint:
                self.archive_source(db,actor,content,old_import['id'],source_hashes)
                return json.loads(old_import['summary']) | {'duplicate':True}
            first = db.execute('SELECT 1 FROM imports LIMIT 1').fetchone() is None
            old = {r['key']:dict(r) for r in db.execute('SELECT * FROM plans')}
            summary = {'baseline':first,'rows':sum(map(len, groups.values())),'added':0,'changed':0,'removed':0}
            targets = set()
            import_id = db.execute('INSERT INTO imports(hash,actor,created,summary) VALUES(?,?,?,?)',
                (fingerprint,actor['id'],now(),'{}')).lastrowid
            for key, rows in groups.items():
                fp = digest(rows); prior = old.get(key); buyer = rows[0]['分配采购员']; supplier = rows[0]['厂商简称']
                db.execute('INSERT INTO import_rows VALUES(?,?,?)', (import_id,key,encode(rows)))
                if prior and prior['active'] and prior['fingerprint'] == fp: continue
                task = 'baseline' if first else ('changed' if prior else 'pending')
                summary['changed' if prior else 'added'] += 1
                previous = prior['contract_id'] if prior else ''
                db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET fingerprint=excluded.fingerprint,body=excluded.body,buyer=excluded.buyer,supplier=excluded.supplier,active=1,task=excluded.task',
                    (key,fp,encode(rows),buyer,supplier,1,task,previous))
                if not first: targets.add(settings['buyers'].get(buyer))
                if previous: self._mark_changed(db, previous, actor['id'])
            for key, prior in old.items():
                if prior['active'] and key not in groups:
                    db.execute("UPDATE plans SET active=0,task='removed' WHERE key=?", (key,))
                    summary['removed'] += 1
                    if prior['contract_id']: self._mark_changed(db, prior['contract_id'], actor['id'])
                    targets.add(settings['buyers'].get(prior['buyer']))
            from .q8_contracts import reconcile_links
            reconcile_links(db)
            db.execute('UPDATE imports SET summary=? WHERE id=?', (encode(summary),import_id))
            self.archive_source(db,actor,content,import_id,source_hashes)
            self.event(db,actor['id'],'首次计划基线已建立' if first else '采购计划已更新',body=summary,targets=targets)
            return summary

    def _mark_changed(self, db, contract_id, actor):
        row = db.execute('SELECT * FROM contracts WHERE id=?', (contract_id,)).fetchone()
        if row:
            body = json.loads(row['body']); body['plan_changed'] = True
            body['change_generation'] = body.get('change_generation',0)+1
            if row['state']=='mail_pending':
                job=db.execute('SELECT state FROM mail_jobs WHERE contract_id=? AND version=?',(contract_id,body['version'])).fetchone()
                if job and job['state']=='pending':
                    db.execute("UPDATE mail_jobs SET state='cancelled' WHERE contract_id=? AND version=?",(contract_id,body['version']))
                    db.execute("UPDATE contracts SET state='rejected' WHERE id=?",(contract_id,))
                    self.event(db,actor,'发件前计划变化，已撤下待发邮件并退回采购核对',contract_id,targets=[row['owner']])
            if row['state'] in ('sending','mail_unknown','waiting_return','return_review','fulfillment','settled','complete'):
                body['change_pending'] = True
                if row['state']=='settled':
                    body.setdefault('settlement_history',[]).append({'at':body.pop('settled_at',None),'by':body.pop('settled_by',None)})
                    db.execute("UPDATE contracts SET state='fulfillment' WHERE id=?",(contract_id,))
            db.execute('UPDATE contracts SET body=?,revision=revision+1 WHERE id=?', (encode(body),contract_id))
            self.event(db,actor,'关联计划发生变更',contract_id,targets=[row['owner']])

    def reviewer(self, actor, settings):
        return internal(actor) and any(actor['id'] == settings.get(key) and actor.get('display_name') == name
            for key, name in (('reviewer1_id', '许恒亮'), ('reviewer2_id', '严正'), ('reviewer3_id','张颖春')))

    def shared_contacts(self, db):
        # Owner zero is the shared record. Keep legacy rows intact for traceability.
        groups = {}
        for row in db.execute('SELECT owner,short,body FROM contacts ORDER BY short,owner'):
            groups.setdefault(row['short'], []).append((row['owner'], json.loads(row['body'])))
        result = []
        for short, rows in groups.items():
            shared = next((body for owner, body in rows if owner == 0), None)
            item = {key: '' for key in CONTACT_FIELDS}
            conflicts = []
            conflict_values = {}
            if shared is not None:
                item.update(shared)
            else:
                for key in CONTACT_FIELDS:
                    values = {str(body.get(key, '')).strip() for _, body in rows} - {''}
                    if key == 'supplier_signed_date': continue
                    if len(values) > 1:
                        conflicts.append(CONTACT_FIELDS[key])
                        conflict_values[CONTACT_FIELDS[key]] = sorted(values)
                    elif values: item[key] = values.pop()
            item['short'] = short
            item['_conflicts'] = conflicts
            item['_conflict_values'] = conflict_values
            item['_revision'] = digest(rows)
            result.append(item)
        return result

    def contact_revision(self, db, short):
        return next((c['_revision'] for c in self.shared_contacts(db) if c['short'] == short), digest([]))

    def save_contacts(self, actor, entries, expected=None, library_revision=None):
        cleaned = []
        for raw in entries:
            item = {key:str(raw.get(key,'')).strip()[:1000] for key in CONTACT_FIELDS}
            missing = [CONTACT_FIELDS[k] for k in REQUIRED_CONTACT if not item[k]]
            if missing: raise Rejected('请填写：'+'、'.join(missing)+'。')
            item['supplier_signed_date'] = now()[:10]
            for key in ('supplier_email','merchandiser_email','buyer_email','cc'):
                addresses(item[key])
            cleaned.append(item)
        if len({i['short'] for i in cleaned}) != len(cleaned): raise Rejected('维护表中供应商简称重复。')
        with self.store.connect(True) as db:
            if not self.allowed(actor, db): raise Rejected('无权维护供应商资料。', 403)
            if library_revision is not None and library_revision != digest(self.shared_contacts(db)):
                raise Rejected('共享资料已被其他人更新，请刷新后重新核对再导入。', 409)
            for item in cleaned:
                if expected is not None and expected != self.contact_revision(db, item['short']):
                    raise Rejected('该供应商资料已更新，请刷新后核对，避免覆盖他人的修改。', 409)
                db.execute('INSERT INTO contacts VALUES(?,?,?) ON CONFLICT(owner,short) DO UPDATE SET body=excluded.body',
                    (0,item['short'],encode(item)))
            self.event(db,actor['id'],'供应商资料更新',body={'suppliers':[x['short'] for x in cleaned]})

    def import_contacts(self, actor, content, library_revision=None):
        headers, rows = read_table(content)
        if '供应商简称' not in headers: raise Rejected('缺少供应商简称列。')
        self.save_contacts(actor,[{key:row.get(label,'') for key,label in CONTACT_FIELDS.items()} for _,row in rows], library_revision=library_revision)

    def historical(self, actor, keys):
        if not keys or len(keys)>500: raise Rejected('请选择需要补办的历史明细组。')
        with self.store.connect(True) as db:
            if not self.allowed(actor, db): raise Rejected('无权补办历史计划。',403)
            names = self.buyer_names(actor,db)
            admin = actor.get('role') == 'admin'
            buyers = self.settings(db).get('buyers', {})
            active = {u['id'] for u in self.users() if internal(u)}
            assigned = {}
            for key in sorted(set(keys)):
                row = db.execute('SELECT * FROM plans WHERE key=?',(key,)).fetchone()
                if not row or (not admin and row['buyer'] not in names):
                    raise Rejected('只能补办本人历史计划，管理员可为全部采购员补办。',403)
                if row['task'] != 'baseline' or not row['active'] or row['contract_id']:
                    raise Rejected('所选历史计划已变化或已加入待办，请刷新后重新选择。',409)
                owner = buyers.get(row['buyer'])
                if owner not in active:
                    raise Rejected(f'采购员“{row["buyer"] or "未填写"}”尚未关联有效账号，请管理员先在上传与配置中关联。')
                db.execute("UPDATE plans SET task='pending' WHERE key=?",(key,))
                assigned.setdefault(owner, []).append(key)
            for owner, selected in assigned.items():
                self.event(db,actor['id'],'历史计划补办',body={'keys':selected},targets=[owner])

    def _historical_keys(self, db):
        return {key for row in db.execute("SELECT body FROM events WHERE kind='历史计划补办'")
                for key in json.loads(row[0]).get('keys', [])}

    def cancel_historical(self, actor, keys):
        if not keys or len(keys)>500: raise Rejected('请选择需要取消的历史补办待办。')
        with self.store.connect(True) as db:
            names = self.buyer_names(actor, db)
            historical_keys = self._historical_keys(db)
            for key in set(keys):
                row = db.execute('SELECT * FROM plans WHERE key=?', (key,)).fetchone()
                if (not row or row['buyer'] not in names or not row['active'] or
                    row['task'] != 'pending' or row['contract_id'] or key not in historical_keys):
                    raise Rejected('只能取消本人从历史基线补办、尚未生成合同且计划未变更的待办。', 403)
                db.execute("UPDATE plans SET task='baseline' WHERE key=?", (key,))
            self.event(db, actor['id'], '取消历史计划补办', body={'keys':sorted(set(keys))})

    def _contact(self, db, actor_id, supplier):
        contact = next((c for c in self.shared_contacts(db) if c['short'] == supplier), {key: '' for key in CONTACT_FIELDS})
        if contact.get('_conflicts'):
            raise Rejected('供应商旧资料存在冲突：'+'、'.join(contact['_conflicts'])+'。请在共享资料页核对并保存。')
        contact = {key: contact.get(key, '') for key in CONTACT_FIELDS}
        missing = [CONTACT_FIELDS[k] for k in REQUIRED_CONTACT if not contact.get(k)]
        if missing: raise Rejected('供应商资料未齐全：'+'、'.join(missing)+'。请先维护。')
        contact['supplier_signed_date'] = now()[:10]
        return contact

    def _file(self, db, contract_id, kind, name, content):
        ident = uid(); path = self.store.root/'files'/ident
        db.new_paths.append(path)
        path.write_bytes(content)
        db.execute('INSERT INTO files VALUES(?,?,?,?,?)',(ident,contract_id,name,kind,hashlib.sha256(content).hexdigest()))
        return ident

    def generate(self, actor, payload):
        return self.generate_batch(actor, [payload])[0]

    def generate_batch(self, actor, entries):
        if not entries or len(entries) > 500:
            raise Rejected('请选择要生成合同的供应商，每批最多 500 家。')
        prepared = []; created_files = []; errors = []
        suppliers = set(); numbers = set()
        try:
            with self.store.connect(True) as db:
                if not self.allowed(actor, db): raise Rejected('无权生成采购合同。', 403)
                names = self.buyer_names(actor, db)
                # BEGIN IMMEDIATE covers allocation, files and inserts as one
                # transaction, including concurrent batches from other buyers.
                numbering = ContractNumbers(db, (p.get('number','') for p in entries))
                for payload in entries:
                    supplier = str(payload.get('supplier','')).strip()
                    number = str(payload.get('number','')).strip()
                    signed_date = str(payload.get('signed_date') or now()[:10])
                    try:
                        if not supplier or supplier in suppliers: raise Rejected('供应商为空或重复选择。')
                        suppliers.add(supplier)
                        try: signing_day = datetime.strptime(signed_date,'%Y-%m-%d')
                        except ValueError: raise Rejected('请选择签订日期。') from None
                        if not number:
                            number = numbering.next(signing_day)
                        elif not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,79}',number):
                            raise Rejected('合同编号格式不正确；留空可自动编号。')
                        if number.upper() in numbers: raise Rejected('本批合同编号重复，请为每家供应商填写不同编号。')
                        numbers.add(number.upper())
                        plans = [dict(r) for r in db.execute("SELECT * FROM plans WHERE active=1 AND supplier=? AND task IN ('pending','changed') ORDER BY key",(supplier,)) if r['buyer'] in names]
                        if not plans: raise Rejected('该供应商没有属于你的待生成明细，请刷新页面。',409)
                        if any(r['contract_id'] for r in plans): raise Rejected('计划已有历史合同，请先在原合同中核对变更并重新生成，避免重复签约。')
                        if number.upper() in numbering.occupied:
                            raise Rejected('合同编号已存在，请打开原合同处理。',409)
                        contact = self._contact(db,actor['id'],supplier)
                        body = self._build_body(actor,plans,contact,number,signed_date,1)
                        prepared.append((supplier,number,signed_date,plans,contact,body))
                    except (Rejected, ValueError) as exc:
                        errors.append(f'{supplier or "未填写供应商"}：{exc}')
                if errors:
                    raise Rejected('本批尚未生成，请修改以下问题后重新提交：\n'+'\n'.join(errors))
                identifiers = []
                for supplier,number,signed_date,plans,contact,body in prepared:
                    # One transaction: a failed workbook leaves no partial batch or notifications.
                    try: content = contract_bytes(self.template,body['rows'],contact,body['buyer'],number,signed_date)
                    except ValueError as exc: raise Rejected(f'{supplier}：{exc}。本批未生成，请修正后重试。') from exc
                    contract_id = uid()
                    file_id = self._file(db,contract_id,'generated',number.replace('/','-')+'.xlsx',content)
                    created_files.append(self.store.root/'files'/file_id)
                    body['file_id'] = file_id
                    self.attach_shipment(db,contract_id,supplier,body)
                    db.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?,?)',(contract_id,actor['id'],number,supplier,'review',1,encode(body)))
                    db.execute('INSERT INTO versions VALUES(?,?,?,?)',(contract_id,1,encode(body),file_id))
                    for plan in plans: db.execute("UPDATE plans SET task='contract',contract_id=? WHERE key=?",(contract_id,plan['key']))
                    self.event(db,actor['id'],'合同已生成，待采购确认',contract_id,{'number':number},[actor['id']])
                    identifiers.append(contract_id)
            return identifiers
        except Exception:
            for path in created_files: path.unlink(missing_ok=True)
            raise

    def _build_body(self, actor, plans, contact, number, signed_date, version):
        rows = [row for p in plans for row in json.loads(p['body'])]
        differences = []
        for index, row in enumerate(rows,1):
            expected = (decimal(row['合同数量'],'数量') * decimal(row['采购单价'],'单价')).quantize(Decimal('.01'))
            if expected != decimal(row['采购总价'],'总价').quantize(Decimal('.01')):
                differences.append(f'第 {index} 行：数量×单价 {expected} 与采购总价 {row["采购总价"]} 不一致')
            if row['采购合同'] and row['采购合同'] != number:
                differences.append(f'第 {index} 行：计划采购合同号 {row["采购合同"]} 与当前合同号不一致')
        return {'version':version,'buyer':actor.get('display_name') or actor['username'],'rows':rows,
                'plan_keys':[p['key'] for p in plans], 'fingerprints':{p['key']:p['fingerprint'] for p in plans},
                'contact':contact,'signed_date':signed_date,'plan_changed':False,'created':now(),
                'differences':differences,'difference_note':'','confirmed':False}

    def get_contract(self, db, ident):
        row = db.execute('SELECT * FROM contracts WHERE id=?',(ident,)).fetchone()
        if not row: raise Rejected('合同不存在。',404)
        c = dict(row); c['body'] = json.loads(c['body']); c['number'] = c['body'].get('source_number', c['number']); return c

    def transition(self, actor, ident, payload):
        with self.store.connect(True) as db:
            c = self.get_contract(db,ident); body = c['body']; settings = self.settings(db)
            if not self.readable(actor,c,db): raise Rejected('无权访问该合同。',403)
            if payload.get('revision') != c['revision']: raise Rejected('合同已更新，请刷新后操作。',409)
            action = payload.get('action'); state = c['state']; targets = [c['owner']]
            if body.get('deleted_at') and action != 'restore': raise Rejected('合同已删除，请先恢复记录。',409)
            if action == 'submit':
                if actor['id'] != c['owner'] or state != 'review': raise Rejected('仅合同采购员可确认并送审。',403)
                if body['plan_changed']: raise Rejected('总表已变化，请先重新生成合同并核对。')
                if not payload.get('confirmed'): raise Rejected('请先查阅合同并勾选确认。')
                if body['differences'] and not str(payload.get('note','')).strip(): raise Rejected('请填写差异原因并确认。')
                if not settings['reviewer1_id']: raise Rejected('请先由管理员绑定许恒亮账号。')
                self.second_reviewers(settings)
                self.validate_attachment_current(db,c)
                recipients,missing=self.recipient_list(db,c)
                if missing: raise Rejected('送审前请补齐收件邮箱：'+'、'.join(missing))
                body['recipients']=recipients
                body['confirmed'] = True; body['difference_note'] = str(payload.get('note',''))[:4000]
                body['reviewers'] = [settings['reviewer1_id'],*self.second_reviewers(settings)]
                body['first_review_skipped'] = c['owner'] == settings['reviewer1_id']
                state = 'review2' if body['first_review_skipped'] else 'review1'
                targets = body['reviewers'][1:] if body['first_review_skipped'] else body['reviewers'][:1]
            elif action in ('approve','reject'):
                stage = {'review1':0,'review2':1}.get(state)
                if stage is None or not internal(actor) or actor.get('display_name') not in ('许恒亮','严正','张颖春') or actor['id'] not in self.stage_reviewers(c): raise Rejected('不是当前审批人，无法操作。',403)
                if action == 'reject':
                    if not str(payload.get('note','')).strip(): raise Rejected('请填写退回原因。')
                    state = 'rejected'
                else:
                    if body['plan_changed']: raise Rejected('计划已变化，请退回采购员重新核对，不能继续审批。')
                    state = 'review2' if stage == 0 else 'stamp_pending'
                    targets = body['reviewers'][1:] if stage == 0 else [c['owner']]
            elif action == 'regenerate':
                if actor['id'] != c['owner'] or state not in ('review','rejected','stamp_pending'):
                    raise Rejected('仅采购员可重做待确认、已退回或尚未盖章的合同；审批中请先退回。',403)
                plans = []
                for key in body['plan_keys']:
                    row = db.execute('SELECT * FROM plans WHERE key=?',(key,)).fetchone()
                    if row and row['active']:
                        if row['buyer'] not in self.buyer_names(actor,db): raise Rejected('采购归属已变化，请联系上传人核实，不能沿用原采购合同。')
                        plans.append(dict(row))
                if not plans: raise Rejected('关联计划均已移除，请核实总表。')
                contact = self._contact(db,c['owner'],c['supplier'])
                signed_date = str(payload.get('signed_date') or body['signed_date'])
                try: datetime.strptime(signed_date,'%Y-%m-%d')
                except ValueError: raise Rejected('签订日期无效。') from None
                body = self._build_body(actor,plans,contact,c['number'],signed_date,body['version']+1)
                content = contract_bytes(self.template,body['rows'],contact,body['buyer'],c['number'],signed_date)
                file_id = self._file(db,ident,'generated',f'{c["number"].replace("/","-")}-v{body["version"]}.xlsx',content)
                body['file_id'] = file_id
                self.attach_shipment(db,ident,c['supplier'],body)
                db.execute('INSERT INTO versions VALUES(?,?,?,?)',(ident,body['version'],encode(body),file_id))
                for p in plans: db.execute("UPDATE plans SET task='contract' WHERE key=?",(p['key'],))
                state = 'review'
            elif action == 'confirm_return':
                if not self.can_upload_return(actor,c): raise Rejected('仅采购员可以确认回传件。',403)
                row = db.execute('SELECT * FROM returns WHERE id=? AND contract_id=? AND version=? AND status=?',
                    (payload.get('return_id'),ident,body['version'],'pending')).fetchone()
                if not row or not payload.get('confirmed'): raise Rejected('请查阅并确认对应版本的回传附件。')
                files = json.loads(row['body']).get('files', [])
                if not files: raise Rejected('回签附件缺失，请重新上传。')
                for file in files: self.require_file(db,file['id'],'returned',ident)
                db.execute("UPDATE returns SET status='confirmed' WHERE id=?",(row['id'],)); body['confirmed_return'] = row['id']
                if state in ('waiting_return','return_review'): state = 'fulfillment'
            elif action == 'reject_return':
                if not self.can_upload_return(actor,c) or not str(payload.get('note','')).strip(): raise Rejected('仅采购员可退回无效附件，并需填写原因。',403)
                row = db.execute("SELECT * FROM returns WHERE id=? AND contract_id=? AND version=? AND status='pending'",(payload.get('return_id'),ident,body['version'])).fetchone()
                if not row: raise Rejected('回传件已处理，请刷新。',409)
                db.execute("UPDATE returns SET status='rejected' WHERE id=?",(row['id'],))
                if state in ('waiting_return','return_review'):
                    state = 'return_review' if db.execute("SELECT 1 FROM returns WHERE contract_id=? AND version=? AND status='pending'",(ident,body['version'])).fetchone() else 'waiting_return'
            elif action == 'cancel':
                if actor['id'] != c['owner'] or state not in ('review','rejected','stamp_pending'):
                    raise Rejected('只能由采购员作废尚未盖章发送的待确认、已退回或待盖章合同。',403)
                if not str(payload.get('note','')).strip(): raise Rejected('请填写作废原因。')
                if db.execute('SELECT 1 FROM mail_jobs WHERE contract_id=?',(ident,)).fetchone(): raise Rejected('合同已进入发件流程，不能作废。')
                db.execute("UPDATE plans SET contract_id='',task=CASE WHEN active=1 THEN 'pending' ELSE 'removed' END WHERE contract_id=?",(ident,))
                state='cancelled'
            elif action == 'delete':
                if actor['id'] != c['owner'] or state not in ('review','rejected','cancelled'):
                    raise Rejected('只能删除本人的待确认、已退回或已作废合同。',403)
                if not payload.get('confirmed'): raise Rejected('请勾选确认删除及释放关联计划。')
                if db.execute('SELECT 1 FROM mail_jobs WHERE contract_id=?',(ident,)).fetchone(): raise Rejected('合同已进入发件流程，不能删除。')
                db.execute("UPDATE plans SET contract_id='',task=CASE WHEN active=1 THEN 'pending' ELSE 'removed' END WHERE contract_id=?",(ident,))
                body['deleted_at'] = now(); body['deleted_by'] = actor['id']; body['deleted_from'] = state
                state = 'cancelled'; targets = []
            elif action == 'restore':
                if actor['id'] != c['owner'] or not body.get('deleted_at') or state != 'cancelled':
                    raise Rejected('仅合同采购员可以恢复已删除的合同记录。',403)
                body.pop('deleted_at'); body.pop('deleted_by',None)
                body['restored_at'] = now(); targets = []
            elif action in ('mail_retry','mail_resolve_sent'):
                if actor.get('role')!='admin' or state!='mail_unknown': raise Rejected('仅管理员可核查发送结果。',403)
                if not payload.get('confirmed') or not str(payload.get('note','')).strip(): raise Rejected('请核查 it 邮箱实际发送记录，勾选确认并写明核查依据。')
                job=db.execute('SELECT * FROM mail_jobs WHERE contract_id=? AND version=?',(ident,body['version'])).fetchone()
                if not job or job['state']!='unknown': raise Rejected('发件记录已变更。',409)
                delivery=json.loads(job['body'])
                if action=='mail_retry':
                    if delivery.get('accepted'): raise Rejected('部分地址已接收，不能向全部地址重发；请人工处理未接收人员。')
                    if body['plan_changed']: raise Rejected('计划已变化，请核实合同，暂不能重发。')
                    job_state='pending'; state='mail_pending'
                else: job_state='sent'; state='waiting_return'
                delivery['resolution_note']=str(payload['note'])[:4000]
                db.execute('UPDATE mail_jobs SET state=?,body=? WHERE contract_id=? AND version=?',(job_state,encode(delivery),ident,body['version']))
            else: raise Rejected('不支持此操作。')
            if action in ('submit','approve','reject'):
                db.execute('UPDATE versions SET body=? WHERE contract_id=? AND version=?',(encode(body),ident,body['version']))
            db.execute('UPDATE contracts SET state=?,body=?,revision=revision+1 WHERE id=?',(state,encode(body),ident))
            self.event(db,actor['id'],{'delete':'合同已移入已删除','restore':'合同记录已恢复（保持作废）','submit':'采购已确认送审','approve':'审批通过','reject':'审批退回','regenerate':'合同重新生成','confirm_return':'回传确认完成','reject_return':'回传件不符合要求','cancel':'未发送合同已作废','mail_retry':'核查未发送，重新排队','mail_resolve_sent':'已人工核实邮件发送完成'}[action],ident,
                {'number':c['number'],'version':body['version'],'state':state,'note':str(payload.get('note',''))[:4000]},targets)
            return state

    def overview(self, actor, query='', historical=False, page=1, stage=None):
        with self.store.connect() as db:
            if not self.allowed(actor,db): raise Rejected('此工具仅供采购及指定流程人员使用。',403)
            s = self.settings(db); names = self.buyer_names(actor,db)
            contacts = self.shared_contacts(db)
            all_plans = [dict(r) for r in db.execute('SELECT * FROM plans ORDER BY buyer,supplier,key')]
            mine = [p for p in all_plans if (p['buyer'] in names or (historical and actor.get('role')=='admin')) and (p['task']=='baseline' and p['active'] and not p['contract_id'] if historical else
                p['task'] in ('pending','changed') or (p['task']=='removed' and p['contract_id']))]
            if query: mine = [p for p in mine if query.casefold() in (p['body']+p['supplier']+p['buyer']).casefold()]
            total = len(mine); mine = mine[(page-1)*100:page*100]
            historical_keys = self._historical_keys(db)
            active = {u['id'] for u in self.users() if internal(u)}
            for p in mine:
                p['body'] = json.loads(p['body'])
                p['historical_blocked'] = '' if s.get('buyers',{}).get(p['buyer']) in active else '采购员未关联有效账号，请先在上传与配置中关联'
                p['can_cancel_historical'] = bool(p['active'] and p['task']=='pending' and not p['contract_id'] and p['key'] in historical_keys)
                p['can_open_contract'] = bool(p['contract_id']) and self.readable(actor, self.get_contract(db, p['contract_id']), db)
            contracts = []; deleted_contracts = []
            payment_totals = {}
            payment_states = {}
            for payment in db.execute('SELECT contract_id,state,body FROM payments'):
                payment_states.setdefault(payment['contract_id'], set()).add(payment['state'])
                paid, pending = payment_totals.get(payment['contract_id'], (Decimal(0), 0))
                payment_totals[payment['contract_id']] = (paid + (Decimal(json.loads(payment['body'])['amount']) if payment['state']=='paid' else 0), pending + (payment['state']!='paid'))
            shipment_totals = {r['contract_id']: dict(r) for r in db.execute(
                "SELECT l.contract_id,COUNT(*) AS total,SUM(s.shipped='yes') AS shipped FROM q8_shipment_links l "
                'JOIN shipment_rows s ON s.id=l.shipment_id WHERE s.active=1 GROUP BY l.contract_id')}
            for row in db.execute('SELECT * FROM contracts ORDER BY rowid DESC'):
                c = dict(row); c['body'] = json.loads(c['body'])
                c['number'] = c['body'].get('source_number', c['number'])
                paid, pending = payment_totals.get(c['id'], (Decimal(0), 0))
                c['paid_total'] = str(paid); c['payment_open'] = pending
                c['payment_states'] = sorted(payment_states.get(c['id'], set()))
                c['shipment_summary'] = shipment_totals.get(c['id'], {'total': 0, 'shipped': 0})
                if self.readable(actor,c,db) and (not query or query.casefold() in (c['number']+c['supplier']+encode(c['body'])).casefold()):
                    (deleted_contracts if c['body'].get('deleted_at') else contracts).append(c)
            options = sorted({p['supplier'] for p in all_plans if p['buyer'] in names and p['active'] and p['task'] in ('pending','changed')})
            supplier_rows = []
            by_short = {c['short']:c for c in contacts}
            for supplier in options:
                pending = [p for p in all_plans if p['buyer'] in names and p['active'] and p['supplier']==supplier and p['task'] in ('pending','changed')]
                contact = by_short.get(supplier, {})
                missing = [CONTACT_FIELDS[k] for k in REQUIRED_CONTACT if not contact.get(k)]
                warning = ('请在原合同核对变更并重做' if any(p['contract_id'] for p in pending) else
                    ('旧资料冲突，请先核对' if contact.get('_conflicts') else ('待补充：'+'、'.join(missing) if missing else '')))
                supplier_rows.append({'short':supplier,'full':contact.get('full',''),
                    'rows':sum(len(json.loads(p['body']) if isinstance(p['body'],str) else p['body']) for p in pending),'warning':warning})
            latest = db.execute('SELECT created,summary FROM imports ORDER BY id DESC LIMIT 1').fetchone()
            from .workspace import contract_card, stage_board
            contracts = [contract_card(c) for c in contracts]
            deleted_contracts = [contract_card(c) for c in deleted_contracts]
            board = stage_board(contracts, stage, page) if stage is not None else None
            contract_limit = 100 if actor.get('role')=='admin' else 300
            contract_start = (page-1)*contract_limit if actor.get('role')=='admin' else 0
            return {'board':board,'plans':mine,'total':total,'page':page,'contracts':contracts[contract_start:contract_start+contract_limit], 'contract_count':len(contracts),
                'deleted_contracts':deleted_contracts[contract_start:contract_start+contract_limit], 'deleted_count':len(deleted_contracts),
                'contract_limit':contract_limit,
                'contacts':contacts,'settings':s,'suppliers':options,'supplier_rows':supplier_rows,
                'contacts_revision':digest(contacts), 'empty_revision':digest([]),
                'is_reviewer':self.reviewer(actor,s),
                'approvals':[c for c in contracts if c['state'] in ('review1','review2') and
                    actor['id'] in self.stage_reviewers(c)],
                'personal_contracts':[c for c in contracts if c['owner']==actor['id'] and
                    (c['state'] in ('review','rejected','return_review','fulfillment') or (c['state']!='cancelled' and c['body'].get('plan_changed')))],
                'plan_buyers':sorted({p['buyer'] for p in all_plans}),
                'latest_import':dict(latest) if latest else None,'labels':LABELS,
                'worker':{r['key']:json.loads(r['body']) for r in db.execute("SELECT * FROM worker_state WHERE key!='mail_cursor'")}}

    def detail(self, actor, ident):
        with self.store.connect() as db:
            c = self.get_contract(db,ident)
            if not self.readable(actor,c,db): raise Rejected('无权访问。',403)
            c['events'] = [dict(r) | {'body':json.loads(r['body'])} for r in db.execute('SELECT * FROM events WHERE contract_id=? ORDER BY id DESC',(ident,))]
            c['versions'] = [dict(r) | {'body':json.loads(r['body'])} for r in db.execute('SELECT * FROM versions WHERE contract_id=? ORDER BY version DESC',(ident,))]
            c['returns'] = [dict(r) | {'body':json.loads(r['body'])} for r in db.execute('SELECT * FROM returns WHERE contract_id=? ORDER BY rowid DESC',(ident,))]
            c['wecom_notifications'] = [dict(r) for r in db.execute('SELECT d.* FROM wecom_deliveries d JOIN events e ON e.id=d.event_id WHERE e.contract_id=? ORDER BY d.event_id DESC LIMIT 60',(ident,))]
            c['notifications'] = [dict(r) for r in db.execute('SELECT o.status,o.error,o.attempts FROM outbox o JOIN events e ON e.id=o.event_id WHERE e.contract_id=? ORDER BY o.id DESC LIMIT 30',(ident,))]
            from .q8_contracts import linked_shipments, TEMPLATES
            c['linked_shipments'] = linked_shipments(db, ident)
            if c['body'].get('q8_id'):
                c['original'] = json.loads(db.execute('SELECT body FROM q8_contracts WHERE id=?', (ident,)).fetchone()[0])
                c['q8_templates'] = TEMPLATES
            return self.workflow_detail(db,c,actor)
