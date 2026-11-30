"""Routes are unavailable unless the local demo explicitly opts in."""
import json
from decimal import Decimal
from flask import current_app, abort, g, request, render_template, redirect, url_for, flash
from .amendments import Amendments, STATES, KINDS
from .service import Rejected


def pending_reviews(service, actor):
    if not current_app.config.get('PURCHASE_CONTRACT_AMENDMENTS_DEMO'):
        return []
    Amendments(service).initialize()
    pending = []
    with service.store.connect() as db:
        rows = db.execute("SELECT id, contract_id, body FROM amendment_cases WHERE state='review' ORDER BY rowid DESC")
        for row in rows:
            body = json.loads(row['body'])
            if actor['id'] not in body['reviewers']:
                continue
            contract = service.get_contract(db, row['contract_id'])
            if service.readable(actor, contract, db):
                pending.append(dict(id=row['id'], contract_id=contract['id'],
                                    contract=contract, kind=KINDS[body['kind']]))
    return pending


def detail_context(service, actor, contract):
    """Local demo context shared by the contract's amendment dialog."""
    if not current_app.config.get('PURCHASE_CONTRACT_AMENDMENTS_DEMO'):
        return {}
    changes = Amendments(service)
    changes.initialize()
    with service.store.connect() as db:
        cases = [dict(r) | {'body': json.loads(r['body'])} for r in db.execute(
            'SELECT * FROM amendment_cases WHERE contract_id=? ORDER BY rowid DESC', (contract['id'],))]
        selected = next((a for a in cases if a['id'] == request.args.get('amendment')), cases[0] if cases else None)
        contacts = service.shared_contacts(db)
    paid = Decimal(contract['paid_total'])
    eligible = contract['state'] in ('waiting_return', 'return_review', 'fulfillment') and not contract['body'].get('q8_id')
    can_create = eligible and actor['id'] == contract['owner'] and not any(
        a['state'] in ('draft', 'review', 'approved', 'sent', 'returned') for a in cases)
    return dict(amendment_available=bool(cases or can_create), cases=cases, selected=selected,
        states=STATES, kinds=KINDS, contacts=contacts, paid=paid, can_create=can_create,
        after_balance=Decimal(selected['body']['after_total'])-paid if selected else None)


def register(bp,service,page_context):
    changes=Amendments(service)
    def enabled():
        if not current_app.config.get('PURCHASE_CONTRACT_AMENDMENTS_DEMO'):abort(404)
        changes.initialize()

    @bp.get('/amendments')
    def amendment_index():
        enabled();items=[];contracts=[]
        with service.store.connect() as db:
            for r in db.execute('SELECT id FROM contracts ORDER BY rowid DESC'):
                c=service.get_contract(db,r['id'])
                if service.readable(g.purchase_actor,c,db):
                    if c['owner']==g.purchase_actor['id'] and c['state'] in ('waiting_return','return_review','fulfillment') and not c['body'].get('q8_id'): contracts.append(c)
                    for row in db.execute('SELECT * FROM amendment_cases WHERE contract_id=? ORDER BY rowid DESC',(c['id'],)):
                        items.append(dict(row)|{'body':json.loads(row['body']),'contract':c})
        return render_template('purchase_contract_amendments.html',**page_context(),pc_section='amendments',items=items,contracts=contracts,states=STATES,kinds=KINDS,contract=None)

    @bp.route('/contracts/<ident>/amendments',methods=['GET','POST'])
    def amendment_detail(ident):
        enabled();actor=g.purchase_actor
        contract=service.detail(actor,ident)
        if request.method=='POST':
            try:
                action=request.form.get('action')
                if action=='create':
                    f=request.files.get('evidence');attachment=None
                    if f and f.filename:
                        raw=f.stream.read(20*1024*1024+1)
                        if len(raw)>20*1024*1024:raise Rejected('依据文件不能超过 20 MB。')
                        attachment=(f.filename,raw)
                    cid=changes.create(actor,ident,request.form,attachment)
                else:
                    cid=request.form.get('case_id','')
                    with service.store.connect() as db:
                        if changes.get(db,cid)['contract_id']!=ident:abort(404)
                    if action=='confirm' and request.form.get('confirmed')!='yes': raise Rejected('请先勾选已核对全部回签。')
                    changes.act(actor,cid,action,request.form.get('revision'),request.form.get('note',''))
                flash('已保存。发送和回签均为本机模拟。')
                return redirect(url_for('purchase_contracts.detail',ident=ident,amendment=cid))
            except Rejected as exc:
                if exc.status==403:abort(403)
                flash(str(exc))
                return redirect(url_for('purchase_contracts.detail',ident=ident,amendment=request.form.get('case_id') or 'open'))
        return redirect(url_for('purchase_contracts.detail',ident=ident,amendment=request.args.get('case') or 'open'))
