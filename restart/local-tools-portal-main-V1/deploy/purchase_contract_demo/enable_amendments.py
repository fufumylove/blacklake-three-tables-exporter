"""Enable the local-only amendment demo and add three independent examples.
Run with the stopped package's bundled Python; existing data is never reset.
"""
from pathlib import Path
import argparse
import runpy
import json
from copy import deepcopy
import hashlib


def main():
    parser=argparse.ArgumentParser();parser.add_argument('package');args=parser.parse_args()
    base=Path(args.package).resolve()/'程序'
    entry=base/'demo.py'
    if not entry.exists() or not (base/'control.py').exists():raise SystemExit('Not a demo package')
    code=entry.read_text()
    marker="    app.register_blueprint(create_blueprint(store,lambda:USERS,lambda:actor,service.template,lambda:{}))"
    if marker not in code:raise SystemExit('Demo entry point differs; inspect before enabling')
    if "app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO']=True" not in code:
        code = code.replace(marker,"    app.config['PURCHASE_CONTRACT_AMENDMENTS_DEMO']=True\n"+marker)
    code = code.replace("render_template('demo.html',", "render_template('purchase_contract_demo.html',")
    if code != entry.read_text():
        entry.write_text(code)
    env=runpy.run_path(str(entry),run_name='local_amendment_setup')
    s=env['service'];actor=env['ACTORS']['buyer']
    from portal_tools.purchase_contracts.amendments import Amendments
    from portal_tools.purchase_contracts.service import uid,now
    from portal_tools.purchase_contracts.workbooks import encode,contract_bytes
    from portal_tools.purchase_contracts.preview import workbook_pdf
    a=Amendments(s);a.initialize();result=[]
    for tag,kind,title in [('PRICE','price','第二批产品涨价'),('TRANSFER','transfer','原厂产能不足，部分转厂'),('FEE','deduction','取消彩盒包装')]:
        number='DEMO-CHANGE-'+tag
        with s.store.connect(True) as db:
            existing=db.execute('SELECT id FROM contracts WHERE number=?',(number,)).fetchone()
            if existing:
                result.append(dict(number=number,id=existing['id']));continue
            source=next(s.get_contract(db,r['id']) for r in db.execute("SELECT id FROM contracts WHERE owner=? AND state='fulfillment'",(actor['id'],)) if not s.get_contract(db,r['id'])['body'].get('q8_id'))
            supplier=source['supplier'];contact=deepcopy(source['body']['contact']);row=deepcopy(source['body']['rows'][0])
            row.update({'销售合同':'DEMO-CHANGE-SO','客户合同':'DEMO-CHANGE-PO','产品编号':'TEST-'+tag,'中文品名':'变更流程演示杯（虚构）','合同数量':'100','采购单价':'10','采购总价':'1000','交货日期':'2026-12-20','采购合同':number})
            ident=uid();body={'version':1,'buyer':actor['display_name'],'rows':[row],'plan_keys':[],'fingerprints':{},'contact':contact,'signed_date':now()[:10],
                             'created':now(),'plan_changed':False,'differences':[],'difference_note':'独立变更测试合同，不占用现有采购计划','confirmed':True}
            raw=contract_bytes(s.template,[row],contact,actor['display_name'],number,now()[:10])
            body['file_id']=s._file(db,ident,'generated',number+'.xlsx',raw)
            rendered=workbook_pdf(s.store.root,raw,hashlib.sha256(raw).hexdigest(),contract_layout=True).read_bytes()
            signed=env['supplier_mock_return'](rendered)
            body['stamped_file_id']=s._file(db,ident,'stamped',number+'-模拟签章.pdf',signed)
            fid=s._file(db,ident,'returned',number+'-模拟回签.pdf',signed);rid=uid();body['confirmed_return']=rid
            db.execute('INSERT INTO returns VALUES(?,?,?,?,?,?)',(rid,ident,1,'demo-amendment-seed-'+rid,encode({'files':[{'id':fid,'name':number+'-模拟回签.pdf'}],'received':now()}),'confirmed'))
            db.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?,?)',(ident,actor['id'],number,supplier,'fulfillment',1,encode(body)))
            db.execute('INSERT INTO versions VALUES(?,?,?,?)',(ident,1,encode(body),body['file_id']))
            target=next(c['short'] for c in s.shared_contacts(db) if c['short']!=supplier and c.get('full') and '缺资料' not in c['short'])
        # Include an actual local recorded deposit so the financial effect is visible.
        c=s.detail(actor,ident)
        s.lifecycle(actor,ident,{'revision':c['revision'],'action':'payment_submit','kind':'deposit','amount':'300','basis':'amount','expected_date':now()[:10],'token':uid()})
        c=s.detail(actor,ident);pay=c['payments'][0]
        s.lifecycle(env['ACTORS']['yan'],ident,{'revision':c['revision'],'action':'payment_approve','payment_id':pay['id'],'payment_revision':pay['revision']})
        c=s.detail(actor,ident);pay=c['payments'][0]
        s.lifecycle(env['ACTORS']['finance'],ident,{'revision':c['revision'],'action':'paid','payment_id':pay['id'],'payment_revision':pay['revision'],'confirmed':'yes'})
        c=s.detail(actor,ident)
        cid=a.create(actor,ident,dict(contract_revision=c['revision'],kind=kind,row='0',quantity='30' if kind=='transfer' else '40',locked_quantity='20',price='11' if kind=='transfer' else '12',supplier=target,delivery='2026-12-25',fee='80',fee_label='取消彩盒包装',reason=title,scope='第二批尚未生产的产品；本示例已付原厂定金 300 元'))
        result.append(dict(number=number,id=ident,case=cid))
    (base/'amendment_examples.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
