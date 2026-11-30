"""Opt-in local demo of post-send amendments. Never enables external delivery."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import date
from io import BytesIO
from pathlib import Path
import hashlib
import json
from xml.sax.saxutils import escape

from .service import Rejected, now, uid
from .workbooks import encode, digest, contract_bytes, HEADERS

STATES = {'draft':'草稿待送审','review':'待严总 / 张总核实','approved':'已批准，待模拟发送',
          'sent':'已模拟发送，待供应商回签','returned':'已模拟回签，待采购确认','effective':'已生效',
          'rejected':'已退回，原合同继续执行','cancelled':'已撤销'}
KINDS = {'price':'价格调整','transfer':'部分转厂','deduction':'费用扣减'}
ACTIVE = ('draft','review','approved','sent','returned')
CENT = Decimal('.01')


def amount(value, label, *, zero=False):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n < 0 or (not zero and n == 0) or n > Decimal('999999999') or n != n.quantize(Decimal('.0001')): raise ValueError
        return n
    except (InvalidOperation, ValueError): raise Rejected(f'{label}须为有效正数，最多四位小数。') from None


def total(rows):
    return sum((Decimal(str(r['采购总价'])) for r in rows), Decimal(0)).quantize(CENT)


def snapshot(c):
    b = c['body']
    return digest({k:b.get(k) for k in ('version','rows','change_generation','shipped_at','plan_changed','change_pending')})


def summary_pdf(title, lines):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    output = BytesIO()
    style = ParagraphStyle('Chinese', fontName='STSong-Light', fontSize=11, leading=19)
    story = [Paragraph(escape(title), style), Spacer(1, 18)]
    for line in ['本地模拟测试文件 · TEST ONLY · 不用于实际交易', *lines]:
        story += [Paragraph(escape(str(line)), style), Spacer(1, 10)]
    SimpleDocTemplate(output, title=title).build(story)
    return output.getvalue()


class Amendments:
    def __init__(self, service): self.s = service

    def initialize(self):
        with self.s.store.connect(True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS amendment_cases(id TEXT PRIMARY KEY,contract_id TEXT NOT NULL,state TEXT NOT NULL,revision INTEGER NOT NULL,body TEXT NOT NULL)')

    def get(self, db, ident):
        r = db.execute('SELECT * FROM amendment_cases WHERE id=?', (ident,)).fetchone()
        if not r: raise Rejected('变更记录不存在。',404)
        return dict(r) | {'body':json.loads(r['body'])}

    def check(self, actor, c, db, owner=False):
        if not self.s.readable(actor,c,db) or (owner and actor['id'] != c['owner']): raise Rejected('仅合同所属采购员可操作。',403)

    def create(self, actor, ident, p, attachment=None):
        with self.s.store.connect(True) as db:
            c = self.s.get_contract(db,ident); b=c['body']; self.check(actor,c,db,True)
            if str(c['revision']) != str(p.get('contract_revision')): raise Rejected('合同已变化，请刷新。',409)
            if c['state'] not in ('waiting_return','return_review','fulfillment') or b.get('q8_id') or b.get('deleted_at'): raise Rejected('请从已发送、待回签或履行中的新流程合同发起变更。')
            if b.get('plan_changed') or b.get('change_pending'): raise Rejected('请先处理已有的总表变更。')
            if db.execute("SELECT 1 FROM amendment_cases WHERE contract_id=? AND state IN ('draft','review','approved','sent','returned')",(ident,)).fetchone(): raise Rejected('已有未完成变更，请先处理或撤销草稿。',409)
            reason=str(p.get('reason','')).strip(); scope=str(p.get('scope','')).strip()
            if not reason or not scope or max(len(reason),len(scope))>2000: raise Rejected('请填写变更原因和受影响批次，最多各 2000 字。')
            kind=p.get('kind'); rows=deepcopy(b['rows']); child=None
            if kind not in KINDS: raise Rejected('请选择变更类型。')
            curr={r.get('采购币种','CNY') for r in rows}
            if len(curr)!=1: raise Rejected('混合币种合同请先核对。')
            delta_lines=[]
            if kind in ('price','transfer'):
                try: index=int(p.get('row','')); row=rows[index]
                except (ValueError, IndexError): raise Rejected('请选择产品。') from None
                if index<0 or row.get('_amendment_fee'): raise Rejected('请选择产品明细。')
                qty=amount(row['合同数量'],'原数量'); selected=amount(p.get('quantity'),'变更数量')
                locked=amount(p.get('locked_quantity','0'),'已履行数量',zero=True)
                if selected+locked>qty: raise Rejected('变更数量超过扣除已履行数量后的可用数量。')
                price=amount(p.get('price'),'新单价')
                before=deepcopy(row)
                if (qty*Decimal(str(row['采购单价']))).quantize(CENT,rounding=ROUND_HALF_UP)!=Decimal(str(row['采购总价'])): raise Rejected('原行金额与数量乘单价不一致，请先核对。')
                remain=qty-selected
                def sized(q, unit):
                    r=deepcopy(row);r.update({'合同数量':str(q),'采购单价':str(unit),'采购总价':str((q*unit).quantize(CENT,rounding=ROUND_HALF_UP))});return r
                remainder=sized(remain,Decimal(str(row['采购单价']))) if remain else None
                changed=sized(selected,price)
                if kind=='price':
                    if price==Decimal(str(row['采购单价'])): raise Rejected('新旧单价相同。')
                    rows[index:index+1]=([remainder] if remainder else [])+[changed]
                    delta_lines=[f"{row['中文品名']}：{selected} {row['计量单位']}，单价 {row['采购单价']} → {price}"]
                else:
                    if b.get('shipped_at'): raise Rejected('合同已确认全部出货，不能转移生产数量。')
                    supplier=str(p.get('supplier','')).strip()
                    if not supplier or supplier==c['supplier']: raise Rejected('请选择另一家供应商。')
                    contact=self.s._contact(db,c['owner'],supplier)
                    try: delivery=date.fromisoformat(str(p.get('delivery',''))).isoformat()
                    except ValueError: raise Rejected('请填写新供应商交期。') from None
                    rows[index:index+1]=[remainder] if remainder else []
                    if not rows or total(rows)<=0: raise Rejected('本次支持部分转厂，请保留原合同剩余产品。')
                    changed.update({'厂商简称':supplier,'厂商编号':'','交货日期':delivery})
                    child={'id':uid(),'supplier':supplier,'contact':contact,'rows':[changed]}
                    delta_lines=[f"{row['中文品名']}：从 {c['supplier']} 转出 {selected} {row['计量单位']} 至 {supplier}；新单价 {price}；交期 {delivery}"]
                delta_lines.append(f'采购核对的已履行数量：{locked}；受影响批次：{scope}')
            else:
                fee=amount(p.get('fee'),'扣减金额')
                if fee!=fee.quantize(CENT) or fee>=total(rows): raise Rejected('扣减金额须小于合同金额且最多两位小数。')
                label=str(p.get('fee_label','')).strip()
                if not label or len(label)>100: raise Rejected('请填写费用项目，最多 100 字。')
                r=deepcopy(rows[0]);r.update({'中文品名':label,'产品编号':'费用调整','合同数量':'1','计量单位':'项','采购币种':next(iter(curr)),'采购单价':str(-fee),'采购总价':str(-fee),'厂商简称':c['supplier'],'分配采购员':b['buyer'],'_amendment_fee':True})
                rows.append(r);delta_lines=[f'{label}：扣减 {fee}；适用范围：{scope}']
            case_id=uid(); next_version=b['version']+1
            d={'kind':kind,'reason':reason,'scope':scope,'before':deepcopy(b['rows']),'after':rows,'source':snapshot(c),'source_version':b['version'],
               'before_total':str(total(b['rows'])),'after_total':str(total(rows)),'currency':next(iter(curr)), 'diff':delta_lines,
               'reviewers':self.s.second_reviewers(self.s.settings(db)),'created':now(),'history':[], 'child':child}
            if child:
                child['number']='DEMO-T-'+case_id[:12].upper()
                child['total']=str(total(child['rows']))
            d['combined_total']=str(total(rows)+(total(child['rows']) if child else 0))
            d['delta']=str(Decimal(d['combined_total'])-Decimal(d['before_total']))
            for part in [dict(id=ident,number=c['number'],rows=rows,contact=b['contact'],version=next_version), *([child|{'version':1}] if child else [])]:
                # Draft child files remain under the readable parent until activation.
                content=contract_bytes(self.s.template,part['rows'],part['contact'],b['buyer'],part['number'],now()[:10])
                fid=self.s._file(db,ident,'amendment_draft',f"{part['number']}-V{part['version']}-变更草稿.xlsx",content)
                if part['id']==ident:d['file_id']=fid
                else:child['file_id']=fid
            d['summary_file']=self.s._file(db,ident,'amendment_summary',f'{c["number"]}-变更对照.pdf',summary_pdf('合同变更对照',[
                c['number'],KINDS[kind],reason,*delta_lines,f"原合同 {d['before_total']} → 原厂调整后 {d['after_total']} {d['currency']}",f"含转厂总额 {d['combined_total']}，总变化 {d['delta']}"]))
            if attachment:
                self.s.validate_document(*attachment)
                d['evidence']=self.s._file(db,ident,'change_evidence','变更依据'+Path(attachment[0]).suffix,attachment[1])
            self.log(d,actor,'保存变更草稿')
            db.execute('INSERT INTO amendment_cases VALUES(?,?,?,?,?)',(case_id,ident,'draft',1,encode(d)))
            return case_id

    def log(self,d,actor,label): d['history'].append({'at':now(),'actor':actor.get('display_name',''),'label':label})

    def act(self, actor, ident, action, revision, note=''):
        with self.s.store.connect(True) as db:
            a=self.get(db,ident); d=a['body']; c=self.s.get_contract(db,a['contract_id']); b=c['body']; self.check(actor,c,db)
            if str(a['revision'])!=str(revision): raise Rejected('变更已被处理，请刷新。',409)
            state=a['state']
            if action in ('approve','reject'):
                from portal_tools.product_workflow.permissions import internal
                if not internal(actor) or actor['id'] not in d['reviewers']: raise Rejected('仅本轮严总或张总可审批。',403)
            else:self.check(actor,c,db,True)
            if action not in ('cancel','reject') and snapshot(c)!=d['source']: raise Rejected('原合同或总表已变化，请撤销本次变更后重新核对。',409)
            transitions={'submit':('draft','review'),'approve':('review','approved'),'reject':('review','rejected'),
                         'send':('approved','sent'),'return':('sent','returned'),'confirm':('returned','effective')}
            if action=='cancel':
                if state not in ('draft','review','approved','rejected'): raise Rejected('已发送的变更不能直接撤销，请先核对供应商。')
                newstate='cancelled'
            else:
                if action not in transitions or state!=transitions[action][0]: raise Rejected('当前阶段不能执行此操作。',409)
                newstate=transitions[action][1]
            if action=='reject' and not note.strip(): raise Rejected('请填写退回原因。')
            if action=='submit':
                b['amendment_pending']=ident
            elif action in ('reject','cancel'):
                if b.get('amendment_pending')==ident:b.pop('amendment_pending',None)
            elif action=='send':
                d['sent_at']=now()
                d['delivery']='本机模拟发送，未联系真实供应商'
            elif action=='return':
                # Simulated signed PDFs are rendered from the exact reviewed workbook.
                from .preview import workbook_pdf
                from pypdf import PdfReader, PdfWriter
                from reportlab.pdfgen import canvas
                def signed(fid):
                    raw=(self.s.store.root/'files'/fid).read_bytes()
                    path=workbook_pdf(self.s.store.root,raw,hashlib.sha256(raw).hexdigest(),contract_layout=True)
                    writer=PdfWriter(clone_from=path)
                    for page in writer.pages:
                        stamp=BytesIO();cv=canvas.Canvas(stamp,pagesize=(float(page.mediabox.width),float(page.mediabox.height)))
                        cv.setFillColorRGB(.8,0,0);cv.setFont('Helvetica',11);cv.drawString(25,25,'SIMULATED SUPPLIER RETURN / TEST ONLY / NOT VALID');cv.save()
                        page.merge_page(PdfReader(stamp).pages[0])
                    out=BytesIO();writer.write(out);return out.getvalue()
                d['return_file']=self.s._file(db,c['id'],'amendment_return','原厂新版-模拟回签.pdf',signed(d['file_id']))
                if d['child']:d['child']['return_file']=self.s._file(db,c['id'],'amendment_return','新厂合同-模拟回签.pdf',signed(d['child']['file_id']))
            elif action=='confirm':
                self.activate(db,c,a,actor)
            self.log(d,actor,{'submit':'采购送审，付款暂停','approve':'领导批准','reject':'退回：'+note[:2000],'cancel':'撤销变更',
                             'send':'模拟发送给相关供应商','return':'模拟收到全部相关供应商回签','confirm':'采购确认全部回签，变更生效'}[action])
            db.execute('UPDATE contracts SET body=?,revision=revision+1 WHERE id=?',(encode(b),c['id']))
            db.execute('UPDATE amendment_cases SET state=?,revision=revision+1,body=? WHERE id=?',(newstate,encode(d),ident))
            if action in ('submit','approve','reject'):
                self.s.event(db,actor['id'], {'submit':'合同变更待领导核实','approve':'合同变更已批准','reject':'合同变更已退回'}[action],c['id'],
                    {'amendment_id':ident,'number':c['number']},d['reviewers'] if action=='submit' else [c['owner']],
                    notify_dingtalk=False)
            return newstate

    def activate(self,db,c,a,actor):
        d=a['body'];b=c['body'];child=d['child']
        def materialize(ident,body,number,source,returned):
            raw=(self.s.store.root/'files'/source).read_bytes();pdf=(self.s.store.root/'files'/returned).read_bytes()
            body['file_id']=self.s._file(db,ident,'generated',f'{number}-V{body["version"]}.xlsx',raw)
            body['stamped_file_id']=self.s._file(db,ident,'stamped',f'{number}-模拟签章.pdf',pdf)
            fid=self.s._file(db,ident,'returned',f'{number}-模拟回签.pdf',pdf);rid=uid()
            db.execute('INSERT INTO returns VALUES(?,?,?,?,?,?)',(rid,ident,body['version'],'demo-amendment-'+rid,encode({'files':[{'id':fid,'name':number+'-模拟回签.pdf'}],'received':now(),'note':'本地模拟变更回签'}),'confirmed'))
            body['confirmed_return']=rid;body['returned_at']=now();body['last_amendment']=a['id']
            from openpyxl import Workbook
            sheet=Workbook();ws=sheet.active;ws.title='变更后合同分配'
            ws.append(HEADERS)
            for row in body['rows']:
                if not row.get('_amendment_fee'): ws.append([row.get(h,'') for h in HEADERS])
            data=BytesIO();sheet.save(data);sheet.close()
            body['shipment_file_id']=self.s._file(db,ident,'shipment',number+'-变更后分配明细.xlsx',data.getvalue())
            body['shipment_rows']=sum(not r.get('_amendment_fee') for r in body['rows'])
            db.execute('INSERT INTO versions VALUES(?,?,?,?)',(ident,body['version'],encode(body),body['file_id']))
        b.update(rows=d['after'],version=d['source_version']+1,signed_date=now()[:10])
        b.pop('amendment_pending',None)
        if child:
            if db.execute('SELECT 1 FROM contracts WHERE number=?',(child['number'],)).fetchone():raise Rejected('转厂合同编号已存在。',409)
            cb={'version':1,'buyer':b['buyer'],'rows':child['rows'],'plan_keys':[],'fingerprints':{},'contact':child['contact'],'signed_date':now()[:10],
                'plan_changed':False,'created':now(),'differences':[],'difference_note':'','confirmed':True,'transfer_from':c['id']}
            materialize(child['id'],cb,child['number'],child['file_id'],child['return_file'])
            db.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?,?)',(child['id'],c['owner'],child['number'],child['supplier'],'fulfillment',1,encode(cb)))
            b.setdefault('transfer_children',[]).append(child['id'])
        materialize(c['id'],b,c['number'],d['file_id'],d['return_file'])
        db.execute("UPDATE contracts SET state='fulfillment' WHERE id=?",(c['id'],))
        for p in self.s.payment_records(db,c['id']):
            if p['state'] in ('review','approved'):
                p['body']['decision_note']='合同变更已生效，请按新版金额重新提交。'
                db.execute("UPDATE payments SET state='rejected',revision=revision+1,body=? WHERE id=?",(encode(p['body']),p['id']))
        paid=sum((Decimal(p['body']['amount']) for p in self.s.payment_records(db,c['id']) if p['state']=='paid'),Decimal(0))
        b['amendment_overpaid']=str(max(Decimal(0),paid-total(b['rows'])))
        self.s.event(db,actor['id'],'合同变更生效（本地测试）',c['id'],{'amendment_id':a['id'],'version':b['version']},[c['owner']],
                     notify_dingtalk=False)
