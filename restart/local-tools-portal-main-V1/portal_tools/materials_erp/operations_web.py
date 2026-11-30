"""User-facing entry points for the new ERP ledger."""
from pathlib import Path
from decimal import Decimal
import hmac
import sqlite3
import secrets

from flask import abort, redirect, render_template, request, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .inventory_store import (initialize, create_inventory_doc,
                              approve_inventory_doc, reverse_inventory_doc, create_bom,
                              approve_bom, reverse_bom, update_bom, create_task_from_sales, approve_task, reverse_task, update_task)
from .task_lifecycle import change_task_state
from .stocktake_store import create_stocktake, set_stocktake_approval
from .purchase_supplier import supplier_choices, SUPPLIER_FIELDS
from .purchase_currency import currency_choices
from .document_people import people_choices, inventory_people_fields, people_labels, TASK_PEOPLE_FIELDS
from .purchase_contract import PARTY_FIELDS, TERM_FIELDS, LINE_FIELDS, decode, contract_values, defaults as purchase_defaults
from .purchase_tracking import purchase_tracking
from .purchase_store import create_purchase_order, set_purchase_approval, shortage_plan, create_purchase_from_plan, update_purchase_order, delete_purchase_draft, next_purchase_order_no
from .sales_store import connect
from .amounts import gross_amount
from .related_documents import related_documents
from .print_web import register_print_v2
from .purchase_import_web import register_purchase_import_v2
from .print_settings import PAPERS, read_print_settings, save_print_settings
from .source_web import register_source_v2
from .purchase_payment_web import register_purchase_payments_v2
from .purchase_payment_store import payment_summary
from .workspace_web import register_workspace_v2
from .q8_web import register_q8_sync
from .stocktake_web import register_stocktake_v2
from .procurement_plan_web import register_procurement_plans
from .procurement_plan_store import save_plan, pending_plans
from .inventory_web import register_inventory_detail_v2
from .master_web import register_master_v2
from .list_view import document_grid
from .audit_query import query_audit, ENTITIES as AUDIT_ENTITIES
from .stock_query import stock_grid
from .entry_form import entry_rows
from .detail_rows import new_row_keys, row_has_values
from .permission_store import (MODULES, ACTIONS, init_permissions, create_role,
                               set_role_permissions, set_membership)


def register_operations_v2(app, *, db_path, require_access, current_user_id, csrf_token, can_write, can_action=None, list_users=None):
    def permitted(module, action):
        return can_action(module, action) if can_action is not None else (True if action == 'view' else can_write())

    register_q8_sync(app, db_path=db_path, require_access=require_access, current_user_id=current_user_id, can_action=permitted)
    register_procurement_plans(app, db_path=db_path, require_access=require_access, current_user_id=current_user_id, csrf_token=csrf_token, can_action=permitted)
    register_workspace_v2(app, require_access=require_access, current_user_id=current_user_id, can_action=permitted, can_write=can_write)
    register_print_v2(app, db_path=db_path, require_access=require_access, current_user_id=current_user_id, can_action=permitted, list_users=list_users)
    register_purchase_import_v2(app, db_path=db_path, require_access=require_access, current_user_id=current_user_id, csrf_token=csrf_token, can_action=permitted)
    register_source_v2(app, db_path=db_path, require_access=require_access, current_user_id=current_user_id, csrf_token=csrf_token, can_action=permitted)

    def guard(module):
        denied = require_access('materials_erp', url_for('materials_erp_v2_master'))
        if denied is not None:
            return denied
        if current_user_id() is None or not permitted(module, 'view'):
            abort(403)

    def mutation(module, action='create'):
        if not permitted(module, action) or not hmac.compare_digest(str(request.form.get('csrf_token', '')), str(csrf_token())):
            abort(403)

    def path():
        return Path(db_path())

    def error(exc):
        if isinstance(exc, sqlite3.IntegrityError):
            return '编码或单号已存在，或关联资料无效。', 409
        return str(exc), 400

    register_purchase_payments_v2(app, path=path, guard=guard, mutation=mutation, permitted=permitted,
                                  csrf_token=csrf_token, current_user_id=current_user_id)

    register_stocktake_v2(app, path=path, guard=guard, mutation=mutation, permitted=permitted,
                         csrf_token=csrf_token, current_user_id=current_user_id)

    register_inventory_detail_v2(app, path=path, guard=guard, mutation=mutation, permitted=permitted,
                                 csrf_token=csrf_token, current_user_id=current_user_id)

    register_master_v2(app, path=path, guard=guard, mutation=mutation, permitted=permitted,
                       csrf_token=csrf_token, current_user_id=current_user_id)

    def purchase_contract_form(*, complete=False):
        keys = ('order_on', *PARTY_FIELDS, *TERM_FIELDS)
        values = {key: request.form.get(key, '') for key in keys if complete or key in request.form}
        # A selection made without JS still takes the new supplier's defaults.
        # The browser marks which selection the editable contact fields belong to.
        selected = request.form.get('supplier_id', '')
        if selected and request.form.get('supplier_values_for') != selected:
            for key in SUPPLIER_FIELDS:
                values.pop(key, None)
        return values

    @app.route('/materials-erp/v2/purchase', methods=['GET', 'POST'])
    def materials_erp_v2_purchase():
        denied = guard('purchase')
        if denied is not None:
            return denied
        initialize(path())
        form_error, response_status = '', 200
        values = request.form if request.method == 'POST' else {}
        if request.method == 'POST':
            mutation('purchase')
        try:
            entries = entry_rows(request.form if request.method == 'POST' else None,
                                 ('product_id', 'quantity', 'tax_price', 'tax_rate', *LINE_FIELDS), limit=50, initial=8)
        except ValueError as exc:
            return error(exc)
        if request.method == 'POST':
            try:
                for key, label in (('order_on', '单据日期'), ('buyer_name', '需方')):
                    if key in request.form and not request.form[key].strip():
                        raise ValueError(f'请填写{label}')
                core_fields = ('product_id', 'quantity', 'tax_price', 'tax_rate')
                count = len(request.form.getlist('product_id'))
                if any(len(request.form.getlist(key)) != count for key in core_fields):
                    raise ValueError('采购明细无效')
                if any(len(request.form.getlist(key)) not in (0, count) for key in LINE_FIELDS):
                    raise ValueError('采购明细无效')
                lines = []
                for row in entries:
                    if not any(value.strip() for value in row.values()):
                        continue
                    lines.append({**row, 'tax_price': row['tax_price'] or '0', 'tax_rate': row['tax_rate'] or '0'})
                order_id = create_purchase_order(path(), order_no=request.form.get('order_no'), supplier=request.form.get('supplier'), currency=request.form.get('currency'), lines=lines, actor_id=current_user_id(), supplier_id=request.form.get('supplier_id'), currency_id=request.form.get('currency_id'), contract=purchase_contract_form(), people=request.form)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                form_error, response_status = error(exc)
            else:
                if request.form.get('after_save') == 'new':
                    return redirect(url_for('materials_erp_v2_purchase', create=1))
                return redirect(url_for('materials_erp_v2_purchase_detail', order_id=order_id))
        with connect(path()) as db:
            products = db.execute('SELECT * FROM erp_products_v2 WHERE active=1 ORDER BY code').fetchall()
            rows = [dict(row) for row in db.execute("SELECT o.id AS order_id,o.order_no,o.supplier,o.currency,o.status,p.code,p.name,p.unit,l.quantity,l.tax_price,l.tax_rate FROM erp_purchase_orders_v2 o JOIN erp_purchase_lines_v2 l ON l.order_id=o.id JOIN erp_products_v2 p ON p.id=l.product_id WHERE o.status!='已删除' ORDER BY o.id DESC,l.id")]
            for row in rows:
                row['gross_amount'] = gross_amount(row['quantity'], row['tax_price'])
        with connect(path()) as db:
            grid = document_grid(db, 'purchase')
            if request.method == 'GET' and request.args.get('create') == '1' and permitted('purchase', 'create'):
                values = {**purchase_defaults(db), 'order_no': next_purchase_order_no(db)}
            warehouses = [dict(row) for row in db.execute('SELECT id,code,name FROM erp_warehouses_v2 WHERE active=1 ORDER BY code')]
            suppliers = supplier_choices(db)
            currencies = currency_choices(db)
            people = people_choices(db)
        return render_template('materials_erp_document_list.html', grid=grid, editor='_materials_erp_create_purchase.html', warehouses=warehouses, suppliers=suppliers, currencies=currencies, people=people, products=products, rows=rows, values=values, entries=entries, form_error=form_error, csrf_token=csrf_token(), can_print=permitted('purchase', 'print'), can_write=permitted('purchase', 'create'), can_approve=permitted('purchase', 'approve'), can_reverse=permitted('purchase', 'reverse')), response_status

    @app.route('/materials-erp/v2/purchase/<int:order_id>', methods=['GET', 'POST'])
    def materials_erp_v2_purchase_detail(order_id):
        denied = guard('purchase')
        if denied is not None:
            return denied
        initialize(path())
        with connect(path()) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (order_id,)).fetchone()
            payments = payment_summary(db, order_id)
            tracking = purchase_tracking(db, order, can_view_inventory=permitted("inventory", "view"))
            related = related_documents(db, "purchase", order_id, lambda module: permitted(module, "view"), available_endpoints=app.view_functions)
            suppliers = supplier_choices(db)
            currencies = currency_choices(db)
            people = people_choices(db)
            lines = [dict(row) for row in db.execute('SELECT l.*,p.code,p.name,p.unit,t.task_no,w.name AS warehouse_name FROM erp_purchase_lines_v2 l JOIN erp_products_v2 p ON p.id=l.product_id LEFT JOIN erp_production_tasks_v2 t ON t.id=l.production_task_id LEFT JOIN erp_warehouses_v2 w ON w.id=l.planned_warehouse_id WHERE l.order_id=? ORDER BY l.id', (order_id,))]
            for line in lines:
                line['gross_amount'] = gross_amount(line['quantity'], line['tax_price'])
                line.update(decode(line['snapshot_json']))
            products = db.execute('SELECT * FROM erp_products_v2 WHERE active=1 ORDER BY code').fetchall()
        if not order:
            abort(404)
        form_error, response_status, has_submitted = '', 200, False
        form_values = {}
        edit_lines = lines
        new_keys = ['new1']
        detail_fields = ('product_id', 'quantity', 'tax_price', 'tax_rate', *LINE_FIELDS)
        if request.method == 'POST':
            mutation('purchase')
            if request.form.get('action') != 'delete':
                submitted = request.form.getlist('line_id')
                removed = set(request.form.getlist('remove'))
                if (len(submitted) > 500 or len(set(submitted)) != len(submitted)
                        or not removed.issubset(submitted)
                        or any(not key.isascii() or not key.isdecimal() for key in submitted)):
                    abort(400)
                try:
                    new_keys = new_row_keys(request.form, detail_fields, limit=500) or ['new1']
                except ValueError as exc:
                    abort(400, description=str(exc))
                has_submitted = True
                form_values = request.form
                existing = {str(line['id']): line for line in lines}
                edit_lines = [existing.get(key, dict(id=key, product_id='', code='', name='原明细已变化', unit='',
                                                   quantity='', tax_price='', tax_rate='', gross_amount='—')) for key in submitted]
            try:
                revision = int(request.form.get('revision', ''))
                if request.form.get('action') == 'delete':
                    delete_purchase_draft(path(), order_id, expected_revision=revision, actor_id=current_user_id())
                    return redirect(url_for('materials_erp_v2_purchase'))
                keys = [key for key in submitted if key not in removed]
                keys += [key for key in new_keys if row_has_values(request.form, key, detail_fields,
                         defaults={'tax_price': '0', 'tax_rate': '0'})]
                if any(not request.form.get('product_id:' + key, '').strip() for key in keys):
                    raise ValueError('采购明细请先选择商品，再填写数量和单价')
                values = [dict(id='' if key.startswith('new') else key, **{field: request.form.get(field + ':' + key, '') for field in ('product_id', 'quantity', 'tax_price', 'tax_rate', *LINE_FIELDS) if field + ':' + key in request.form}) for key in keys]
                update_purchase_order(path(), order_id, supplier=request.form.get('supplier'), currency=request.form.get('currency'), lines=values, expected_ids=submitted, expected_revision=revision, actor_id=current_user_id(), supplier_id=request.form.get('supplier_id'), currency_id=request.form.get('currency_id'), contract=purchase_contract_form(complete=True) if request.form.get('contract_present') else None, people=request.form)
            except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
                form_error, response_status = error(exc)
            else:
                return redirect(url_for('materials_erp_v2_purchase_detail', order_id=order_id))
        return render_template('materials_erp_v2_purchase_detail.html', payments=payments, tracking=tracking, related_documents=related, can_view_production=permitted('production', 'view'), form_error=form_error, form_values=form_values,
                               has_submitted=has_submitted, new_keys=new_keys, suppliers=suppliers, currencies=currencies, people=people, contract=contract_values(decode(order['contract_json'])), currency_snapshot=decode(order['currency_json']),
                               people_snapshots={kind:decode(order[kind + '_json']) for kind in ('department','employee')}, party_fields=PARTY_FIELDS, term_fields=TERM_FIELDS, line_fields=LINE_FIELDS, order=order,
                               lines=edit_lines, total=sum((line['gross_amount'] for line in lines), start=0), products=products,
                               csrf_token=csrf_token(), can_approve=permitted('purchase', 'approve'), can_reverse=permitted('purchase', 'reverse'),
                               can_receive=permitted('inventory', 'view') and permitted('inventory', 'create'), can_print=permitted('purchase', 'print'), can_write=permitted('purchase', 'create')), response_status

    @app.post('/materials-erp/v2/purchase/<int:order_id>/approval')
    def materials_erp_v2_purchase_approval(order_id):
        denied = guard('purchase')
        if denied is not None:
            return denied
        action = request.form.get('action')
        mutation('purchase', 'approve' if action == '审核' else 'reverse')
        if action not in {'审核', '反审核'}:
            abort(400)
        try:
            set_purchase_approval(path(), order_id, approve=action == '审核', actor_id=current_user_id())
        except (ValueError, sqlite3.IntegrityError) as exc:
            return error(exc)
        if request.form.get('return_detail') == '1':
            return redirect(url_for('materials_erp_v2_purchase_detail', order_id=order_id))
        return redirect(url_for('materials_erp_v2_purchase'))

    @app.route('/materials-erp/v2/inventory', methods=['GET', 'POST'])
    def materials_erp_v2_inventory():
        denied = guard('inventory')
        if denied is not None:
            return denied
        initialize(path())
        view_kind = request.args.get('kind', '')
        if view_kind not in {'', '销售出库', '采购入库', '生产领料', '完工入库', '其他入库', '其他出库', '物料清点'}:
            abort(400)
        form_error, response_status = '', 200
        form_values = request.form if request.method == 'POST' else {}
        entries = entry_rows(None, (), limit=500, initial=3)
        if request.method == 'POST':
            mutation('inventory')
            kind = request.form.get('kind')
            if kind not in {'销售出库', '采购入库', '生产领料', '完工入库', '其他入库', '其他出库', '物料清点'}:
                return error(ValueError('请选择有效单据类型'))
            view_kind = kind
            try:
                entries = entry_rows(request.form, ('product_id', 'location_id', 'quantity', 'purchase_line_id', 'sales_line_id'), limit=500, initial=3)
            except ValueError as exc:
                return error(exc)
            try:
                kind = request.form.get('kind')
                fields = {k: request.form.getlist(k) for k in ('product_id', 'location_id', 'quantity', 'purchase_line_id', 'sales_line_id')}
                size = len(fields['product_id'])
                if size < 1 or size > 500 or any(len(fields[k]) != size for k in ('location_id', 'quantity')):
                    raise ValueError('单据须有 1 至 500 行明细，各行字段须完整')
                for key in ('purchase_line_id', 'sales_line_id'):
                    if not fields[key]:
                        fields[key] = [''] * size
                    if len(fields[key]) != size:
                        raise ValueError('来源明细与商品行数不一致')
                lines = []
                with connect(path()) as db:
                    for i in range(size):
                        values = {k: fields[k][i].strip() for k in fields}
                        if not any(values.values()):
                            continue
                        location_id = int(values['location_id'])
                        location = db.execute('SELECT warehouse_id FROM erp_locations_v2 WHERE id=? AND active=1', (location_id,)).fetchone()
                        if not location:
                            raise ValueError('请选择有效仓位')
                        line = {'product_id': int(values['product_id']), 'warehouse_id': location['warehouse_id'], 'location_id': location_id}
                        line['counted' if kind == '物料清点' else 'quantity'] = values['quantity']
                        if kind == '采购入库':
                            line['purchase_line_id'] = values['purchase_line_id'] or None
                        if kind == '销售出库':
                            line['sales_line_id'] = values['sales_line_id'] or None
                        lines.append(line)
                if kind == '物料清点':
                    create_stocktake(path(), doc_no=request.form.get('doc_no'), lines=lines, actor_id=current_user_id(), people=request.form)
                else:
                    task = request.form.get('task_id') or None
                    create_inventory_doc(path(), doc_no=request.form.get('doc_no'), kind=kind, lines=lines, actor_id=current_user_id(), task_id=int(task) if task else None, people=request.form)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                form_error, response_status = error(exc)
            else:
                return redirect(url_for('materials_erp_v2_inventory', kind=kind))
        from .stocktake_store import initialize as initialize_stocktake
        initialize_stocktake(path())
        if not view_kind:
            try:
                with connect(path()) as db:
                    db.execute('BEGIN')
                    stock = stock_grid(db)
            except ValueError as exc:
                return error(exc)
            return render_template('materials_erp_v2_stock.html', stock=stock,
                                   can_view_master=permitted('master','view'))
        with connect(path()) as db:
            people = people_choices(db)
            products = db.execute('SELECT * FROM erp_products_v2 WHERE active=1 ORDER BY code').fetchall()
            locations = db.execute('SELECT l.*,w.name AS warehouse_name FROM erp_locations_v2 l JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id WHERE l.active=1 AND w.active=1 ORDER BY w.code,l.code').fetchall()
            tasks = db.execute("SELECT id,task_no FROM erp_production_tasks_v2 WHERE status='已审核' ORDER BY id DESC").fetchall()
            sales_lines = db.execute("SELECT l.id,l.product_code,o.order_no FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE o.status='已审核' ORDER BY o.id DESC,l.id").fetchall()
            purchase_lines = db.execute("SELECT l.id,p.code,o.order_no FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id JOIN erp_products_v2 p ON p.id=l.product_id WHERE o.status='已审核' ORDER BY o.id DESC,l.id").fetchall()
        if view_kind:
            with connect(path()) as db:
                grid = document_grid(db, view_kind)
            return render_template('materials_erp_document_list.html', grid=grid, people=people, people_fields=inventory_people_fields(view_kind), editor='_materials_erp_create_stocktake.html' if view_kind=='物料清点' else '_materials_erp_create_inventory.html', view_kind=view_kind, products=products, locations=locations, tasks=tasks, sales_lines=sales_lines, purchase_lines=purchase_lines, values=form_values, entries=entries, form_error=form_error, csrf_token=csrf_token(), can_print=permitted('inventory','print'), can_write=permitted('inventory','create'), can_approve=permitted('inventory','approve'), can_reverse=permitted('inventory','reverse')), response_status

    @app.post('/materials-erp/v2/inventory/<kind>/<int:doc_id>/approval')
    def materials_erp_v2_inventory_approval(kind, doc_id):
        denied = guard('inventory')
        if denied is not None:
            return denied
        action = request.form.get('action')
        mutation('inventory', 'approve' if action == '审核' else 'reverse')
        if kind not in {'stocktake', 'inventory'} or action not in {'审核', '反审核'}:
            abort(400)
        try:
            if kind == 'stocktake':
                set_stocktake_approval(path(), doc_id, approve=action == '审核', actor_id=current_user_id(), expected_revision=int(request.form['revision']) if 'revision' in request.form else None)
            elif action == '审核':
                approve_inventory_doc(path(), doc_id, current_user_id(), expected_revision=int(request.form['revision']) if 'revision' in request.form else None)
            else:
                reverse_inventory_doc(path(), doc_id, current_user_id(), expected_revision=int(request.form['revision']) if 'revision' in request.form else None)
        except (ValueError, sqlite3.IntegrityError) as exc:
            return error(exc)
        if kind == 'inventory' and request.form.get('return_detail') == '1':
            return redirect(url_for('materials_erp_v2_inventory_detail', doc_id=doc_id))
        if kind == 'stocktake':
            return redirect(url_for('materials_erp_v2_inventory',kind='物料清点'))
        with connect(path()) as db:
            document = db.execute('SELECT kind FROM erp_inventory_docs_v2 WHERE id=?',(doc_id,)).fetchone()
        return redirect(url_for('materials_erp_v2_inventory',kind=document['kind']))

    @app.route('/materials-erp/v2/production', methods=['GET', 'POST'])
    def materials_erp_v2_production():
        denied = guard('production')
        if denied is not None:
            return denied
        initialize(path())
        form_error, response_status = '', 200
        values = request.form if request.method == 'POST' else {}
        entries = [{} for _ in range(3)]
        view = request.args.get('view')
        if request.method == 'POST':
            action = request.form.get('action')
            mutation('production', 'approve' if action in {'审核BOM', '审核任务'} else 'reverse' if action in {'反审核任务', '反审核BOM'} else 'create')
            if action == '新建BOM':
                try:
                    entries = entry_rows(request.form, ('material_id', 'usage'), limit=500, initial=3)
                except ValueError as exc:
                    return error(exc)
            try:
                if action == '新建BOM':
                    materials, usages = request.form.getlist('material_id'), request.form.getlist('usage')
                    if len(materials) != len(usages):
                        raise ValueError('BOM 明细不完整，请检查物料和用量')
                    if any(u.strip() and not m.strip() for m, u in zip(materials, usages)):
                        raise ValueError('请为已填写用量的明细选择物料')
                    lines = [{'material_id': m, 'usage': u} for m, u in zip(materials, usages) if m.strip() or u.strip()]
                    create_bom(path(), product_id=int(request.form.get('product_id', '')), version=request.form.get('version'), lines=lines, actor_id=current_user_id())
                elif action == '审核BOM':
                    approve_bom(path(), int(request.form.get('bom_id', '')), current_user_id())
                elif action == '反审核BOM':
                    reverse_bom(path(), int(request.form.get('bom_id', '')), current_user_id())
                elif action == '新建任务':
                    create_task_from_sales(path(), sales_line_id=int(request.form.get('sales_line_id', '')), bom_id=int(request.form.get('bom_id', '')), warehouse_id=int(request.form.get('warehouse_id', '')), task_no=request.form.get('task_no'), task_quantity=request.form.get('quantity'), actor_id=current_user_id(), people=request.form)
                elif action == '审核任务':
                    approve_task(path(), int(request.form.get('task_id', '')), current_user_id())
                elif action == '反审核任务':
                    reverse_task(path(), int(request.form.get('task_id', '')), current_user_id())
                else:
                    abort(400)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                if action not in {'新建BOM', '新建任务'}:
                    return error(exc)
                form_error, response_status = error(exc)
                view = 'bom' if action == '新建BOM' else 'tasks'
            else:
                return redirect(url_for('materials_erp_v2_production', **({'view': view} if view else {})))
        with connect(path()) as db:
            products = db.execute('SELECT * FROM erp_products_v2 WHERE active=1 ORDER BY code').fetchall()
            warehouses = db.execute('SELECT * FROM erp_warehouses_v2 WHERE active=1 ORDER BY code').fetchall()
            boms = db.execute('SELECT b.*,p.code,p.name FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id ORDER BY b.id DESC').fetchall()
            tasks = db.execute('SELECT t.*,o.order_no,l.product_code,p.name AS product_name,w.name AS warehouse_name FROM erp_production_tasks_v2 t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id JOIN sales_orders_v2 o ON o.id=l.order_id JOIN erp_boms_v2 b ON b.id=t.bom_id JOIN erp_products_v2 p ON p.id=b.product_id JOIN erp_warehouses_v2 w ON w.id=t.warehouse_id ORDER BY t.id DESC').fetchall()
            people = people_choices(db)
            sales_lines = db.execute("SELECT l.id,l.product_code,l.quantity,o.order_no FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE o.status='已审核' ORDER BY o.id DESC,l.id").fetchall()
        task_status = request.args.get('task_status', '')
        if task_status not in {'','未审核','已审核','已取消','已删除'}:
            return error(ValueError('任务状态无效'))
        tasks = [task for task in tasks if task['status'] == task_status or (not task_status and task['status'] != '已删除')]
        if view in ('bom','tasks'):
            kind = 'bom' if view == 'bom' else 'task'
            with connect(path()) as db:
                grid = document_grid(db, kind)
            return render_template('materials_erp_document_list.html', grid=grid, people=people, people_fields=TASK_PEOPLE_FIELDS, editor=f'_materials_erp_create_{kind}.html', values=values, entries=entries, form_error=form_error, products=products, warehouses=warehouses, boms=boms, sales_lines=sales_lines, csrf_token=csrf_token(), can_print=permitted('production','print'), can_write=permitted('production','create'), can_approve=permitted('production','approve'), can_reverse=permitted('production','reverse')), response_status
        return render_template('materials_erp_v2_production.html', people=people, people_fields=TASK_PEOPLE_FIELDS, values=values, entries=entries, form_error=form_error, products=products, warehouses=warehouses, boms=boms, tasks=tasks, sales_lines=sales_lines, csrf_token=csrf_token(), can_print=permitted('production', 'print'), can_write=permitted('production', 'create'), can_approve=permitted('production', 'approve'), can_reverse=permitted('production', 'reverse'), plan=None)

    @app.route('/materials-erp/v2/production/bom/<int:bom_id>', methods=['GET', 'POST'])
    def materials_erp_v2_bom_detail(bom_id):
        denied = guard('production')
        if denied is not None:
            return denied
        initialize(path())
        with connect(path()) as db:
            bom = db.execute('SELECT b.*,p.code,p.name FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE b.id=?', (bom_id,)).fetchone()
            lines = db.execute('SELECT l.*,p.code,p.name,p.unit FROM erp_bom_lines_v2 l JOIN erp_products_v2 p ON p.id=l.material_id WHERE l.bom_id=? ORDER BY l.id', (bom_id,)).fetchall()
            products = db.execute('SELECT * FROM erp_products_v2 WHERE active=1 ORDER BY code').fetchall()
        if not bom:
            abort(404)
        form_error, response_status, has_submitted = '', 200, False
        form_values = {}
        entries = [dict(line) for line in lines] + [{} for _ in range(3)]
        removed = set()
        if request.method == 'POST':
            action = request.form.get('action', 'save')
            if action not in {'save', '审核', '反审核'}:
                abort(400)
            mutation('production', 'approve' if action == '审核' else 'reverse' if action == '反审核' else 'create')
            if action != 'save':
                try:
                    (approve_bom if action == '审核' else reverse_bom)(path(), bom_id, current_user_id())
                except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
                    form_error, response_status = error(exc)
                else:
                    return redirect(url_for('materials_erp_v2_bom_detail', bom_id=bom_id))
            else:
                try:
                    entries = entry_rows(request.form, ('material_id', 'usage'), limit=503, initial=3)
                except ValueError:
                    abort(400)
                has_submitted, form_values = True, request.form
                removed = set(request.form.getlist('remove'))
                if not removed.issubset({str(n) for n in range(len(entries))}):
                    abort(400)
                try:
                    if len(request.form.getlist('material_id')) != len(request.form.getlist('usage')):
                        raise ValueError('BOM 明细不完整，请核对物料和每件用量')
                    values = [row for n, row in enumerate(entries) if str(n) not in removed and any(value.strip() for value in row.values())]
                    if any(not row['material_id'].strip() for row in values):
                        raise ValueError('请为已填写用量的明细选择物料')
                    update_bom(path(), bom_id, version=request.form.get('version'), lines=values, expected_revision=int(request.form.get('revision', '')), actor_id=current_user_id())
                except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
                    form_error, response_status = error(exc)
                else:
                    return redirect(url_for('materials_erp_v2_bom_detail', bom_id=bom_id))
        return render_template('materials_erp_v2_bom_detail.html', bom=bom, lines=lines, entries=entries,
                               removed=removed, form_values=form_values, form_error=form_error, has_submitted=has_submitted,
                               products=products, csrf_token=csrf_token(), can_print=permitted('production', 'print'),
                               can_approve=permitted('production', 'approve'), can_reverse=permitted('production', 'reverse'),
                               can_write=permitted('production', 'create')), response_status

    @app.route('/materials-erp/v2/production/task/<int:task_id>', methods=['GET', 'POST'])
    def materials_erp_v2_task_detail(task_id):
        denied = guard('production')
        if denied is not None:
            return denied
        initialize(path())
        form_error, response_status, has_submitted = '', 200, False
        form_values, action_values = {}, {}
        if request.method == 'POST':
            action = request.form.get('action', 'save')
            mutation('production', 'reverse' if action in {'取消','反审核'} else 'approve' if action == '审核' else 'create')
            if action == 'save':
                has_submitted, form_values = True, request.form
            elif action in {'取消', '删除', '恢复'}:
                action_values = request.form
            try:
                if action in {'取消','删除','恢复'}:
                    change_task_state(path(), task_id, action=action, expected_revision=int(request.form.get('revision', '')), reason=request.form.get('reason'), actor_id=current_user_id())
                elif action == '审核':
                    approve_task(path(), task_id, current_user_id())
                elif action == '反审核':
                    reverse_task(path(), task_id, current_user_id())
                elif action == 'save':
                    update_task(path(), task_id, task_no=request.form.get('task_no'), bom_id=int(request.form.get('bom_id', '')), warehouse_id=int(request.form.get('warehouse_id', '')), task_quantity=request.form.get('quantity'), expected_revision=int(request.form.get('revision', '')), actor_id=current_user_id(), people=request.form)
                else:
                    abort(400)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                form_error, response_status = error(exc)
            else:
                return redirect(url_for('materials_erp_v2_task_detail', task_id=task_id))
        with connect(path()) as db:
            task = db.execute('SELECT t.*,o.order_no,o.customer_name,o.po_number,l.delivery_on,l.order_id,l.product_code,p.name AS product_name,p.unit,b.version,w.name AS warehouse_name FROM erp_production_tasks_v2 t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id JOIN sales_orders_v2 o ON o.id=l.order_id JOIN erp_boms_v2 b ON b.id=t.bom_id JOIN erp_products_v2 p ON p.id=b.product_id JOIN erp_warehouses_v2 w ON w.id=t.warehouse_id WHERE t.id=?', (task_id,)).fetchone()
            if not task:
                abort(404)
            related = related_documents(db, "task", task_id, lambda module: permitted(module, "view"), available_endpoints=app.view_functions)
            materials = db.execute('SELECT r.*,p.code,p.name,p.unit FROM erp_reservations_v2 r JOIN erp_products_v2 p ON p.id=r.material_id WHERE r.task_id=? ORDER BY p.code', (task_id,)).fetchall()
            materials = [dict(row, remaining=format(Decimal(row['required']) - Decimal(row['issued']), 'f')) for row in materials]
            documents = db.execute('SELECT d.id,d.doc_no,d.kind,d.status,p.code,p.name,p.unit,l.quantity,w.name AS warehouse_name,loc.name AS location_name FROM erp_inventory_docs_v2 d JOIN erp_inventory_lines_v2 l ON l.doc_id=d.id JOIN erp_products_v2 p ON p.id=l.product_id JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id JOIN erp_locations_v2 loc ON loc.id=l.location_id WHERE d.task_id=? AND l.retired=0 ORDER BY d.id,l.id', (task_id,)).fetchall() if permitted('inventory', 'view') else []
            boms = db.execute("SELECT b.id,b.version FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE p.code=? COLLATE NOCASE AND p.active=1 AND b.status='已审核' ORDER BY b.id DESC", (task['product_code'],)).fetchall()
            warehouses = db.execute('SELECT * FROM erp_warehouses_v2 WHERE active=1 ORDER BY code').fetchall()
            people = people_choices(db)
        return render_template('materials_erp_v2_task_detail.html', related_documents=related, people=people, people_fields=TASK_PEOPLE_FIELDS, people_snapshots={kind:decode(task[kind+'_json']) for kind in ('department','employee')}, people_display=people_labels(task, fields=TASK_PEOPLE_FIELDS), form_values=form_values, action_values=action_values, form_error=form_error, has_submitted=has_submitted, can_view_inventory=permitted('inventory', 'view'), task=task, can_approve=permitted('production','approve'), can_reverse=permitted('production','reverse'), can_inventory=permitted('inventory', 'view') and permitted('inventory', 'create'), materials=materials, documents=documents, boms=boms, warehouses=warehouses, csrf_token=csrf_token(), can_write=permitted('production', 'create'), can_print=permitted('production', 'print')), response_status

    def render_shortage(signed, token, *, values=None, form_error='', status=200, expired=False):
        # Older signed previews do not carry the displayed stock allocation.
        plan = [dict(row, stock_allocated=row.get('stock_allocated', format(max(Decimal(0),
            Decimal(str(row['required'])) - Decimal(str(row['pending'])) - Decimal(str(row['shortage']))), 'f')))
            for row in signed['plan']]
        shortage_count = sum(Decimal(str(row['shortage'])) > 0 for row in plan)
        plan_mode = not values or values.get('save_plan') == '1' or 'plan_token' not in values
        with connect(path()) as db:
            pending = pending_plans(db)
            for row in plan:
                row['pending_plan'] = pending[(int(row['task_id']), int(row['product_id']), int(row['warehouse_id']))]
                row['suggested_plan'] = max(Decimal(0), Decimal(str(row['shortage'])) - row['pending_plan'])
            suppliers = supplier_choices(db) if permitted('purchase', 'create') else []
            currencies = currency_choices(db) if permitted('purchase', 'create') else []
            people = people_choices(db) if permitted('purchase', 'create') else {}
        return render_template('materials_erp_v2_shortage.html', plan=plan, shortage_count=shortage_count, plan_mode=plan_mode,
            task_ids=signed['tasks'], token=token, suppliers=suppliers, currencies=currencies, people=people, values=values or {}, form_error=form_error,
            expired=expired, csrf_token=csrf_token(), can_purchase=permitted('purchase', 'create')), status

    @app.post('/materials-erp/v2/production/shortage')
    def materials_erp_v2_shortage():
        denied = guard('production')
        if denied is not None:
            return denied
        mutation('production', 'view')
        try:
            task_ids = request.form.getlist('task_id')
            if len(task_ids) > 500:
                raise ValueError('一次最多选择 500 个任务')
            plan = shortage_plan(path(), task_ids)
        except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
            if request.form.get('plan_token'):
                try:
                    old = URLSafeTimedSerializer(app.secret_key, salt='materials-erp-purchase-plan').loads(request.form['plan_token'])
                    if old.get('actor') != current_user_id():
                        abort(403)
                    if 'plan' in old:
                        message, status = error(exc)
                        return render_shortage(old, request.form['plan_token'], values=request.form,
                            form_error=message, status=status, expired=True)
                except (BadSignature, ValueError, TypeError, KeyError):
                    pass
            return error(exc)
        expected = {f"{row['task_id']}:{row['product_id']}:{row['warehouse_id']}": str(row['shortage']) for row in plan}
        # Keep the displayed preview with its signed expectations, including on errors.
        preview = [{key: str(value) for key, value in row.items()} for row in plan]
        signed = {'actor': current_user_id(), 'tasks': task_ids, 'expected': expected,
                  'plan': preview, 'nonce': secrets.token_urlsafe(24)}
        token = URLSafeTimedSerializer(app.secret_key, salt='materials-erp-purchase-plan').dumps(signed)
        return render_shortage(signed, token, values=request.form)

    @app.post('/materials-erp/v2/production/shortage/create')
    def materials_erp_v2_shortage_create():
        denied = guard('production')
        if denied is not None:
            return denied
        mutation('purchase', 'create')
        token = request.form.get('plan_token', '')
        serializer = URLSafeTimedSerializer(app.secret_key, salt='materials-erp-purchase-plan')
        expired = False
        try:
            try:
                signed = serializer.loads(token, max_age=3600)
            except SignatureExpired:
                # Verify the signature again without age only to restore the form.
                signed = serializer.loads(token)
                expired = True
            if signed.get('actor') != current_user_id():
                abort(403)
            # Compatibility for previews opened before the display snapshot existed.
            if 'plan' not in signed:
                signed['plan'] = shortage_plan(path(), signed['tasks'])
        except (BadSignature, ValueError, TypeError, KeyError) as exc:
            return error(exc)
        if expired:
            return render_shortage(signed, token, values=request.form, expired=True,
                form_error='预览已超过一小时，请重新计算并核对采购数量后再生成', status=400)
        try:
            expected = signed['expected']
            adjustments = {key: {'quantity': request.form.get('quantity:' + key, ''), 'tax_price': request.form.get('tax_price:' + key, '') or '0', 'tax_rate': request.form.get('tax_rate:' + key, '') or '0'} for key in expected}
            if request.form.get('save_plan') == '1':
                plan_id = save_plan(path(), task_ids=signed['tasks'], expected=expected,
                    adjustments=adjustments, actor_id=current_user_id(), nonce=signed['nonce'])
                return redirect(url_for('materials_erp_v2_purchase_plans', plan_id=plan_id))
            order_id = create_purchase_from_plan(path(), task_ids=signed['tasks'], expected=expected,
                adjustments=adjustments, nonce=signed['nonce'], order_no=request.form.get('order_no'),
                supplier=request.form.get('supplier'), currency=request.form.get('currency'),
                actor_id=current_user_id(), supplier_id=request.form.get('supplier_id'), currency_id=request.form.get('currency_id'),
                contract=purchase_contract_form(), people=request.form)
        except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
            message, status = error(exc)
            return render_shortage(signed, token, values=request.form, form_error=message, status=status)
        return redirect(url_for('materials_erp_v2_purchase_detail', order_id=order_id))

    @app.route('/materials-erp/v2/settings', methods=['GET', 'POST'])
    def materials_erp_v2_settings():
        denied = require_access('materials_erp', url_for('materials_erp_v2_settings'))
        if denied is not None:
            return denied
        if current_user_id() is None or not can_write():
            abort(403)
        init_permissions(path())
        users = list_users() if list_users is not None else []
        user_ids = {int(user['id']) for user in users}
        settings_view = request.args.get('view', '')
        if settings_view not in {'', 'print', 'roles', 'logs'}:
            settings_view = ''
        form_error, query_error, response_status = '', '', 200
        failed_action, form_values = '', {}
        if request.method == 'POST':
            if not hmac.compare_digest(str(request.form.get('csrf_token', '')), str(csrf_token())):
                abort(403)
            try:
                action = request.form.get('action')
                if action == '保存打印设置':
                    save_print_settings(path(), request.form, current_user_id())
                elif action in {'创建角色', '更新权限'}:
                    pairs = []
                    for value in request.form.getlist('permission'):
                        parts = value.split(':')
                        if len(parts) != 2:
                            raise ValueError('权限无效')
                        pairs.append(tuple(parts))
                    if action == '创建角色':
                        create_role(path(), name=request.form.get('name'), permissions=pairs, actor_id=current_user_id())
                    else:
                        set_role_permissions(path(), role_id=int(request.form.get('role_id', '')), permissions=pairs, actor_id=current_user_id())
                elif action in {'添加成员', '移除成员'}:
                    user_id = int(request.form.get('user_id', ''))
                    if user_id not in user_ids:
                        raise ValueError('工作站用户不存在')
                    set_membership(path(), role_id=int(request.form.get('role_id', '')), user_id=user_id, enabled=action == '添加成员', actor_id=current_user_id())
                else:
                    abort(400)
            except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
                form_error, response_status = error(exc)
                if isinstance(exc, sqlite3.IntegrityError) and action == '创建角色':
                    form_error = '角色名称已存在，请修改名称后重试'
                failed_action, form_values = action, request.form
                # Keep the failed form visible even when submitted from the combined settings page.
                settings_view = 'print' if action == '保存打印设置' else 'roles'
            else:
                return redirect(url_for('materials_erp_v2_settings', **({'view': settings_view} if settings_view else {})))
        with connect(path()) as db:
            print_settings = read_print_settings(db)
            roles = [dict(row) for row in db.execute('SELECT * FROM erp_roles_v2 ORDER BY name')]
            for role in roles:
                role['permissions'] = {r['module'] + ':' + r['action'] for r in db.execute('SELECT module,action FROM erp_role_permissions_v2 WHERE role_id=?', (role['id'],))}
                role['members'] = {r['user_id'] for r in db.execute('SELECT user_id FROM erp_role_users_v2 WHERE role_id=?', (role['id'],))}
            try:
                audit = query_audit(db, request.args if settings_view in {'', 'logs'} else {})
            except ValueError as exc:
                query_error, response_status = error(exc)
                audit = dict(rows=[], total=None, page=1, pages=1, entities=AUDIT_ENTITIES,
                    **{key: request.args.get(key, '') for key in ('q', 'entity', 'date_from', 'date_to')})

        return render_template('materials_erp_v2_settings.html', settings_view=settings_view,
            form_error=form_error, query_error=query_error, failed_action=failed_action, form_values=form_values,
            print_settings=print_settings, papers=PAPERS, roles=roles, users=users, modules=MODULES,
            actions=ACTIONS, logs=audit["rows"], audit=audit, csrf_token=csrf_token()), response_status
