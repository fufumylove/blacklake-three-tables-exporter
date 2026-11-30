from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from flask import Blueprint, abort, g, jsonify, render_template, request, send_file, session
from werkzeug.exceptions import RequestEntityTooLarge

from department_catalog import DEPARTMENTS
from .store import encode
from .service import Rejected, Service, summary, LABELS, now, uid
from .permissions import internal, manager, editor

MAX_UPLOAD=20*1024*1024
EXTENSIONS={'.pdf','.png','.jpg','.jpeg','.webp','.xlsx','.xls','.csv','.docx','.pptx','.zip','.txt','.step','.stp','.ai','.psd'}


def create_blueprint(store,users,current_user):
    bp=Blueprint('product_workflow',__name__,url_prefix='/product-workflow')
    service=Service(store,users)

    @bp.before_request
    def guard():
        actor=current_user()
        if not internal(actor):abort(403)
        g.workflow_actor=actor
        if request.method!='GET':
            incoming=request.headers.get('X-CSRF-Token','')
            expected=session.get('product_workflow_csrf','')
            if not incoming or not expected or not secrets.compare_digest(incoming,expected):abort(403)
            if request.content_length and request.content_length>MAX_UPLOAD+65536:raise RequestEntityTooLarge()

    @bp.errorhandler(Rejected)
    def rejected(exc):return jsonify(error=str(exc)),exc.status

    @bp.errorhandler(RequestEntityTooLarge)
    def too_large(exc):return jsonify(error='上传文件不能超过 20 MB。'),413

    def context(project=None):
        token=session.setdefault('product_workflow_csrf',secrets.token_urlsafe(32))
        active_users=[{k:u.get(k) for k in ('id','username','display_name','department_id')} for u in users() if internal(u)]
        return {'workflow_boot':{'csrf':token,'actor':{'id':g.workflow_actor['id'],'role':g.workflow_actor['role']},'users':active_users,'departments':DEPARTMENTS,'project_id':project},'workflow_labels':LABELS}

    @bp.get('')
    def home():return render_template('product_workflow.html',**context())

    @bp.get('/projects/<project_id>')
    def detail(project_id):
        if not store.project(project_id):abort(404)
        return render_template('product_workflow.html',**context(project_id))

    @bp.get('/api/overview')
    def overview():
        ps=store.projects()
        for p in ps:p['summary']=summary(p)
        with store.connect() as db:
            inbox=[dict(r) for r in db.execute('SELECT e.id,e.project_id,e.kind,e.created,i.read FROM inbox i JOIN events e ON e.id=i.event_id WHERE i.user_id=? ORDER BY e.id DESC LIMIT 100',(g.workflow_actor['id'],))]
        return jsonify(projects=ps,templates=store.templates(),inbox=inbox)

    @bp.get('/api/projects/<project_id>')
    def project_api(project_id):
        p=store.project(project_id)
        if not p:abort(404)
        events=store.history(project_id)
        # Full before/after snapshots stay in the audit store, not every polling response.
        for e in events:
            b=e['body'];e['body']={k:b.get(k) for k in ('actor_name','progress_before','progress_after','unlocked')}
            e['body']['reason']=b.get('payload',{}).get('reason','')
        with store.connect() as db:
            delivery=[dict(r) for r in db.execute("SELECT status,error,attempts FROM outbox WHERE json_extract(body,'$.project_id')=? ORDER BY id DESC LIMIT 20",(project_id,))]
        return jsonify(project=p,summary=summary(p),events=events,attachments=store.files(project_id),can_manage=manager(g.workflow_actor,p),delivery=delivery,notifications_enabled=store.settings()['enabled'])

    @bp.get('/api/projects/<project_id>/history')
    def older_history(project_id):
        if not store.project(project_id):abort(404)
        before=request.args.get('before',type=int)
        events=store.history(project_id,before)
        for e in events:
            b=e['body'];e['body']={k:b.get(k) for k in ('actor_name','progress_before','progress_after','unlocked')}
            e['body']['reason']=b.get('payload',{}).get('reason','')
        return jsonify(events=events)

    @bp.get('/api/projects/<project_id>/events/<int:event_id>')
    def event_api(project_id,event_id):
        with store.connect() as db:
            row=db.execute('SELECT * FROM events WHERE project_id=? AND id=?',(project_id,event_id)).fetchone()
        if not row:abort(404)
        return jsonify(dict(row)|{'body':json.loads(row['body'])})

    @bp.post('/api/commands')
    def commands():
        data=request.get_json(silent=True)
        if not isinstance(data,dict) or not isinstance(data.get('payload',{}),dict):raise Rejected('请求格式无效。')
        if data.get('action')=='attachment':raise Rejected('请使用附件上传入口。')
        if len(encode(data))>512000:raise Rejected('请求内容过大。')
        try:
            result=service.command(g.workflow_actor,data.get('request_id'),data.get('action'),data.get('payload',{}),data.get('project_id'),data.get('expected_revision'))
        except (TypeError,KeyError,AttributeError):raise Rejected('请求内容格式无效，请刷新后重试。')
        return jsonify(result)

    @bp.post('/api/projects/<project_id>/attachments')
    def upload(project_id):
        upload=request.files.get('file')
        if not upload or not upload.filename:raise Rejected('请选择文件。')
        name=Path(upload.filename.replace('\\','/')).name[:200]
        if not name or any(ord(c)<32 for c in name):raise Rejected('文件名无效。')
        if Path(name).suffix.lower() not in EXTENSIONS:raise Rejected('不支持此文件类型。')
        content=upload.stream.read(MAX_UPLOAD+1)
        if len(content)>MAX_UPLOAD:raise RequestEntityTooLarge()
        ident=uid();folder=store.root/'attachments';folder.mkdir(exist_ok=True)
        # Stable ID for a repeated upload command; no user-controlled path components.
        request_id=request.form.get('request_id','')
        if not request_id or len(request_id)>100:raise Rejected('上传请求标识无效。')
        ident=hashlib.sha256(f'{g.workflow_actor["id"]}:{request_id}'.encode()).hexdigest()
        path=folder/ident
        try:
            with path.open('xb') as output:output.write(content)
            created=True
        except FileExistsError:
            created=False
            if hashlib.sha256(path.read_bytes()).digest()!=hashlib.sha256(content).digest():raise Rejected('重复上传内容不一致。',409)
        try:
            payload={'attachment_id':ident,'step_id':request.form.get('step_id'),'name':name,'size':len(content),'sha256':hashlib.sha256(content).hexdigest()}
            try: expected=int(request.form.get('expected_revision','-1'))
            except ValueError:raise Rejected('项目版本无效，请刷新后重试。')
            result=service.command(g.workflow_actor,request_id,'attachment',payload,project_id,expected)
        except Exception:
            if created:
                with store.connect() as db:
                    referenced=db.execute('SELECT 1 FROM attachments WHERE id=?',(ident,)).fetchone()
                if not referenced:path.unlink(missing_ok=True)
            raise
        return jsonify(result)

    @bp.get('/attachments/<attachment_id>')
    def download(attachment_id):
        if not re.fullmatch('[a-f0-9]{64}',attachment_id):abort(404)
        with store.connect() as db:row=db.execute('SELECT * FROM attachments WHERE id=?',(attachment_id,)).fetchone()
        if not row:abort(404)
        path=store.root/'attachments'/attachment_id
        if not path.is_file():abort(404)
        response=send_file(path,as_attachment=True,download_name=row['name'],mimetype='application/octet-stream')
        response.headers['X-Content-Type-Options']='nosniff';response.headers['Cache-Control']='private, no-store'
        return response

    @bp.post('/api/inbox/read')
    def read_inbox():
        ids=(request.get_json(silent=True) or {}).get('ids',[])
        if not isinstance(ids,list) or len(ids)>100:raise Rejected('提醒列表无效。')
        with store.connect(write=True) as db:
            for ident in ids:db.execute('UPDATE inbox SET read=1 WHERE user_id=? AND event_id=?',(g.workflow_actor['id'],ident))
        return jsonify(ok=True)

    @bp.route('/api/settings',methods=['GET','POST'])
    def settings():
        if g.workflow_actor.get('role')!='admin':abort(403)
        if request.method=='POST':
            data=request.get_json(silent=True) or {}
            with store.connect(write=True) as db:
                row=db.execute('SELECT * FROM settings WHERE id=1').fetchone()
                if row['revision']!=data.get('revision'):raise Rejected('通知配置已更新，请刷新。',409)
                value=json.loads(row['body'])
                for k in ('enabled','group_enabled'):value[k]=bool(data.get(k))
                for k in ('group_webhook','group_secret'):
                    if data.get(k):value[k]=str(data[k]).strip()
                if data.get('clear_group'):value.update(group_webhook='',group_secret='')
                url=urlsplit(value['group_webhook'])
                if value['group_webhook'] and (url.scheme!='https' or url.netloc!='oapi.dingtalk.com' or url.path!='/robot/send' or not parse_qs(url.query).get('access_token')):raise Rejected('请填写有效的钉钉 HTTPS 群机器人地址。')
                db.execute('UPDATE settings SET revision=revision+1,body=? WHERE id=1',(encode(value),))
                db.execute('INSERT INTO events(project_id,actor_id,kind,created,body) VALUES(?,?,?,?,?)',('',g.workflow_actor['id'],'notification_settings',now(),encode({'enabled':value['enabled'],'group_enabled':value['group_enabled']})))
                db.execute("UPDATE outbox SET next_attempt=0 WHERE status='pending'")
        with store.connect() as db:
            failures=[dict(r) for r in db.execute("SELECT id,kind,status,attempts,error FROM outbox WHERE status='pending' ORDER BY id DESC LIMIT 50")]
        return jsonify(settings=store.settings(),pending=failures)
    return bp
