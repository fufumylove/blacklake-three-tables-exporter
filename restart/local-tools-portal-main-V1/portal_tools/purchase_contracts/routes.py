from __future__ import annotations

import hashlib
import io
import json
import secrets

from flask import jsonify, Blueprint, abort, flash, g, make_response, redirect, render_template, request, send_file, session, url_for
from werkzeug.exceptions import RequestEntityTooLarge

from .service import Rejected, Service, LABELS, now
from .workbooks import CONTACT_FIELDS, REQUIRED_CONTACT, contacts_workbook, digest


def create_blueprint(store, users, current_user, template, context):
    bp = Blueprint('purchase_contracts', __name__, url_prefix='/purchase-contracts')
    service = Service(store, users, template)

    def legacy_redirect(subpath=''):
        target = url_for('purchase_contracts.home') + ('/'+subpath if subpath else '')
        if request.query_string: target += '?' + request.query_string.decode('latin1')
        return redirect(target, code=308)

    @bp.record_once
    def legacy_routes(state):
        state.app.add_url_rule('/tools/purchase-contracts', 'purchase_contracts.legacy_home', legacy_redirect, methods=['GET','POST'], strict_slashes=False)
        state.app.add_url_rule('/tools/purchase-contracts/<path:subpath>', 'purchase_contracts.legacy_path', legacy_redirect, methods=['GET','POST'])

    @bp.before_request
    def guard():
        actor = current_user()
        with store.connect() as db:
            if not service.allowed(actor, db): abort(403)
        g.purchase_actor = actor
        if request.method != 'GET':
            supplied = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token','')
            token = session.get('purchase_contracts_csrf','')
            if not supplied or not token or not secrets.compare_digest(supplied,token): abort(403)
            if request.content_length and request.content_length > 21 * 1024 * 1024: raise RequestEntityTooLarge()

    def approval_only(actor, settings):
        return (service.reviewer(actor, settings) and actor.get("role") != "admin"
                and actor["id"] != settings.get("reviewer1_id")
                and actor["id"] not in settings.get("buyers", {}).values())

    def page_context():
        with store.connect() as db:
            finance = service.is_finance(g.purchase_actor, service.settings(db))
            reviewer = service.reviewer(g.purchase_actor, service.settings(db))
            reviewer_home = approval_only(g.purchase_actor, service.settings(db))
        return dict(context(), pc_actor=g.purchase_actor, pc_labels=LABELS, pc_fields=CONTACT_FIELDS, pc_required_fields=REQUIRED_CONTACT, pc_today=now()[:10], pc_reviewer=reviewer, pc_approval_only=reviewer_home, pc_finance=finance,
            pc_csrf=session.setdefault('purchase_contracts_csrf',secrets.token_urlsafe(32)))

    from .amendment_routes import pending_reviews, register as register_amendments
    register_amendments(bp, service, page_context)

    @bp.errorhandler(Rejected)
    @bp.errorhandler(ValueError)
    def rejected(exc):
        if request.method == 'GET': return str(exc), getattr(exc,'status',400)
        flash(str(exc))
        endpoint = {'save_contact':'suppliers','import_contacts':'suppliers','configure':'setup','import_plan':'setup','shipment_status':'shipments'}.get(request.endpoint.rsplit('.',1)[-1], 'home')
        return redirect(url_for('purchase_contracts.'+endpoint))

    @bp.errorhandler(RequestEntityTooLarge)
    def too_large(exc):
        return '上传文件不能超过 20 MB。',413

    def upload():
        item = request.files.get('file')
        if not item or not item.filename or not item.filename.lower().endswith('.xlsx'): raise Rejected('请选择 xlsx 文件。')
        content = item.stream.read(20*1024*1024+1)
        if len(content)>20*1024*1024: raise RequestEntityTooLarge()
        return content

    def workspace(section, batch_form=None, batch_error=''):
        historical = section == 'tasks' and request.args.get('historical')=='1'
        data = service.overview(g.purchase_actor,request.args.get('q',''),historical,max(1,request.args.get('page',1,type=int)),
            stage=request.args.get('stage','') if section=='contracts' and request.args.get('deleted')!='1' else None)
        data['queues']=service.workflow_queues(g.purchase_actor)
        data['config_revision']=digest(data['settings'])
        with store.connect() as db:
            data['sources']=[dict(r) for r in db.execute('SELECT id,file_id,created FROM plan_sources ORDER BY id DESC LIMIT 20')] if g.purchase_actor.get('role')=='admin' or g.purchase_actor['id']==data['settings'].get('uploader_id') else []
            data['source_archived']=bool(db.execute('SELECT 1 FROM plan_sources LIMIT 1').fetchone())
            for contact in data['contacts']: contact['documents']=service.supplier_documents(db,contact['short'])
        if section == 'finance' and not service.is_finance(g.purchase_actor,data['settings']): abort(403)
        if section == 'approvals':
            if not data['is_reviewer']: abort(403)
            data['queues']['amendments'] = pending_reviews(service, g.purchase_actor)
        selected = next((c for c in data['contacts'] if c['short']==request.args.get('supplier')), {})
        from portal_tools.product_workflow.permissions import internal
        active = [{k:u.get(k,'') for k in ('id','display_name','username')} for u in users() if internal(u)] if section=='setup' and g.purchase_actor.get('role')=='admin' else []
        return render_template('purchase_contracts.html',**page_context(), pc=data, pc_users=active,
            pc_selected=selected, pc_deleted=section=='contracts' and request.args.get('deleted')=='1', pc_historical=historical, pc_query=request.args.get('q',''), pc_section=section, pc_batch=batch_form or {}, pc_batch_error=batch_error)

    @bp.get('', strict_slashes=False)
    def home():
        with store.connect() as db:
            if approval_only(g.purchase_actor, service.settings(db)):
                return workspace("approvals")
        if request.args.get('supplier'):
            return redirect(url_for('purchase_contracts.suppliers',supplier=request.args['supplier']))
        return workspace('tasks')

    @bp.get('/contracts', strict_slashes=False)
    def contracts(): return workspace('contracts')

    @bp.get('/contracts/<ident>/download')
    def original_download(ident):
        from .q8_contracts import original_contract, workbook
        contract, original = original_contract(service, g.purchase_actor, ident)
        key = request.args.get('template') or original['template']
        content = workbook(original, key)
        filename = contract['number'].replace('/', '-').replace(chr(92), '-') or '采购合同'
        if request.args.get('view') == 'preview':
            from .preview import workbook_pdf
            try:
                pdf = workbook_pdf(store.root, content, hashlib.sha256(content).hexdigest())
            except (RuntimeError, OSError):
                return '预览暂时无法生成，请返回合同详情下载 Excel。', 503
            return inline_file(pdf, filename + '.pdf', 'application/pdf')
        response = send_file(io.BytesIO(content), as_attachment=True, download_name=filename + '.xlsx',
                            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @bp.get('/shipments', strict_slashes=False)
    def shipments():
        from .shipment_tracking import overview
        data = overview(service, g.purchase_actor, request.args.get('q', ''),
                        request.args.get('status', 'all'), request.args.get('page', 1, type=int), request.args.get('filters', '{}'))
        return render_template('purchase_contract_shipments.html', **page_context(),
                               pc_section='shipments', shipments=data)

    @bp.get('/shipments/filter-options')
    def shipment_filter_options():
        from .shipment_tracking import filter_options
        response = jsonify(filter_options(service, g.purchase_actor, request.args.get('column', ''),
                           request.args.get('q', ''), request.args.get('status', 'all'), request.args.get('filters', '{}')))
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @bp.post('/shipments/<ident>/status')
    def shipment_status(ident):
        from .shipment_tracking import set_status
        set_status(service, g.purchase_actor, ident, request.form.get('shipped', ''),
                   request.form.get('revision', type=int))
        flash('已出运状态已保存。')
        return redirect(url_for('purchase_contracts.shipments', q=request.form.get('q', ''),
                                status=request.form.get('status', 'all'), page=request.form.get('page', 1, type=int),
                                filters=request.form.get('filters', '{}')))

    @bp.get('/suppliers', strict_slashes=False)
    def suppliers(): return workspace('suppliers')

    @bp.get('/setup', strict_slashes=False)
    def setup(): return workspace('setup')

    @bp.get('/approvals', strict_slashes=False)
    def approvals(): return workspace('approvals')

    @bp.get('/finance', strict_slashes=False)
    def finance(): return workspace('finance')

    @bp.post('/stamp')
    def stamp():
        from .stamps import configure_stamp
        item=request.files.get('file')
        content=item.stream.read(5*1024*1024+1) if item and item.filename else None
        configure_stamp(service,g.purchase_actor,request.form,content)
        flash('印章配置已保存，待盖章合同将按配置处理。')
        return redirect(url_for('purchase_contracts.setup'))

    @bp.post('/supplier-document')
    def supplier_document():
        item=request.files.get('file')
        if not item or not item.filename: raise Rejected('请选择开票资料附件。')
        service.upload_document(g.purchase_actor,request.form.get('supplier',''),item.filename,item.stream.read(20*1024*1024+1),request.form.get('contact_revision',''))
        flash('开票资料已共享存档。')
        return redirect(url_for('purchase_contracts.suppliers',supplier=request.form.get('supplier')))

    @bp.post('/contracts/<ident>/workflow')
    def workflow(ident):
        item=request.files.get('file')
        attachment=(item.filename,item.stream.read(20*1024*1024+1)) if item and item.filename else None
        service.lifecycle(g.purchase_actor,ident,dict(request.form)|{'revision':request.form.get('revision',type=int)},attachment)
        flash('处理结果已记录。')
        return redirect(url_for('purchase_contracts.detail',ident=ident))

    @bp.post('/wecom/configure')
    def wecom_configure():
        from .wecom import configure
        configure(service,g.purchase_actor,request.form)
        flash('企业微信通知配置已保存。')
        return redirect(url_for('purchase_contracts.setup'))

    @bp.post('/wecom/retry')
    def wecom_retry():
        from .wecom import retry
        retry(service,g.purchase_actor,request.form.get('event_id',type=int),request.form.get('recipient',type=int))
        flash('失败项已重新排队。')
        return redirect(url_for('purchase_contracts.setup'))

    @bp.post('/configure')
    def configure():
        service.configure(g.purchase_actor,{k:request.form.get(k) for k in ('uploader_id','reviewer1_id','reviewer2_id','reviewer3_id','finance_id')} |
            {'buyers':{key[6:]:value for key,value in request.form.items() if key.startswith('buyer:')},
             'config_revision':request.form.get('config_revision',''), 'emails':{key[6:]:value for key,value in request.form.items() if key.startswith('email:')}})
        flash('流程人员配置已保存。'); return redirect(url_for('purchase_contracts.setup'))

    @bp.post('/import')
    def import_plan():
        result = service.import_plan(g.purchase_actor,upload())
        flash('内容与已导入版本相同，未创建重复待办。' if result.get('duplicate') else
            ('首次基线已建立，未自动创建历史待办。' if result['baseline'] else
             f'计划已更新：新增 {result["added"]} 组，变化 {result["changed"]} 组，移除 {result["removed"]} 组。'))
        return redirect(url_for('purchase_contracts.setup'))

    @bp.post('/contacts')
    def save_contact():
        service.save_contacts(g.purchase_actor,[{k:request.form.get(k,'') for k in CONTACT_FIELDS}], expected=request.form.get('contact_revision',''))
        flash('供应商资料已保存。'); return redirect(url_for('purchase_contracts.suppliers',supplier=request.form.get('short')))

    @bp.post('/contacts/import')
    def import_contacts():
        service.import_contacts(g.purchase_actor,upload(),library_revision=request.form.get('library_revision','')); flash('共享供应商资料已更新。')
        return redirect(url_for('purchase_contracts.suppliers'))

    @bp.get('/contacts/download')
    def download_contacts():
        data = service.overview(g.purchase_actor)
        contacts = data['contacts']; known = {c['short'] for c in contacts}
        with store.connect() as db:
            shorts = {r['supplier'] for r in db.execute('SELECT DISTINCT supplier FROM plans') if r['supplier']}
        contacts += [{'short':s} for s in sorted(shorts-known)]
        return send_file(io.BytesIO(contacts_workbook(contacts)),as_attachment=True,download_name='供应商合同资料维护表.xlsx')

    @bp.post('/historical')
    def historical():
        if request.form.get('action') == 'cancel':
            service.cancel_historical(g.purchase_actor,request.form.getlist('key'))
            flash('已取消所选补办待办，记录已回到历史基线，可再次补办。')
        else:
            service.historical(g.purchase_actor,request.form.getlist('key'))
            flash('已加入对应采购员的个人待办。')
            if g.purchase_actor.get('role') == 'admin':
                return redirect(url_for('purchase_contracts.home',historical='1'))
        return redirect(url_for('purchase_contracts.home'))

    @bp.post('/generate')
    def generate():
        if request.form.get('mode') == 'batch':
            suppliers = request.form.getlist('supplier')
            entries = [{'supplier':name,'number':request.form.get('number:'+name,''),
                'signed_date':request.form.get('signed_date','')} for name in suppliers]
            try:
                identifiers = service.generate_batch(g.purchase_actor, entries)
            except (Rejected, ValueError) as exc:
                return workspace('tasks', {'selected':suppliers,
                    'numbers':{e['supplier']:e['number'] for e in entries},
                    'signed_date':request.form.get('signed_date','')}, str(exc)), getattr(exc,'status',400)
            flash(f'已生成 {len(identifiers)} 份合同，请逐份查阅确认后送审。')
            return redirect(url_for('purchase_contracts.home'))
        ident = service.generate(g.purchase_actor,request.form)
        return redirect(url_for('purchase_contracts.detail',ident=ident))

    def notice_destination(ident):
        # Browsers omit URL fragments when requesting the login page. Resolve
        # the stored event after login, when the current reader is known.
        with store.connect() as db:
            contract = service.get_contract(db, ident)
            if not service.readable(g.purchase_actor, contract, db):
                abort(403)
            event = db.execute(
                'SELECT kind, body FROM events WHERE contract_id=? AND id=?',
                (ident, request.args.get('notice', type=int)),
            ).fetchone()
        if not event:
            abort(404)
        body = json.loads(event['body'])
        params = {'ident': ident}
        if body.get('amendment_id'):
            params['amendment'] = body['amendment_id']
        elif body.get('payment_id'):
            params['_anchor'] = 'payment-' + body['payment_id']
        elif body.get('change_id'):
            params['_anchor'] = 'change-' + body['change_id']
        elif event['kind'] in ('采购已确认送审', '审批通过', '审批退回', '合同已生成，待采购确认'):
            params['_anchor'] = 'approval-confirmation'
        else:
            params['_anchor'] = 'contract-records'
        return redirect(url_for('purchase_contracts.detail', **params))

    @bp.get('/contracts/<ident>')
    def detail(ident):
        if 'notice' in request.args:
            return notice_destination(ident)
        contract = service.detail(g.purchase_actor, ident)
        if request.args.get('view') == 'progress':
            from .progress import timeline
            partial = request.headers.get('X-Contract-View') == 'timeline'
            name = '_purchase_contract_progress.html' if partial else 'purchase_contract_progress.html'
            return render_template(name, **page_context(), contract=contract, progress=timeline(contract)), {
                'Cache-Control': 'private, no-store', 'Vary': 'X-Contract-View'
            }
        from .progress import timeline
        from .workspace import contract_card, document_files
        from .amendment_routes import detail_context
        amendment_context = detail_context(service, g.purchase_actor, contract)
        card = contract_card(contract)
        data = service.overview(g.purchase_actor, stage=request.args.get('stage') or card['ui_stage'])
        queue = data['approvals'] if contract.get('can_approve') else data['board']['rows']
        documents = document_files(contract)
        for document in documents:
            document['preview'] = url_for('purchase_contracts.preview', ident=document['id'])
            document['download'] = url_for('purchase_contracts.file', ident=document['id'])
        if contract['body'].get('q8_id') and contract['body'].get('q8_template'):
            for document in documents: document['active'] = False
            params = dict(ident=ident, template=contract['body']['q8_template'])
            documents.insert(0, dict(label='合同全文', active=True,
                preview=url_for('purchase_contracts.original_download', view='preview', **params),
                download=url_for('purchase_contracts.original_download', **params)))
        return render_template('purchase_contract_detail.html', **page_context(), contract=contract,
            documents=documents, selected_document=next((d for d in documents if d['active']), None),
            pc_section='detail', progress=timeline(contract), card=card, detail_queue=queue,
            detail_stage=data['board']['selected'], detail_count=len(queue), **amendment_context)

    @bp.post('/contracts/<ident>/returns/upload')
    def upload_return(ident):
        items = request.files.getlist('files')
        total = 0
        attachments = []
        try:
            if len(items) > 10: raise Rejected('每次最多上传 10 个回签文件。')
            for item in items:
                content = item.stream.read(20 * 1024 * 1024 - total + 1)
                total += len(content)
                if total > 20 * 1024 * 1024: raise RequestEntityTooLarge()
                attachments.append((item.filename or '', content))
            service.upload_return(g.purchase_actor, ident, attachments,
                request.form.get('revision', type=int), request.form.get('version', type=int),
                request.form.get('note', ''))
        except Rejected as exc:
            if exc.status == 403: abort(403)
            flash(str(exc))
        else:
            flash('回签文件已上传，请预览核对后确认有效回签。')
        return redirect(url_for('purchase_contracts.detail', ident=ident, _anchor='contract-returns'))

    @bp.post('/contracts/<ident>/action')
    def action(ident):
        service.transition(g.purchase_actor,ident,dict(request.form) | {'revision':request.form.get('revision',type=int),
            'confirmed':request.form.get('confirmed')=='yes'})
        if request.form.get('action') == 'delete':
            flash('合同已移入已删除，关联计划已释放，可使用新合同编号重新生成。')
            return redirect(url_for('purchase_contracts.contracts',deleted='1'))
        flash('合同记录已恢复，保持作废状态；如需重做，请从个人待办使用新合同编号生成。' if request.form.get('action')=='restore' else '合同进度已更新。'); return redirect(url_for('purchase_contracts.detail',ident=ident))

    def get_file(ident):
        if len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident): abort(404)
        with store.connect() as db:
            row = db.execute('SELECT * FROM files WHERE id=?',(ident,)).fetchone()
            if not row: abort(404)
            if row['contract_id']:
                c = service.get_contract(db,row['contract_id'])
                if not service.readable(g.purchase_actor,c,db): abort(403)
            elif row['kind']=='billing':
                if not db.execute('SELECT 1 FROM supplier_documents WHERE file_id=?',(ident,)).fetchone(): abort(404)
            elif row['kind']=='plan_source':
                if g.purchase_actor['id']!=service.settings(db)['uploader_id'] and g.purchase_actor.get('role')!='admin': abort(403)
            elif row['kind']=='stamp':
                if g.purchase_actor.get('role')!='admin': abort(403)
            else: abort(403)
            path = store.root/'files'/ident
            if not path.is_file(): abort(404)
            return dict(row),path

    @bp.get('/files/<ident>')
    def file(ident):
        row,path = get_file(ident)
        if row['kind']=='generated':
            from .preview import contract_excel
            content = contract_excel(path, row['hash'])
            response = send_file(io.BytesIO(content),as_attachment=True,download_name=row['name'],
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        else:
            response = send_file(path,as_attachment=True,download_name=row['name'])
        response.headers['X-Content-Type-Options']='nosniff'; response.headers['Cache-Control']='private, no-store'
        return response

    def inline_file(source, filename, mimetype):
        response = send_file(source, mimetype=mimetype, download_name=filename,
                             as_attachment=request.args.get('download') == '1')
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @bp.get('/files/<ident>/preview')
    def preview(ident):
        from pathlib import Path
        from .preview import preview_pdf, verified_content, workbook_pdf
        record, path = get_file(ident)
        name = record['name']
        suffix = Path(name).suffix.lower()
        try:
            if record['kind'] in ('generated', 'amendment_draft'):
                pdf = preview_pdf(store.root, path, record['hash'])
            else:
                content = verified_content(path, record['hash'])
                if record['kind'] == 'shipment' and suffix == '.xlsx':
                    from .shipment_preview import shipment_table
                    response = make_response(render_template('purchase_contract_shipment_preview.html',
                        table=shipment_table(content), filename=name, file_id=ident))
                    response.headers['X-Content-Type-Options'] = 'nosniff'
                    response.headers['Cache-Control'] = 'private, no-store'
                    return response
                if suffix != '.xlsx':
                    formats = {'.pdf': ('application/pdf', b'%PDF-'),
                               '.png': ('image/png', b'\x89PNG\r\n\x1a\n'),
                               '.jpg': ('image/jpeg', b'\xff\xd8\xff'),
                               '.jpeg': ('image/jpeg', b'\xff\xd8\xff')}
                    if suffix not in formats:
                        abort(415)
                    mime, signature = formats[suffix]
                    if not content.startswith(signature):
                        raise ValueError('附件内容与文件格式不符。')
                    return inline_file(io.BytesIO(content), name, mime)
                from zipfile import BadZipFile, ZipFile
                try:
                    with ZipFile(io.BytesIO(content)) as archive:
                        if 'xl/workbook.xml' not in archive.namelist():
                            raise ValueError('附件不是有效的 Excel 工作簿。')
                except BadZipFile:
                    raise ValueError('附件不是有效的 Excel 工作簿。') from None
                pdf = workbook_pdf(store.root, content, record['hash'])
        except (RuntimeError, OSError):
            return '预览暂时无法生成，请返回上一页下载原文件。', 503
        return inline_file(pdf, Path(name).stem + '.pdf', 'application/pdf')

    return bp
