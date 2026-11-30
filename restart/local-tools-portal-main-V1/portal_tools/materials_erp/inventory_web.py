"""Inventory document editor, archived revisions and draft recycle bin actions."""
import json
import sqlite3
from flask import abort, redirect, render_template, request, url_for
from .sales_store import connect
from .document_people import people_choices, people_labels, inventory_people_fields
from .purchase_contract import decode
from .inventory_store import initialize, update_inventory_quantities, approve_inventory_doc, reverse_inventory_doc
from .inventory_edit import update_inventory_doc, change_inventory_draft


def register_inventory_detail_v2(app, *, path, guard, mutation, permitted, csrf_token, current_user_id):
    @app.route('/materials-erp/v2/inventory/document/<int:doc_id>', methods=['GET', 'POST'])
    def materials_erp_v2_inventory_detail(doc_id):
        denied = guard('inventory')
        if denied is not None:
            return denied
        initialize(path())
        with connect(path()) as db:
            doc = db.execute('SELECT * FROM erp_inventory_docs_v2 WHERE id=?', (doc_id,)).fetchone()
        if not doc:
            abort(404)
        issue, submitted = None, None
        if request.method == 'POST':
            action = request.form.get('action', '保存')
            mutation('inventory', 'approve' if action == '审核' else 'reverse' if action == '反审核' else 'create')
            try:
                revision = int(request.form.get('revision', ''))
                if action == '保存' and 'product_id' in request.form:
                    keys = ['product_id', 'location_id', 'quantity']
                    if doc['kind'] == '销售出库':
                        keys.append('sales_line_id')
                    if doc['kind'] == '采购入库':
                        keys.append('purchase_line_id')
                    fields = {key: request.form.getlist(key) for key in keys}
                    size = len(fields['product_id'])
                    if not 1 <= size <= 500 or any(len(values) != size for values in fields.values()):
                        raise ValueError('库存明细须有 1 至 500 行，且每行字段完整')
                    submitted = [dict(zip(fields, row)) for row in zip(*fields.values())]
                    lines = []
                    with connect(path()) as db:
                        for row in submitted:
                            if not any(row.values()):
                                continue
                            location = db.execute('SELECT warehouse_id FROM erp_locations_v2 WHERE id=?', (row['location_id'],)).fetchone()
                            if not location:
                                raise ValueError('请选择有效仓库 / 仓位')
                            lines.append({**row, 'warehouse_id': location['warehouse_id']})
                    task = request.form.get('task_id') or None
                    update_inventory_doc(path(), doc_id, doc_no=request.form.get('doc_no'), task_id=int(task) if task else None,
                                         lines=lines, expected_revision=revision, actor_id=current_user_id(), people=request.form)
                elif action == '保存':
                    # Existing quantity-only clients retain their line IDs.
                    ids = request.form.getlist('line_id')
                    if len(ids) != len(set(ids)) or len(ids) > 500:
                        raise ValueError('单据明细无效')
                    update_inventory_quantities(path(), doc_id, doc_no=request.form.get('doc_no'), quantities={key: request.form.get('quantity:' + key) for key in ids}, expected_revision=revision, actor_id=current_user_id(), people=request.form)
                elif action in {'删除', '恢复'}:
                    change_inventory_draft(path(), doc_id, action=action, expected_revision=revision, reason=request.form.get('reason'), actor_id=current_user_id())
                elif action in {'审核', '反审核'}:
                    (approve_inventory_doc if action == '审核' else reverse_inventory_doc)(path(), doc_id, current_user_id(), expected_revision=revision)
                else:
                    abort(400)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                issue = '单号已存在，或关联资料无效。' if isinstance(exc, sqlite3.IntegrityError) else str(exc)
            else:
                return redirect(url_for('materials_erp_v2_inventory_detail', doc_id=doc_id))
        with connect(path()) as db:
            doc = dict(db.execute('SELECT d.*,t.task_no FROM erp_inventory_docs_v2 d LEFT JOIN erp_production_tasks_v2 t ON t.id=d.task_id WHERE d.id=?', (doc_id,)).fetchone())
            lines = [dict(row) for row in db.execute('SELECT l.*,p.code,p.name,p.unit,w.name AS warehouse_name,loc.name AS location_name,s.id AS sales_order_id,s.order_no AS sales_order,po.id AS purchase_order_id,po.order_no AS purchase_order FROM erp_inventory_lines_v2 l JOIN erp_products_v2 p ON p.id=l.product_id JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id JOIN erp_locations_v2 loc ON loc.id=l.location_id LEFT JOIN sales_order_lines_v2 sl ON sl.id=l.sales_line_id LEFT JOIN sales_orders_v2 s ON s.id=sl.order_id LEFT JOIN erp_purchase_lines_v2 pl ON pl.id=l.purchase_line_id LEFT JOIN erp_purchase_orders_v2 po ON po.id=pl.order_id WHERE l.doc_id=? AND l.retired=0 ORDER BY l.id', (doc_id,))]
            products = db.execute('SELECT * FROM erp_products_v2 ORDER BY active DESC,code').fetchall()
            locations = db.execute('SELECT l.*,w.name AS warehouse_name,w.active AS warehouse_active FROM erp_locations_v2 l JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id ORDER BY w.code,l.code').fetchall()
            tasks = db.execute("SELECT id,task_no,status FROM erp_production_tasks_v2 WHERE status='已审核' OR id=? ORDER BY id DESC", (doc['task_id'],)).fetchall()
            sources = []
            source_key = None
            if doc['kind'] in {'采购入库', '销售出库'}:
                sales = doc['kind'] == '销售出库'
                source_key = 'sales_line_id' if sales else 'purchase_line_id'
                sql = ("SELECT l.id,l.product_code AS code,l.product_name AS name,l.quantity,l.unit,o.order_no,o.status FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE o.deleted=0" if sales else "SELECT l.id,p.code,p.name,p.unit,l.quantity,o.order_no,o.status FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id JOIN erp_products_v2 p ON p.id=l.product_id WHERE o.status!='已删除'")
                sources = db.execute(sql + ' ORDER BY o.id DESC,l.id').fetchall()
            people = people_choices(db)
            people_fields = inventory_people_fields(doc['kind'])
            history = []
            for row in db.execute('SELECT * FROM erp_inventory_history_v2 WHERE doc_id=? ORDER BY id DESC', (doc_id,)):
                snapshot = json.loads(row['snapshot_json'])
                history.append({**dict(row), 'snapshot': snapshot, 'people': people_labels(snapshot['doc'], fields=people_fields)})
            source_stocktake = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_stocktake_docs_v2'").fetchone():
                source_stocktake = db.execute('SELECT s.id,s.doc_no,s.status FROM erp_stocktake_docs_v2 link JOIN erp_stocktakes_v2 s ON s.id=link.stocktake_id WHERE link.doc_id=?', (doc_id,)).fetchone()
            generated = bool(source_stocktake)
        form_doc = dict(doc)
        if request.method == 'POST' and request.form.get('action', '保存') == '保存':
            form_doc.update({key: request.form[key] for key in ('department_id', 'employee_id') if key in request.form})
        if submitted is not None:
            form_doc.update(doc_no=request.form.get('doc_no', ''), revision=request.form.get('revision', ''), task_id=request.form.get('task_id', ''))
        return render_template('materials_erp_v2_inventory_detail.html', doc=doc, form_doc=form_doc, lines=lines,
                               edit_lines=submitted if submitted is not None else lines, products=products,
                               locations=locations, tasks=tasks, sources=sources, source_key=source_key, history=history,
                               issue=issue, has_submitted=submitted is not None, generated=generated, source_stocktake=source_stocktake,
                               people=people, people_fields=people_fields, people_display=people_labels(doc, fields=people_fields),
                               people_snapshots={kind: decode(doc.get(kind+'_json')) for kind in ('department','employee')},
                               csrf_token=csrf_token(), can_view_sales=permitted('sales','view'), can_view_purchase=permitted('purchase','view'), can_view_production=permitted('production','view'),
                               can_write=permitted('inventory','create'), can_print=permitted('inventory','print'),
                               can_approve=permitted('inventory','approve'), can_reverse=permitted('inventory','reverse')), (400 if issue else 200)
