"""Procurement payment lists, source selection and document lifecycle."""
from contextlib import closing
from datetime import datetime
import secrets
import sqlite3
from zoneinfo import ZoneInfo
from flask import abort, redirect, render_template, request, url_for

from .inventory_store import initialize
from .sales_store import connect
from .purchase_payment_store import KINDS, TEXT_FIELDS, payment_summary, create_payment, change_payment


def register_purchase_payments_v2(app, *, path, guard, mutation, permitted, csrf_token, current_user_id):
    def context():
        return dict(kinds=KINDS, text_fields=TEXT_FIELDS, csrf_token=csrf_token(),
                    can_write=permitted('purchase', 'create'), can_approve=permitted('purchase', 'approve'),
                    can_reverse=permitted('purchase', 'reverse'))

    def kind_param():
        kind = request.args.get('kind', 'payment')
        if kind not in KINDS:
            abort(400)
        return kind

    @app.get('/materials-erp/v2/purchase/payments')
    def materials_erp_v2_payments():
        denied = guard('purchase')
        if denied is not None:
            return denied
        initialize(path())
        kind = kind_param()
        query = request.args.get('q', '').strip()[:160]
        status = request.args.get('status', '')
        if status not in {'', '未审核', '已审核', '已删除'}:
            abort(400)
        page = max(1, min(request.args.get('page', 1, type=int), 100000))
        condition = 'd.kind=? AND (d.doc_no LIKE ? OR d.supplier LIKE ? OR o.order_no LIKE ?)'
        params = [kind, *[f'%{query}%']*3]
        if status:
            condition += ' AND d.status=?'
            params.append(status)
        else:
            condition += " AND d.status!='已删除'"
        with closing(connect(path())) as db, db:
            rows = db.execute(f'''SELECT d.*,o.order_no FROM erp_purchase_payments_v2 d
                JOIN erp_purchase_orders_v2 o ON o.id=d.order_id WHERE {condition}
                ORDER BY d.id DESC LIMIT 51 OFFSET ?''', (*params, (page-1)*50)).fetchall()
        return render_template('materials_erp_purchase_payments.html', kind=kind, rows=rows[:50],
                               has_next=len(rows)>50, page=page, query=query, status=status, **context())

    @app.route('/materials-erp/v2/purchase/payments/new', methods=['GET', 'POST'])
    def materials_erp_v2_payment_create():
        denied = guard('purchase')
        if denied is not None:
            return denied
        if not permitted('purchase', 'create'):
            abort(403)
        initialize(path())
        kind = kind_param()
        order_id = request.args.get('order_id', type=int)
        if 'order_id' in request.args and (order_id is None or not 0 < order_id < 2**63):
            abort(400)
        issue = ''
        values = dict(paid_on=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat(), request_token=secrets.token_urlsafe(24))
        with closing(connect(path())) as db, db:
            order = db.execute("SELECT * FROM erp_purchase_orders_v2 WHERE id=? AND status!='已删除'", (order_id,)).fetchone()
            if order_id and not order:
                abort(404)
            summary = payment_summary(db, order_id) if order else None
            orders = db.execute("SELECT id,order_no,supplier,currency FROM erp_purchase_orders_v2 WHERE status!='已删除' ORDER BY id DESC").fetchall() if not order else []
        if order:
            values.update(amount=str(summary['remaining']), source_revision=order['revision'])
        if request.method == 'POST':
            mutation('purchase')
            values = request.form
            try:
                if not order:
                    raise ValueError('请选择来源采购订单')
                doc_id = create_payment(path(), kind=kind, order_id=order_id,
                    source_revision=int(values.get('source_revision', '')), values=values,
                    request_token=values.get('request_token'), actor_id=current_user_id())
            except (ValueError, sqlite3.IntegrityError) as exc:
                issue = '单据编号或关联资料冲突，请刷新后重试' if isinstance(exc, sqlite3.IntegrityError) else str(exc)
            else:
                return redirect(url_for('materials_erp_v2_payment_detail', doc_id=doc_id))
        return render_template('materials_erp_purchase_payment_detail.html', kind=kind, doc=None,
            order=order, summary=summary, orders=orders, values=values, issue=issue, events=[], **context()), 400 if issue else 200

    @app.route('/materials-erp/v2/purchase/payments/<int:doc_id>', methods=['GET', 'POST'])
    def materials_erp_v2_payment_detail(doc_id):
        denied = guard('purchase')
        if denied is not None:
            return denied
        if doc_id >= 2**63:
            abort(404)
        initialize(path())
        issue, values = '', None
        if request.method == 'POST':
            action = request.form.get('action', '保存')
            permission = {'审核': 'approve', '反审核': 'reverse'}.get(action, 'create')
            mutation('purchase', permission)
            try:
                change_payment(path(), doc_id, action=action, expected_revision=int(request.form.get('revision', '')),
                               actor_id=current_user_id(), values=request.form)
            except (ValueError, sqlite3.IntegrityError) as exc:
                issue = '单据保存冲突，请刷新后重试' if isinstance(exc, sqlite3.IntegrityError) else str(exc)
                values = request.form if action == '保存' else None
            else:
                return redirect(url_for('materials_erp_v2_payment_detail', doc_id=doc_id))
        with closing(connect(path())) as db, db:
            doc = db.execute('SELECT * FROM erp_purchase_payments_v2 WHERE id=?', (doc_id,)).fetchone()
            if not doc:
                abort(404)
            order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (doc['order_id'],)).fetchone()
            summary = payment_summary(db, doc['order_id'])
            events = db.execute("SELECT * FROM erp_operation_log_v2 WHERE entity='purchase_payment' AND entity_id=? ORDER BY id DESC", (doc_id,)).fetchall()
        return render_template('materials_erp_purchase_payment_detail.html', kind=doc['kind'], doc=doc,
            order=order, summary=summary, orders=[], values=dict(doc) if values is None else values,
            issue=issue, events=events, **context()), 400 if issue else 200
