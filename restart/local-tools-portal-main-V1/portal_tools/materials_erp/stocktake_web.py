"""Editable stocktakes with explicit snapshot refresh and recoverable deletion."""
import sqlite3
from decimal import Decimal

from flask import abort, redirect, render_template, request, url_for

from .sales_store import connect
from .document_people import people_choices, people_labels
from .purchase_contract import decode
from .stocktake_store import PEOPLE_FIELDS
from .inventory_store import _stock
from .stocktake_store import initialize, update_stocktake, change_stocktake_draft, set_stocktake_approval


def register_stocktake_v2(app, *, path, guard, mutation, permitted, csrf_token, current_user_id):
    @app.route('/materials-erp/v2/inventory/stocktake/<int:identifier>', methods=['GET', 'POST'])
    def materials_erp_v2_stocktake_detail(identifier):
        denied = guard('inventory')
        if denied is not None:
            return denied
        initialize(path())
        with connect(path()) as db:
            doc = db.execute('SELECT * FROM erp_stocktakes_v2 WHERE id=?', (identifier,)).fetchone()
        if not doc:
            abort(404)
        issue, submitted = None, None
        if request.method == 'POST':
            action = request.form.get('action', '保存')
            mutation('inventory', 'approve' if action == '审核' else 'reverse' if action == '反审核' else 'create')
            try:
                revision = int(request.form.get('revision', ''))
                if action == '保存':
                    fields = {key: request.form.getlist(key) for key in ('product_id', 'location_id', 'counted')}
                    size = len(fields['product_id'])
                    if not 1 <= size <= 500 or any(len(values) != size for values in fields.values()):
                        raise ValueError('盘点明细须有 1 至 500 行，且每行字段完整')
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
                    update_stocktake(path(), identifier, doc_no=request.form.get('doc_no'), lines=lines, expected_revision=revision, actor_id=current_user_id(), people=request.form)
                elif action in {'删除', '恢复', '重新取账面数'}:
                    change_stocktake_draft(path(), identifier, action=action, expected_revision=revision, reason=request.form.get('reason'), actor_id=current_user_id())
                elif action in {'审核', '反审核'}:
                    set_stocktake_approval(path(), identifier, approve=action == '审核', expected_revision=revision, actor_id=current_user_id())
                else:
                    abort(400)
            except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                issue = '盘点单号已存在，或关联资料无效。' if isinstance(exc, sqlite3.IntegrityError) else str(exc)
            else:
                return redirect(url_for('materials_erp_v2_stocktake_detail', identifier=identifier))
        with connect(path()) as db:
            doc = dict(db.execute('SELECT * FROM erp_stocktakes_v2 WHERE id=?', (identifier,)).fetchone())
            saved = [dict(row) for row in db.execute('SELECT l.*,p.code,p.name,p.unit,w.name AS warehouse_name,loc.name AS location_name FROM erp_stocktake_lines_v2 l JOIN erp_products_v2 p ON p.id=l.product_id JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id JOIN erp_locations_v2 loc ON loc.id=l.location_id WHERE l.stocktake_id=? ORDER BY l.id', (identifier,))]
            for row in saved:
                row['current'] = _stock(db, row['product_id'], row['warehouse_id'], row['location_id'])
                row['difference'] = Decimal(row['counted']) - Decimal(row['snapshot'])
            people = people_choices(db)
            products = db.execute('SELECT * FROM erp_products_v2 ORDER BY active DESC,code').fetchall()
            locations = db.execute('SELECT l.*,w.name AS warehouse_name,w.active AS warehouse_active FROM erp_locations_v2 l JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id ORDER BY w.code,l.code').fetchall()
            adjustments = db.execute('SELECT d.id,d.doc_no,d.kind,d.status FROM erp_stocktake_docs_v2 s JOIN erp_inventory_docs_v2 d ON d.id=s.doc_id WHERE s.stocktake_id=? ORDER BY d.id', (identifier,)).fetchall()
        # Keep submitted values, but keep their original revision too: a stale form must
        # never silently overwrite a newer edit merely because validation redisplayed it.
        form_doc = dict(doc)
        if submitted is not None:
            form_doc.update(doc_no=request.form.get('doc_no', ''), revision=request.form.get('revision', ''))
            for key in ('department_id', 'employee_id'):
                if key in request.form:
                    form_doc[key] = request.form[key]
        return render_template('materials_erp_v2_stocktake_detail.html', doc=doc, form_doc=form_doc,
                               lines=saved, edit_lines=submitted if submitted is not None else saved,
                               products=products, locations=locations, adjustments=adjustments,
                               people=people, people_fields=PEOPLE_FIELDS, people_display=people_labels(doc, fields=PEOPLE_FIELDS),
                               people_snapshots={kind: decode(doc.get(kind + '_json')) for kind in ('department', 'employee')},
                               issue=issue, csrf_token=csrf_token(),
                               can_write=permitted('inventory', 'create'), can_print=permitted('inventory', 'print'),
                               can_approve=permitted('inventory', 'approve'), can_reverse=permitted('inventory', 'reverse')), (400 if issue else 200)
