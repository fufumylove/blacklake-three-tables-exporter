"""Purchase plan selection and supplier-grouped order conversion."""
import hmac
import secrets
import sqlite3

from flask import abort, redirect, render_template, request, url_for
from itsdangerous import URLSafeTimedSerializer, BadSignature

from .sales_store import connect
from .inventory_store import initialize
from .purchase_supplier import supplier_choices
from .purchase_currency import currency_choices
from .document_people import people_choices
from .procurement_plan_store import plan_rows, convert_plan_lines, close_plan_lines


def register_procurement_plans(app, *, db_path, require_access, current_user_id, csrf_token, can_action):
    @app.route('/materials-erp/v2/purchase/plans', methods=['GET', 'POST'])
    def materials_erp_v2_purchase_plans():
        denied = require_access('materials_erp', url_for('materials_erp_v2_purchase_plans'))
        if denied is not None:
            return denied
        if current_user_id() is None or not can_action('purchase', 'view'):
            abort(403)
        initialize(db_path())
        serializer = URLSafeTimedSerializer(app.secret_key, salt='materials-erp-procurement-plans')
        form_error, status, values = '', 200, request.form if request.method == 'POST' else {}
        if request.args.get('result') and request.method == 'GET':
            try:
                result = serializer.loads(request.args['result'], max_age=86400)
                if result['actor'] != current_user_id():
                    abort(403)
                ids = result['orders']
                if not isinstance(ids, list) or not ids or len(ids) > 500:
                    raise ValueError('生成结果无效')
                with connect(db_path()) as db:
                    orders = db.execute('SELECT id,order_no,supplier,status FROM erp_purchase_orders_v2 WHERE id IN (' + ','.join('?' for _ in ids) + ') ORDER BY id', ids).fetchall()
                return render_template('materials_erp_v2_shortage_result.html', orders=orders)
            except (BadSignature, ValueError, KeyError, TypeError):
                form_error, status = '生成结果链接已过期，请在采购订单列表查看。', 400
        if request.method == 'POST':
            if not can_action('purchase', 'create') or not hmac.compare_digest(str(request.form.get('csrf_token', '')), str(csrf_token())):
                abort(403)
            try:
                signed = serializer.loads(request.form.get('conversion_token', ''), max_age=3600)
                if signed['actor'] != current_user_id():
                    abort(403)
                ids = request.form.getlist('line_id')
                if len(ids) != len(set(ids)) or len(ids) > 500:
                    raise ValueError('计划选择无效，一次最多 500 条')
                if request.form.get('action') == 'close':
                    close_plan_lines(db_path(), identifiers=ids, actor_id=current_user_id())
                    return redirect(url_for('materials_erp_v2_purchase_plans'))
                if request.form.get('action') != 'convert':
                    raise ValueError('请选择转采购或关闭计划')
                fields = ('quantity', 'expected_remaining', 'supplier_id', 'tax_price', 'tax_rate')
                selections = {key: {field: request.form.get(field + ':' + key, '') for field in fields} for key in ids}
                orders = convert_plan_lines(db_path(), selections=selections, currency=request.form.get('currency'),
                    currency_id=request.form.get('currency_id'), people=request.form, actor_id=current_user_id(), nonce=signed['nonce'])
                result = serializer.dumps({'actor': current_user_id(), 'orders': orders})
                return redirect(url_for('materials_erp_v2_purchase_plans', result=result))
            except BadSignature:
                form_error, status = '页面已过期，请核对保留的内容后重新提交。', 400
            except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
                form_error, status = str(exc) if not isinstance(exc, sqlite3.IntegrityError) else '计划已变化，请刷新后重试。', 400
        with connect(db_path()) as db:
            rows = plan_rows(db)
            if request.args.get('plan_id', '').isdigit():
                rows = [row for row in rows if row['plan_id'] == int(request.args['plan_id'])]
            if request.args.get('state', 'open') != 'all':
                rows = [row for row in rows if not row['closed'] and row['remaining']]
            suppliers, currencies, people = supplier_choices(db), currency_choices(db), people_choices(db)
        token = serializer.dumps({'actor': current_user_id(), 'nonce': secrets.token_urlsafe(24)})
        return render_template('materials_erp_v2_procurement_plans.html', rows=rows, suppliers=suppliers,
            currencies=currencies, people=people, values=values, selected=values.getlist('line_id') if values else [],
            conversion_token=token, form_error=form_error, csrf_token=csrf_token(),
            can_write=can_action('purchase', 'create')), status
