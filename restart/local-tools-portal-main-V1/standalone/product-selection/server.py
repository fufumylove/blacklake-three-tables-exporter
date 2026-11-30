import io, json, os, re, secrets, sqlite3, time, uuid, warnings
from pathlib import Path
from datetime import timedelta
from flask import Flask, request, session, jsonify, render_template, redirect, send_from_directory, abort, g
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from PIL import Image, ImageOps, UnidentifiedImageError
from store import connect, initialize
from history import append_event, validate_sources

FIELDS = ['name_zh','name_en','category','color_zh','color_en','capacity','dimensions','materials_zh','materials_en','features_zh','features_en','description_zh','description_en','notes','status','series_id']

def create_app(config=None):
    app = Flask(__name__)
    app.config.update(SECRET_KEY=os.environ.get('SELECTION_SECRET'), DATA_DIR=os.environ.get('SELECTION_DATA','/tmp/selection-dev'), AUTH_DB=os.environ.get('SELECTION_AUTH_DB',''), MAX_CONTENT_LENGTH=65*1024*1024, SESSION_COOKIE_NAME='og_selection', SESSION_COOKIE_PATH='/selection', SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=True, PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
    if config: app.config.update(config)
    app.wsgi_app=ProxyFix(app.wsgi_app,x_for=1)
    if not app.secret_key: raise RuntimeError('SELECTION_SECRET is required')
    root=Path(app.config['DATA_DIR']); root.mkdir(parents=True,exist_ok=True)
    photos=root/'photos'; photos.mkdir(exist_ok=True)
    dbpath=root/'catalog.db'; initialize(dbpath)
    dummy=generate_password_hash(secrets.token_urlsafe(24))
    # sqlite URI is explicit so the authentication source can never be created.
    def lookup(column,value):
        db=sqlite3.connect('file:'+app.config['AUTH_DB']+'?mode=ro',uri=True)
        db.row_factory=sqlite3.Row
        try: return db.execute('SELECT * FROM users WHERE '+column+'=?',(value,)).fetchone()
        finally: db.close()
    def allowed(u):
        return u and u['is_active'] and u['account_type']=='internal' and (not u['expires_at'] or u['expires_at']>time.time())
    @app.before_request
    def guard():
        if not request.path.startswith('/selection/'): abort(404)
        if request.path.startswith('/selection/static/') or request.path=='/selection/health': return
        if 'csrf' not in session: session['csrf']=secrets.token_urlsafe(32)
        if request.method not in ('GET','HEAD','OPTIONS'):
            token=request.headers.get('X-CSRF-Token') or request.form.get('csrf','')
            if not secrets.compare_digest(token,session['csrf']): return jsonify(error='页面已过期，请刷新后重试'),403
        if request.path in ('/selection/login','/selection/health') or request.path.startswith('/static/') or request.path.startswith('/selection/static/'): return
        u=lookup('id',session.get('uid',-1))
        if not allowed(u):
            session.pop('uid',None)
            if '/api/' in request.path: return jsonify(error='请重新登录'),401
            return redirect('/selection/login')
        g.user=u
    @app.after_request
    def headers(r):
        r.headers['X-Content-Type-Options']='nosniff'; r.headers['Cache-Control']='no-store'
        r.headers['X-Frame-Options']='DENY'
        r.headers['X-Robots-Tag']='noindex, nofollow, noarchive'
        r.headers['Referrer-Policy']='no-referrer'
        r.headers['Content-Security-Policy']="default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
        return r
    @app.errorhandler(413)
    def large(e): return jsonify(error='本次图片总大小不能超过 60 MB'),413
    @app.errorhandler(400)
    def bad(e): return jsonify(error='提交格式不正确'),400
    @app.route('/selection/login',methods=['GET','POST'])
    def login():
        error=''
        if request.method=='POST':
            ip=request.remote_addr or ''
            with connect(dbpath) as db:
                db.execute('DELETE FROM attempts WHERE ts<?',(time.time()-900,))
                count=db.execute('SELECT COUNT(*) FROM attempts WHERE ip=?',(ip,)).fetchone()[0]
                if count>=15: return render_template('login.html',error='尝试过于频繁，请 15 分钟后再试'),429
                db.execute('INSERT INTO attempts VALUES (?,?)',(ip,time.time()))
            u=lookup('username',request.form.get('username','').strip())
            valid=check_password_hash(u['password_hash'] if u else dummy,request.form.get('password',''))
            if valid and allowed(u):
                session.clear(); session.update(uid=u['id'],csrf=secrets.token_urlsafe(32)); session.permanent=True
                return redirect('/selection/')
            error='账号或密码不正确，或账号没有内部访问权限'
        return render_template('login.html',error=error)
    @app.post('/selection/logout')
    def logout(): session.clear(); return redirect('/selection/login')
    @app.get('/selection/health')
    def health(): return jsonify(ok=True)
    @app.get('/selection/')
    def index(): return render_template('index.html',is_admin=g.user['role']=='admin')
    @app.get('/selection/static/<path:name>')
    def asset(name): return send_from_directory(app.static_folder,name)
    @app.get('/selection/photos/<name>')
    def photo(name):
        if not re.fullmatch(r'[a-f0-9]{32}\.jpg',name): abort(404)
        return send_from_directory(photos,name)
    @app.get('/selection/api/catalog')
    def catalog():
        with connect(dbpath) as db:
            products=[dict(json.loads(r['data']),id=r['id'],keycode=r['keycode'] or '',version=r['version']) for r in db.execute('SELECT * FROM products ORDER BY updated DESC')]
            series=[dict(r) for r in db.execute('SELECT * FROM series ORDER BY id')]
        return jsonify(products=products,series=series,csrf=session['csrf'],is_admin=g.user['role']=='admin')
    @app.get('/selection/api/history')
    def history():
        if g.user['role']!='admin': return jsonify(error='仅管理员可查看操作历史'),403
        entity_id=request.args.get('product_id','')
        if entity_id and not re.fullmatch(r'[a-f0-9]{32}',entity_id): abort(400)
        cursor=request.args.get('before','')
        if cursor and (not cursor.isdigit() or len(cursor)>18): abort(400)
        where=[];params=[]
        if entity_id: where.append("entity='product' AND entity_id=?");params.append(entity_id)
        if cursor: where.append('id<?');params.append(int(cursor))
        with connect(dbpath) as db:
            rows=db.execute('SELECT * FROM operation_history'+(' WHERE '+' AND '.join(where) if where else '')+' ORDER BY id DESC LIMIT 31',params).fetchall()
            creator=None
            if entity_id:
                row=db.execute("SELECT actor_name,at FROM operation_history WHERE entity='product' AND entity_id=? AND action='create' ORDER BY id LIMIT 1",(entity_id,)).fetchone()
                if row: creator=dict(row)
        records=[]
        for row in rows[:30]:
            record={k:row[k] for k in ('id','entity','entity_id','action','actor_name','at')}
            after=json.loads(row['after_json'])
            record['name']=after.get('name_zh') or after.get('name_en') or after.get('keycode') or '未命名产品'
            record['keycode']=after.get('keycode','')
            record['changes']=json.loads(row['changes_json']);record['sources']=json.loads(row['sources_json'])
            records.append(record)
        return jsonify(records=records,creator=creator,next_before=records[-1]['id'] if len(rows)>30 else None)
    @app.post('/selection/api/series')
    def series():
        data=request.get_json(); zh=str(data.get('name_zh','')).strip(); en=str(data.get('name_en','')).strip()
        if not zh or len(zh)>100 or len(en)>150: return jsonify(error='请填写系列名称（最多 100 字）'),400
        try:
            with connect(dbpath) as db:
                cursor=db.execute('INSERT INTO series(name_zh,name_en) VALUES (?,?)',(zh,en))
                append_event(db,entity='series',entity_id=cursor.lastrowid,action='create',actor=g.user,at=time.time(),before=None,after={'name_zh':zh,'name_en':en})
        except sqlite3.IntegrityError: return jsonify(error='该系列已存在'),409
        return jsonify(ok=True)
    @app.post('/selection/api/products')
    def save():
        try: data=json.loads(request.form.get('data','{}'))
        except ValueError: abort(400)
        if not isinstance(data,dict): abort(400)
        key=str(data.get('keycode','')).strip()
        if len(key)>100: return jsonify(error='Keycode 最多 100 字'),400
        pid=str(data.get('id') or uuid.uuid4().hex)
        if not re.fullmatch(r'[a-f0-9]{32}',pid): abort(400)
        clean={k:str(data.get(k,'')).strip() for k in FIELDS}
        if any(len(v)>5000 for v in clean.values()): return jsonify(error='单个字段不能超过 5000 字'),400
        if clean['status'] not in ('draft','ready'): clean['status']='draft'
        incoming=request.files.getlist('photos'); created=[]
        try:
            with connect(dbpath) as db:
                db.execute('BEGIN IMMEDIATE')
                old=db.execute('SELECT * FROM products WHERE id=?',(pid,)).fetchone()
                if old and data.get('version')!=old['version']: return jsonify(error='资料已被其他人修改，请重新打开后编辑'),409
                if not old and data.get('id'): return jsonify(error='产品不存在'),404
                if clean['series_id'] and not db.execute('SELECT 1 FROM series WHERE id=?',(clean['series_id'],)).fetchone(): return jsonify(error='系列不存在'),400
                sources=validate_sources(db,data.get('sources',[]))
                if old and any(s['kind']=='duplicate' for s in sources): raise ValueError('复制产品必须另存为新产品')
                existing={p['name'] for p in json.loads(old['data']).get('photos',[])} if old else set()
                keep=data.get('photos',[])
                if not isinstance(keep,list) or any(not isinstance(p,dict) or p.get('name') not in existing for p in keep): abort(400)
                if len(keep)+len(incoming)>12: return jsonify(error='每个产品最多 12 张图片'),400
                if len({p['name'] for p in keep})!=len(keep): abort(400)
                clean['photos']=[{'name':p['name'],'angle':str(p.get('angle',''))[:100]} for p in keep]
                angles=json.loads(request.form.get('angles','[]'))
                for i,file in enumerate(incoming):
                    raw=file.read(10*1024*1024+1)
                    if len(raw)>10*1024*1024: raise ValueError('单张图片不能超过 10 MB')
                    with warnings.catch_warnings():
                        warnings.simplefilter('error',Image.DecompressionBombWarning)
                        img=Image.open(io.BytesIO(raw))
                        if img.format not in ('JPEG','PNG','WEBP') or img.width*img.height>25000000: raise ValueError('请使用 JPG、PNG 或 WebP 图片，最多 2500 万像素')
                        img=ImageOps.exif_transpose(img).convert('RGB'); img.thumbnail((2400,2400))
                    name=uuid.uuid4().hex+'.jpg'; dest=photos/name; created.append(dest); img.save(dest,quality=88)
                    clean['photos'].append({'name':name,'angle':str(angles[i] if i<len(angles) else '')[:100]})
                order=data.get('photo_order')
                if order is not None:
                    expected=[p['name'] for p in keep]+['new:'+str(i) for i in range(len(incoming))]
                    if not isinstance(order,list) or sorted(order)!=sorted(expected): raise ValueError('图片排序无效')
                    mapping=dict(zip(expected,clean['photos']))
                    clean['photos']=[mapping[k] for k in order]
                now=time.time()
                ver=old['version']+1 if old else 1
                db.execute('INSERT INTO products VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET keycode=excluded.keycode,data=excluded.data,version=excluded.version,updated=excluded.updated',(pid,key or None,json.dumps(clean,ensure_ascii=False),ver,now))
                before=dict(json.loads(old['data']),keycode=old['keycode'] or '') if old else None
                append_event(db,entity='product',entity_id=pid,action='edit' if old else 'create',actor=g.user,at=now,before=before,after=dict(clean,keycode=key),sources=sources)
        except (ValueError,OSError,UnidentifiedImageError,Image.DecompressionBombError,Image.DecompressionBombWarning,sqlite3.IntegrityError) as e:
            for f in created: f.unlink(missing_ok=True)
            return jsonify(error=('Keycode 已存在' if 'products.keycode' in str(e) else '保存失败，请重试') if isinstance(e,sqlite3.IntegrityError) else '图片无法读取或不符合大小/格式要求' if not isinstance(e,ValueError) else str(e)),400
        except Exception:
            for f in created: f.unlink(missing_ok=True)
            raise
        return jsonify(ok=True,id=pid)
    return app

if __name__=='__main__': create_app().run(host='127.0.0.1',port=8776)
