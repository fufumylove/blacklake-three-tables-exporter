"""Permission-checked, server-rendered print views for the new ledger."""
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal
from pathlib import Path

from flask import abort, render_template, request, url_for

from .amounts import gross_amount
from .purchase_contract import purchase_document
from .sales_store import connect
from .stocktake_store import initialize
from .inventory_store import _log
from .print_settings import PAPERS, read_print_settings
from .print_layout import document_context, layout

MODULE = {'sales': 'sales', 'purchase': 'purchase', 'bom': 'production', 'task': 'production', 'inventory': 'inventory', 'stocktake': 'inventory', 'master': 'master'}


def document(db, kind, identifier):
    headers, rows, total, notes = [], [], None, ''
    if kind in {'sales', 'purchase'}:
        sales = kind == 'sales'
        table = 'sales_orders_v2' if sales else 'erp_purchase_orders_v2'
        doc = db.execute(f'SELECT * FROM {table} WHERE id=?', (identifier,)).fetchone()
        if not doc or doc['status'] == '已删除' or (sales and doc['deleted']):
            abort(404)
        title = '销售订单' if sales else '采购订单'
        from .purchase_contract import decode
        snapshot = decode(doc['currency_json'])
        currency_label = doc['currency'] + (' · ' + snapshot['name'] if snapshot.get('name') else '') + ('（' + snapshot['symbol'] + '）' if snapshot.get('symbol') else '')
        headers = [('单号', doc['order_no']), ('状态', doc['status']), ('币别', currency_label)]
        if sales:
            from .document_people import people_labels
            headers += [('合同日期', doc['order_on']), ('客户', doc['customer_code'] + ' ' + doc['customer_name']), ('PO Number', doc['po_number'])]
            headers += [(label, value) for label, value in people_labels(doc) if value]
            items = db.execute('SELECT product_code AS code,product_name AS name,unit,quantity,tax_price,tax_rate,delivery_on FROM sales_order_lines_v2 WHERE order_id=? ORDER BY line_no', (identifier,)).fetchall()
            notes = doc['notes']
        else:
            headers += [('供应商', doc['supplier']), ('创建日期', doc['created_at'][:10])]
            items = db.execute('SELECT p.code,p.name,p.unit,l.quantity,l.tax_price,l.tax_rate FROM erp_purchase_lines_v2 l JOIN erp_products_v2 p ON p.id=l.product_id WHERE l.order_id=? ORDER BY l.id', (identifier,)).fetchall()
        columns = ['商品编码', '商品名称', '单位', '数量', '含税单价', '税率 %', '含税金额'] + (['交货日期'] if sales else [])
        total = Decimal(0)
        for item in items:
            amount = gross_amount(item['quantity'], item['tax_price'])
            total += amount
            rows.append([item[k] for k in ('code', 'name', 'unit', 'quantity', 'tax_price', 'tax_rate')] + [amount] + ([item['delivery_on']] if sales else []))
        total = f'{total:.2f} {doc["currency"]}'
    elif kind in {'inventory', 'stocktake'}:
        stocktake = kind == 'stocktake'
        table = 'erp_stocktakes_v2' if stocktake else 'erp_inventory_docs_v2'
        doc = db.execute(f'SELECT * FROM {table} WHERE id=?', (identifier,)).fetchone()
        if not doc or doc['status'] == '已删除':
            abort(404)
        title = '物料清点单' if stocktake else doc['kind'] + '单'
        headers = [('单号', doc['doc_no']), ('状态', doc['status']), ('创建日期', doc['created_at'][:10])]
        from .document_people import people_labels, inventory_people_fields
        headers += [(label, value) for label, value in people_labels(doc, fields=inventory_people_fields('物料清点' if stocktake else doc['kind'])) if value]
        line_table, foreign_key = ('erp_stocktake_lines_v2', 'stocktake_id') if stocktake else ('erp_inventory_lines_v2', 'doc_id')
        active_lines = '' if stocktake else ' AND l.retired=0'
        source_columns = '' if stocktake else ',so.order_no AS sales_order,po.order_no AS purchase_order'
        source_joins = '' if stocktake else ''' LEFT JOIN sales_order_lines_v2 sl ON sl.id=l.sales_line_id
            LEFT JOIN sales_orders_v2 so ON so.id=sl.order_id
            LEFT JOIN erp_purchase_lines_v2 pl ON pl.id=l.purchase_line_id
            LEFT JOIN erp_purchase_orders_v2 po ON po.id=pl.order_id'''
        task_no = ''
        if not stocktake and doc['task_id']:
            task = db.execute('SELECT task_no FROM erp_production_tasks_v2 WHERE id=?', (doc['task_id'],)).fetchone()
            task_no = task['task_no'] if task else ''
            headers.append(('生产任务', task_no))
        items = db.execute(f'SELECT l.*,p.code,p.name,p.unit,w.name AS warehouse,loc.name AS location{source_columns} FROM {line_table} l JOIN erp_products_v2 p ON p.id=l.product_id JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id JOIN erp_locations_v2 loc ON loc.id=l.location_id{source_joins} WHERE l.{foreign_key}=?{active_lines} ORDER BY l.id', (identifier,)).fetchall()
        columns = ['商品编码', '商品名称', '单位', '仓库', '仓位'] + (['账面数量', '实盘数量', '差异'] if stocktake else ['数量'])
        with_source = not stocktake and doc['kind'] in {'采购入库', '销售出库'}
        if with_source:
            columns.append('源单单号')
        for item in items:
            rows.append([item[k] for k in ('code', 'name', 'unit', 'warehouse', 'location')] + ([item['snapshot'], item['counted'], Decimal(item['counted']) - Decimal(item['snapshot'])] if stocktake else [item['quantity']]) + ([item['sales_order'] or item['purchase_order'] or ''] if with_source else []))
    elif kind in {'bom', 'task'}:
        task = kind == 'task'
        if task:
            doc = db.execute('SELECT t.*,p.code,p.name,p.unit,b.version,o.order_no,o.customer_name,o.po_number,l.delivery_on,w.name AS warehouse FROM erp_production_tasks_v2 t JOIN erp_boms_v2 b ON b.id=t.bom_id JOIN erp_products_v2 p ON p.id=b.product_id JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id JOIN sales_orders_v2 o ON o.id=l.order_id JOIN erp_warehouses_v2 w ON w.id=t.warehouse_id WHERE t.id=?', (identifier,)).fetchone()
        else:
            doc = db.execute('SELECT b.*,p.code,p.name,p.unit FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE b.id=?', (identifier,)).fetchone()
        if not doc or (task and doc['status'] == '已删除'):
            abort(404)
        title = '生产任务单' if task else 'BOM 物料清单'
        headers = [('成品', doc['code'] + ' ' + doc['name']), ('BOM 版本', doc['version']), ('状态', doc['status'])]
        if task:
            from .document_people import people_labels, TASK_PEOPLE_FIELDS
            headers += [(label,value) for label,value in people_labels(doc,fields=TASK_PEOPLE_FIELDS) if value]
            headers += [('任务单号', doc['task_no']), ('销售合同', doc['order_no']), ('生产数量', doc['quantity'] + ' ' + doc['unit'])]
            headers += [('客户', doc['customer_name']), ('PO Number', doc['po_number']), ('交货日期', doc['delivery_on']), ('领料仓库', doc['warehouse'])]
            items = db.execute('SELECT p.code,p.name,p.unit,r.required,r.issued FROM erp_reservations_v2 r JOIN erp_products_v2 p ON p.id=r.material_id WHERE r.task_id=? ORDER BY r.id', (identifier,)).fetchall()
            columns = ['物料编码', '物料名称', '单位', '需求数量', '已领数量', '未领数量']
            notes = '未领数量为需求数量减已领数量，不等于缺料或可用库存。'
        else:
            items = db.execute('SELECT p.code,p.name,p.unit,l.usage FROM erp_bom_lines_v2 l JOIN erp_products_v2 p ON p.id=l.material_id WHERE l.bom_id=? ORDER BY l.id', (identifier,)).fetchall()
            columns = ['物料编码', '物料名称', '单位', '每件用量']
        rows = [list(item) for item in items]
        if task:
            for row in rows:
                row.append(max(Decimal(0), Decimal(row[3]) - Decimal(row[4])))
    else:
        abort(404)
    reference = next((value for label,value in headers if label in {'单号', '任务单号'}), '')
    if kind == 'bom':
        reference = doc['code'] + ' / ' + doc['version']
    return dict(title=title, headers=headers, columns=columns, rows=rows, total=total, notes=notes, reference=reference,
                **document_context(kind, headers, doc['kind'] if kind == 'inventory' else ''),
                created_by=doc['created_by'] if 'created_by' in doc.keys() else None)


def register_print_v2(app, *, db_path, require_access, current_user_id, can_action, list_users=None):
    @app.get('/materials-erp/v2/print/<kind>/<int:identifier>')
    def materials_erp_v2_print(kind, identifier):
        module = MODULE.get(kind)
        if not module:
            abort(404)
        denied = require_access('materials_erp', url_for('materials_erp_sales_v2'))
        if denied is not None:
            return denied
        if current_user_id() is None or not can_action(module, 'view') or not can_action(module, 'print'):
            abort(403)
        path = Path(db_path())
        initialize(path)
        with connect(path) as db:
            db.execute('BEGIN')
            settings = read_print_settings(db)
            paper_key = request.args.get('paper', 'a4-portrait' if kind == 'purchase' else settings['paper'])
            if paper_key not in PAPERS:
                return '打印纸张无效', 400
            if kind == 'master':
                # A single catalogue print includes every maintained basic-data family.
                if identifier != 0:
                    abort(404)
                from .master_store import KINDS, query_records
                from .master_fields import FIELDS, field_text
                category = request.args.get('category', '')
                if category and category not in KINDS:
                    abort(404)
                rows = []
                fields = FIELDS.get(category, [])
                columns = ['类别', '编码', '名称', '单位 / 所属仓库'] + [f[1] for f in fields] + ['状态', '备注']
                if not category:
                    columns.insert(4, '业务资料')
                try:
                    for family in ([category] if category else KINDS):
                        for item in query_records(db, family, request.args.get('q', '').strip()[:160], request.args.get('status', 'all')):
                            extra = item.get('unit') or item.get('warehouse_name') or ''
                            structured = [field_text(item, f[0]) for f in fields]
                            if not category:
                                structured = ['；'.join(f'{label}：{field_text(item,key)}' for key,label,*_ in FIELDS.get(family, []) if field_text(item,key))]
                            rows.append([KINDS[family], item['code'], item['name'], extra, *structured, '启用' if item['active'] else '停用', item['details']])
                except ValueError:
                    return '打印筛选条件无效', 400
                data = dict(title=(KINDS[category] if category else '基础资料') + '列表', headers=[('记录数', str(len(rows)))], columns=columns, rows=rows, total=None, notes='', created_by=None,
                            **document_context('master', []))
            elif kind == 'purchase':
                data = purchase_document(db, identifier)
            else:
                data = document(db, kind, identifier)
        # A preview is auditable; this deliberately does not claim a physical print occurred.
        with connect(path) as db:
            _log(db, kind, identifier, '打开打印预览', current_user_id())
        users = list_users() if list_users is not None else []
        creator = next((user.get('display_name') or user.get('username') or '' for user in users if user['id'] == data['created_by']), '')
        if kind != 'purchase':
            data.update(layout(data['columns'], data['rows']))
        return render_template('materials_erp_v2_purchase_print.html' if kind == 'purchase' else 'materials_erp_v2_print.html', **data, creator=creator, settings=settings,
                               paper_key=paper_key, paper=PAPERS[paper_key], papers=PAPERS,
                               printed_at=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M'))
