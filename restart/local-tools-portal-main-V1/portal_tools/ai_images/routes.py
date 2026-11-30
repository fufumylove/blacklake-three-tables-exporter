"""Every image access resolves an authenticated owner or portal administrator."""
import hashlib
import hmac
import json
import re
import sqlite3
from flask import Blueprint, current_app, jsonify, render_template, request, send_file, url_for
from werkzeug.exceptions import RequestEntityTooLarge
from .config import MODELS,TEMPLATES
from .service import parameters,validate_image
from .store import ImageError


def create_blueprint(store, current_user, context, csrf_token, users):
    bp=Blueprint('ai_images',__name__,url_prefix='/ai-images')

    @bp.app_context_processor
    def navigation():
        return {'ai_images_url': url_for('ai_images.home')}

    @bp.before_request
    def guard():
        user=current_user()
        if not user or not user.get('id') or user.get('account_type')!='internal' or not user.get('is_active',True):
            raise ImageError('请使用有效的内部员工账号登录。',403)
        request.max_content_length=162*1024*1024
        if request.method not in ('GET','HEAD','OPTIONS'):
            supplied=request.headers.get('X-CSRF-Token','')
            if not supplied or not hmac.compare_digest(supplied.encode(),csrf_token().encode()):
                raise ImageError('页面已过期，请刷新重试。',403)

    @bp.after_request
    def private(response):
        response.headers['Cache-Control']='private, no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        return response

    @bp.errorhandler(ImageError)
    def error(exc):
        return jsonify(message=str(exc)),exc.status

    @bp.errorhandler(RequestEntityTooLarge)
    def too_large(exc):
        return jsonify(message='参考图片总大小不能超过 160 MB。'),413

    @bp.errorhandler(OSError)
    @bp.errorhandler(sqlite3.Error)
    def storage_error(exc):
        current_app.logger.error('AI image storage failure: %s',type(exc).__name__)
        return jsonify(message='图片存储暂时不可用，请稍后重试或联系管理员。'),503

    def require_admin():
        if current_user().get('role')!='admin':
            raise ImageError('仅管理员可以操作。',403)

    def view(row):
        result={k:row[k] for k in ('id','user_id','owner','created','state','error','estimate')}
        result['params']=json.loads(row['params'])
        result['usage']=json.loads(row['usage'])
        result['can_delete']=row['user_id']==current_user()['id']
        result['references']=[dict(index=i,url=url_for('ai_images.image',ident=row['id'],index=i,kind='reference')) for i,_ in enumerate(json.loads(row['refs']))]
        result['images']=[dict(index=i,url=url_for('ai_images.image',ident=row['id'],index=i)) for i,_ in enumerate(json.loads(row['outputs']))]
        with store.connect() as db:
            result['previews']=[dict(index=r['image_index'],url=url_for('ai_images.preview',ident=row['id'],index=r['image_index'],v=r['updated'])) for r in db.execute('SELECT * FROM previews WHERE task_id=?',(row['id'],))] if row['state']=='processing' else []
        return result

    @bp.get('/')
    def home():
        return render_template('ai_images.html',**context(),image_csrf=csrf_token(),image_admin=current_user().get('role')=='admin')

    @bp.get('/api/models')
    def models():
        with store.connect() as db:
            enabled=store.config.ready and store.enabled(db)
            quota=store.quota(db,current_user()['id'])
        return jsonify(models=[MODELS[m] for m in store.config.models],templates=TEMPLATES,enabled=enabled,quota=quota)

    @bp.post('/api/tasks')
    def submit():
        key=request.headers.get('Idempotency-Key','')
        if not re.fullmatch(r'[A-Za-z0-9-]{16,80}',key):
            raise ImageError('缺少有效的提交编号。')
        params=parameters(request.form,store.config)
        files=request.files.getlist('images')
        if len(files)>16:
            raise ImageError('最多上传 16 张参考图片。')
        refs=[validate_image(f.read(store.config.max_bytes+1),store.config.max_bytes) for f in files]
        source=request.form.get('source_id','')
        if source:
            with store.connect() as db:
                row=store.require(db,source,current_user())
                try:
                    index=int(request.form.get('source_index','0'))
                    names=json.loads(row['outputs'])
                    if index<0 or index>=len(names): raise ValueError()
                except (ValueError,IndexError):
                    raise ImageError('参考图片不存在。',404)
                refs.append(validate_image((store.directory(source)/names[index]).read_bytes(),50*1024*1024))
        if refs and params['output_format']=='svg':
            raise ImageError('SVG 仅支持文字生成，请移除参考图片。')
        if len(refs)>16:
            raise ImageError('参考图片合计最多 16 张。')
        fingerprint=hashlib.sha256(json.dumps(params,sort_keys=True).encode()+b''.join(hashlib.sha256(r).digest() for r in refs)).hexdigest()
        ident=store.submit(current_user(),key,fingerprint,params,refs)
        return jsonify(id=ident),202

    @bp.get('/api/history')
    def history():
        try: offset=max(0,int(request.args.get('offset',0)))
        except ValueError: raise ImageError('页码无效。')
        with store.connect() as db:
            uid=current_user()['id']
            all_users=current_user().get('role')=='admin' and request.args.get('scope')=='all'
            rows=db.execute('SELECT * FROM tasks WHERE deleted=0'+('' if all_users else ' AND user_id=?')+' ORDER BY created DESC LIMIT 25 OFFSET ?', (offset,) if all_users else (uid,offset)).fetchall()
        return jsonify(items=[view(r) for r in rows],has_more=len(rows)==25)

    @bp.get('/api/tasks/<ident>')
    def task(ident):
        with store.connect() as db: return jsonify(view(store.require(db,ident,current_user())))

    @bp.get('/files/<ident>/<int:index>')
    def image(ident,index):
        with store.connect() as db:
            row=store.require(db,ident,current_user())
            kind=request.args.get('kind','output')
            if kind not in ('output','reference'):
                raise ImageError('图片类型无效。')
            names=json.loads(row['refs' if kind=='reference' else 'outputs'])
            if index>=len(names): raise ImageError('图片不存在。',404)
            name=names[index];fmt=name.rsplit('.',1)[-1]
            directory=store.directory(ident).resolve()
            path=(directory/name).resolve()
            if path.parent!=directory or not path.is_file():
                raise ImageError('图片不存在。',404)
            response=send_file(path,mimetype={'svg':'image/svg+xml','jpeg':'image/jpeg'}.get(fmt,'image/'+fmt),as_attachment=request.args.get('download')=='1',download_name=f'{ident}-{kind}-{index+1}.{fmt}')
            response.headers['Content-Security-Policy']="sandbox; default-src 'none'; style-src 'unsafe-inline'"
            return response

    @bp.get('/previews/<ident>/<int:index>')
    def preview(ident,index):
        with store.connect() as db:
            store.require(db,ident,current_user())
            row=db.execute('SELECT filename FROM previews WHERE task_id=? AND image_index=?',(ident,index)).fetchone()
            if not row: raise ImageError('预览暂未生成。',404)
            return send_file(store.directory(ident)/row['filename'])

    @bp.delete('/api/tasks/<ident>')
    def delete(ident):
        store.delete(ident,current_user()); return jsonify(ok=True)

    @bp.route('/api/admin',methods=['GET','POST'])
    def admin():
        require_admin()
        if request.method=='POST':
            data=request.get_json(silent=True) or {}
            with store.connect() as db:
                if 'enabled' in data:
                    if not isinstance(data['enabled'],bool): raise ImageError('开关参数无效。')
                    db.execute("UPDATE settings SET value=? WHERE key='enabled'",('1' if data['enabled'] else '0',))
                else:
                    try: uid,daily,monthly=(int(data[k]) for k in ('user_id','daily','monthly'))
                    except (ValueError,KeyError,TypeError): raise ImageError('额度必须为整数。')
                    if not 0<=daily<=10000 or not 0<=monthly<=100000 or uid not in [u['id'] for u in users()]: raise ImageError('用户或额度无效。')
                    db.execute('INSERT INTO quotas VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET daily=excluded.daily,monthly=excluded.monthly',(uid,daily,monthly))
        with store.connect() as db:
            result={}
            for name,field in [('users','user_id'),('models',"json_extract(params,'$.model')"),('daily','day'),('monthly','month'),('states','state')]:
                result[name]=[dict(r) for r in db.execute(f'SELECT {field} AS label,COUNT(*) AS tasks,SUM(attempts) AS calls,SUM(estimate) AS estimated_usd FROM tasks GROUP BY {field} ORDER BY label DESC LIMIT 366')]
            result['enabled']=store.enabled(db)
            result['employees']=[dict(id=u['id'],name=u.get('display_name') or u.get('username'),**store.quota(db,u['id'])) for u in users() if u.get('account_type')=='internal']
            result['cost_note']='USD 估算，非精确账单；缺少 usage 的调用费用未知。'
        return jsonify(result)
    return bp
