"""Searchable master lists and independent, versioned maintenance tabs."""
import json
import sqlite3
from io import BytesIO
from flask import send_file, jsonify, abort, redirect, render_template, request, url_for

from .inventory_store import initialize, add_master
from .sales_store import connect
from .master_store import KINDS, TABLES, record, query_records, update_master, used, disable_reason, next_master_code
from .master_fields import FIELDS, FIELD_LABELS, field_text, decorate_record
from .product_unit import unit_choices
from . import product_fields
from .product_image import read_upload
from .currency_defaults import DEFAULTS as CURRENCY_DEFAULTS, CHOICES as CURRENCY_CHOICES


def register_master_v2(app, *, path, guard, mutation, permitted, csrf_token, current_user_id):
    def context():
        with connect(path()) as db:
            warehouses = [dict(r) for r in db.execute('SELECT * FROM erp_warehouses_v2 ORDER BY code')]
            departments = query_records(db, 'department')
            units = unit_choices(db)
            product_choices = {key: product_fields.choices(db, key) for key in product_fields.RELATIONS}
        return dict(product_categories=product_fields.CATEGORIES, product_choices=product_choices, kinds=KINDS, warehouses=warehouses, departments=departments, units=units, master_fields=FIELDS, currency_defaults=CURRENCY_DEFAULTS, currency_choices=CURRENCY_CHOICES, field_labels=FIELD_LABELS, field_text=field_text, csrf_token=csrf_token(), can_write=permitted('master', 'create'), can_print=permitted('master', 'print'))

    @app.route('/materials-erp/v2/master', methods=['GET', 'POST'])
    def materials_erp_v2_master():
        denied = guard('master')
        if denied is not None:
            return denied
        initialize(path())
        kind = request.args.get('kind') or request.form.get('kind') or 'product'
        if kind not in KINDS:
            abort(404)
        error, status_code = '', 200
        if request.method == 'POST':
            mutation('master')
            try:
                if request.form.get('action', 'create') != 'create':
                    raise ValueError('请打开资料详情后修改')
                add_master(path(), kind, code=request.form.get('code'), name=request.form.get('name'), unit=request.form.get('unit', ''), unit_id=request.form.get('unit_id'), warehouse_id=request.form.get('warehouse_id') or None, details=request.form.get('details', ''), fields=request.form, actor_id=current_user_id(), image=read_upload(request.files.get('image')) if kind == 'product' else None)
                return redirect(url_for('materials_erp_v2_master', kind=kind))
            except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
                error = '编码已存在，请检查编码和所属仓库。' if isinstance(exc, sqlite3.IntegrityError) else str(exc)
                status_code = 400
        q = request.args.get('q', '').strip()[:160]
        state = request.args.get('status', 'all')
        values = request.form if error else {}
        try:
            page = max(1, int(request.args.get('page', '1')))
            with connect(path()) as db:
                rows = query_records(db, kind, q, state)
                if request.method == 'GET' and request.args.get('create') == '1':
                    values = {'code': '' if kind == 'product' else next_master_code(db, kind)}
                if request.method == 'GET' and kind == 'product' and 'category_code' in request.args:
                    return jsonify(code=product_fields.next_code(db, request.args['category_code']))
        except ValueError:
            return '筛选条件无效', 400
        pages = max(1, (len(rows) + 49) // 50)
        page = min(page, pages)
        return render_template('materials_erp_v2_master.html', **context(), kind=kind, rows=rows[(page-1)*50:page*50], total=len(rows), page=page, pages=pages, q=q, state=state, error=error, values=values), status_code

    @app.route('/materials-erp/v2/master/<kind>/<int:identifier>', methods=['GET', 'POST'])
    def materials_erp_v2_master_detail(kind, identifier):
        denied = guard('master')
        if denied is not None:
            return denied
        if kind not in KINDS:
            abort(404)
        initialize(path())
        with connect(path()) as db:
            if not record(db, kind, identifier):
                abort(404)
        if request.method == 'GET' and kind == 'product' and request.args.get('image') == '1':
            with connect(path()) as db:
                picture = db.execute('SELECT data FROM erp_product_images_v2 WHERE product_id=?', (identifier,)).fetchone()
            if not picture:
                abort(404)
            response = send_file(BytesIO(picture['data']), mimetype='image/png', max_age=0)
            response.headers['Cache-Control'] = 'private, no-store'
            response.headers['X-Content-Type-Options'] = 'nosniff'
            return response
        error, status_code = '', 200
        if request.method == 'POST':
            mutation('master')
            try:
                update_master(path(), kind, identifier, values=request.form, expected_revision=int(request.form.get('revision', '')), actor_id=current_user_id(), action=request.form.get('action', 'save'), reason=request.form.get('reason', ''), image=read_upload(request.files.get('image')) if kind == 'product' and request.form.get('action', 'save') == 'save' else None)
                return redirect(url_for('materials_erp_v2_master_detail', kind=kind, identifier=identifier))
            except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
                error = '编码已存在，请检查编码和所属仓库。' if isinstance(exc, sqlite3.IntegrityError) else str(exc)
                status_code = 400
        with connect(path()) as db:
            item = decorate_record(db, record(db, kind, identifier))
            has_image = kind == 'product' and bool(db.execute('SELECT 1 FROM erp_product_images_v2 WHERE product_id=?', (identifier,)).fetchone())
            relations = []
            relation_fields = {'product': [('unit_id', 'unit', '计量单位资料')],
                               'location': [('warehouse_id', 'warehouse', '所属仓库')],
                               'employee': [('department_id', 'department', '所属部门')],
                               'department': [('parent_id', 'department', '上级部门')]}
            for key, target_kind, label in relation_fields.get(kind, []):
                if item.get(key):
                    target = record(db, target_kind, item[key])
                    relations.append(dict(label=label, kind=target_kind, id=item[key],
                        text=(f"{target['code']} · {target['name']}" + ('（已停用）' if not target['active'] else '')) if target else '资料不可用',
                        available=bool(target)))
            locked = used(db, kind, item)
            blocked = disable_reason(db, kind, item) if item['active'] and kind in TABLES else ''
            history = [dict(r) for r in db.execute('SELECT * FROM erp_master_history_v2 WHERE kind=? AND record_id=? ORDER BY id DESC LIMIT 100', (kind, identifier))]
            for h in history:
                h['before'], h['after'] = json.loads(h['before_json']), json.loads(h['after_json'])
        values = dict(item)
        revision = item['revision']
        if error:
            revision = request.form.get('revision', '')
            if request.form.get('action', 'save') == 'save':
                values.update({k:request.form[k] for k in ['code','name','unit','unit_id','warehouse_id','details', *FIELD_LABELS] if k in request.form})
        dirty = bool(error and request.form.get('action', 'save') == 'save')
        unit_snapshot = json.loads(item.get('unit_json', '{}'))
        return render_template('materials_erp_v2_master_detail.html', **context(), kind=kind, item=item, values=values, revision=revision, error=error, locked=locked, blocked=blocked, history=history, lifecycle=kind in TABLES, dirty=dirty, unit_snapshot=unit_snapshot, relations=relations, has_image=has_image), status_code
