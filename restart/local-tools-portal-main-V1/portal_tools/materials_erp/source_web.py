"""Order-driven document creation with source and destination permissions."""
from datetime import datetime
from decimal import Decimal
import hmac
from pathlib import Path
import secrets
import sqlite3
from zoneinfo import ZoneInfo

from flask import abort, redirect, render_template, request, url_for

from .sales_store import connect
from .document_people import people_choices, inventory_people_fields, people_labels, TASK_PEOPLE_FIELDS
from .inventory_store import initialize, quantity, create_inventory_doc, create_task_from_sales


def register_source_v2(app, *, db_path, require_access, current_user_id, csrf_token, can_action):
    def guard(source, destination):
        denied = require_access('materials_erp', request.path)
        if denied is not None:
            return denied
        if current_user_id() is None or not all((can_action(source, 'view'), can_action(destination, 'view'), can_action(destination, 'create'))):
            abort(403)
        if request.method == 'POST' and not hmac.compare_digest(str(request.form.get('csrf_token', '')), str(csrf_token())):
            abort(403)

    def error_message(exc):
        return '单号已存在或关联资料无效，请核对后重试。' if isinstance(exc, sqlite3.IntegrityError) else str(exc)

    def suggested(prefix):
        return prefix + '-' + datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d%H%M%S') + '-' + secrets.token_hex(2).upper()

    @app.route('/materials-erp/v2/inventory/from/<source_kind>/<int:order_id>', methods=['GET', 'POST'])
    def materials_erp_v2_inventory_from_order(source_kind, order_id):
        if source_kind not in {'sales', 'purchase'}:
            abort(404)
        denied = guard(source_kind, 'inventory')
        if denied is not None:
            return denied
        path = Path(db_path())
        initialize(path)
        sales = source_kind == 'sales'
        table = 'sales_orders_v2' if sales else 'erp_purchase_orders_v2'
        line_table = 'sales_order_lines_v2' if sales else 'erp_purchase_lines_v2'
        source_column = 'sales_line_id' if sales else 'purchase_line_id'
        kind = '销售出库' if sales else '采购入库'
        with connect(path) as db:
            db.execute('BEGIN')
            order = db.execute(f'SELECT * FROM {table} WHERE id=?', (order_id,)).fetchone()
            if not order:
                abort(404)
            source_blocked = '请先审核来源订单，再生成出入库单' if order['status'] != '已审核' else ''
            rows = []
            for source in db.execute(f'SELECT * FROM {line_table} WHERE order_id=? ORDER BY id', (order_id,)).fetchall():
                product = db.execute('SELECT * FROM erp_products_v2 WHERE code=? COLLATE NOCASE AND active=1', (source['product_code'],)).fetchone() if sales else db.execute('SELECT * FROM erp_products_v2 WHERE id=? AND active=1', (source['product_id'],)).fetchone()
                completed = sum((Decimal(r[0]) for r in db.execute(f"SELECT l.quantity FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id WHERE l.{source_column}=? AND l.retired=0 AND d.status='已审核'", (source['id'],))), Decimal(0))
                remaining = max(Decimal(0), Decimal(source['quantity']) - completed)
                rows.append({'source_id':source['id'], 'product':dict(product) if product else None, 'code':source['product_code'] if sales else (product['code'] if product else '已停用商品'), 'name':source['product_name'] if sales else (product['name'] if product else ''), 'ordered':source['quantity'], 'completed':completed, 'remaining':remaining, 'warehouse_id':None if sales else source['planned_warehouse_id']})
            people = people_choices(db)
            locations = db.execute('SELECT l.*,w.name AS warehouse_name FROM erp_locations_v2 l JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id WHERE l.active=1 AND w.active=1 ORDER BY w.code,l.code').fetchall()
        form_error = source_blocked if request.method == 'POST' else ''
        form_values = request.form if request.method == 'POST' else {}
        if request.method == 'POST' and not source_blocked:
            try:
                ids = request.form.getlist('source_id')
                allowed = {str(r['source_id']):r for r in rows}
                if not ids or len(ids) != len(set(ids)) or not set(ids).issubset(allowed) or len(ids) > 500:
                    raise ValueError('来源明细无效，请刷新后重新制单')
                places = {str(l['id']):l for l in locations}
                lines = []
                for key in ids:
                    amount = quantity(request.form.get('quantity:' + key, '') or '0')
                    if amount == 0:
                        continue
                    row = allowed[key]
                    if not row['product']:
                        raise ValueError('商品尚未建立或已停用，请先维护基础资料')
                    if amount > row['remaining']:
                        raise ValueError('本次数量超过来源订单尚未完成数量，请刷新核对')
                    location = places.get(request.form.get('location:' + key))
                    if not location:
                        raise ValueError('每条有数量的明细都须选择有效仓位')
                    lines.append({'product_id':row['product']['id'], 'warehouse_id':location['warehouse_id'], 'location_id':location['id'], 'quantity':str(amount), source_column:int(key)})
                doc_id = create_inventory_doc(path, doc_no=request.form.get('doc_no'), kind=kind, lines=lines, actor_id=current_user_id(), people=request.form)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                form_error = error_message(exc)
            else:
                return redirect(url_for('materials_erp_v2_inventory_detail', doc_id=doc_id))
        return render_template('materials_erp_v2_from_order.html', people=people, people_fields=inventory_people_fields(kind), active_module=source_kind, kind=kind, order=order, rows=rows, locations=locations, csrf_token=csrf_token(), suggested_no=suggested('XSCK' if sales else 'CGRK'), source_kind=source_kind, source_blocked=source_blocked, source_status=order['status'], form_values=form_values, form_error=form_error), 400 if form_error or source_blocked else 200

    @app.route('/materials-erp/v2/inventory/from-task/<int:task_id>/<operation>', methods=['GET', 'POST'])
    def materials_erp_v2_inventory_from_task(task_id, operation):
        if operation not in {'issue', 'finish'}:
            abort(404)
        denied = guard('production', 'inventory')
        if denied is not None:
            return denied
        path = Path(db_path())
        initialize(path)
        kind = '生产领料' if operation == 'issue' else '完工入库'
        with connect(path) as db:
            db.execute('BEGIN')
            task = db.execute('SELECT t.*,b.product_id FROM erp_production_tasks_v2 t JOIN erp_boms_v2 b ON b.id=t.bom_id WHERE t.id=?', (task_id,)).fetchone()
            if not task:
                abort(404)
            source_blocked = '请先审核生产任务，再生成领料或完工单据' if task['status'] != '已审核' else ''
            rows = []
            if operation == 'issue':
                requirements = [dict(r) for r in db.execute('SELECT material_id AS product_id,required AS ordered,issued AS completed FROM erp_reservations_v2 WHERE task_id=? ORDER BY id', (task_id,))]
            else:
                completed = sum((Decimal(r[0]) for r in db.execute("SELECT l.quantity FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id WHERE d.task_id=? AND d.kind='完工入库' AND l.retired=0 AND d.status='已审核'", (task_id,))), Decimal(0))
                requirements = [dict(product_id=task['product_id'], ordered=task['quantity'], completed=completed)]
            for requirement in requirements:
                product = db.execute('SELECT * FROM erp_products_v2 WHERE id=?', (requirement['product_id'],)).fetchone()
                rows.append({'source_id':requirement['product_id'], 'product':dict(product) if product and product['active'] else None, 'code':product['code'] if product else '', 'name':product['name'] if product else '', 'ordered':requirement['ordered'], 'completed':requirement['completed'], 'remaining':max(Decimal(0),Decimal(requirement['ordered'])-Decimal(requirement['completed'])), 'warehouse_id':task['warehouse_id'] if operation == 'issue' else None})
            people = people_choices(db)
            locations = db.execute('SELECT l.*,w.name AS warehouse_name FROM erp_locations_v2 l JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id WHERE l.active=1 AND w.active=1 ORDER BY w.code,l.code').fetchall()
        form_error = source_blocked if request.method == 'POST' else ''
        form_values = request.form if request.method == 'POST' else {}
        if request.method == 'POST' and not source_blocked:
            try:
                ids = request.form.getlist('source_id')
                allowed = {str(r['source_id']):r for r in rows}
                if not ids or len(ids) != len(set(ids)) or not set(ids).issubset(allowed) or len(ids)>500:
                    raise ValueError('任务用料明细无效，请刷新后重试')
                places = {str(l['id']):l for l in locations}
                lines = []
                for key in ids:
                    amount = quantity(request.form.get('quantity:'+key, '') or '0')
                    if amount == 0:
                        continue
                    row = allowed[key]
                    if not row['product'] or amount > row['remaining']:
                        raise ValueError('商品不可用或数量超出任务未完成数量')
                    place = places.get(request.form.get('location:'+key))
                    if not place:
                        raise ValueError('请选择有效仓位')
                    lines.append(dict(product_id=int(key),warehouse_id=place['warehouse_id'],location_id=place['id'],quantity=str(amount)))
                doc_id = create_inventory_doc(path, doc_no=request.form.get('doc_no'), kind=kind, task_id=task_id, lines=lines, actor_id=current_user_id(), people=request.form)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                form_error = error_message(exc)
            else:
                return redirect(url_for('materials_erp_v2_inventory_detail',doc_id=doc_id))
        return render_template('materials_erp_v2_from_order.html', people=people, people_fields=inventory_people_fields(kind), active_module='production', kind=kind, order={'order_no':task['task_no']}, source_url=url_for('materials_erp_v2_task_detail',task_id=task_id), rows=rows, locations=locations, csrf_token=csrf_token(), suggested_no=suggested('SCLL' if operation=='issue' else 'WGRK'), source_kind='production', source_blocked=source_blocked, source_status=task['status'], form_values=form_values, form_error=form_error), 400 if form_error or source_blocked else 200

    @app.route('/materials-erp/v2/production/from-sales/<int:line_id>', methods=['GET', 'POST'])
    def materials_erp_v2_task_from_sales(line_id):
        denied = guard('sales', 'production')
        if denied is not None:
            return denied
        path = Path(db_path())
        initialize(path)
        with connect(path) as db:
            db.execute('BEGIN')
            source = db.execute('SELECT l.*,o.order_no,o.status FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE l.id=?', (line_id,)).fetchone()
            if not source:
                abort(404)
            source_blocked = '请先审核销售订单，再生成生产任务' if source['status'] != '已审核' else ''
            boms = db.execute("SELECT b.id,b.version FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE p.code=? COLLATE NOCASE AND b.status='已审核' AND p.active=1 ORDER BY b.id DESC", (source['product_code'],)).fetchall()
            warehouses = db.execute('SELECT * FROM erp_warehouses_v2 WHERE active=1 ORDER BY code').fetchall()
            planned = sum((Decimal(r[0]) for r in db.execute("SELECT quantity FROM erp_production_tasks_v2 WHERE sales_line_id=? AND status IN ('未审核','已审核')", (line_id,))), Decimal(0))
            remaining = max(Decimal(0), Decimal(source['quantity']) - planned)
            people = people_choices(db)
        form_error = source_blocked if request.method == 'POST' else ''
        form_values = request.form if request.method == 'POST' else {}
        if request.method == 'POST' and not source_blocked:
            try:
                task_id = create_task_from_sales(path, sales_line_id=line_id, bom_id=int(request.form.get('bom_id', '')), warehouse_id=int(request.form.get('warehouse_id', '')), task_no=request.form.get('task_no'), task_quantity=request.form.get('quantity'), actor_id=current_user_id(), people=request.form)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                form_error = error_message(exc)
            else:
                return redirect(url_for('materials_erp_v2_task_detail', task_id=task_id))
        return render_template('materials_erp_v2_from_sales.html', people=people, people_fields=TASK_PEOPLE_FIELDS, source=source, boms=boms, warehouses=warehouses, planned=planned, remaining=remaining, csrf_token=csrf_token(), suggested_no=suggested('SCRW'), source_blocked=source_blocked, source_status=source['status'], form_values=form_values, form_error=form_error), 400 if form_error or source_blocked else 200
