"""Master-data maintenance with stable business identities and audited lifecycle."""
from collections import defaultdict
from decimal import Decimal
import json
import re

from .sales_store import connect
from .master_fields import FIELDS, initialize_schema as initialize_fields, validate_fields, decorate_record

KINDS = {'product': '商品资料', 'warehouse': '仓库', 'location': '仓位', 'supplier': '供应商信息',
         'department': '部门', 'employee': '职员', 'currency': '货币', 'unit': '计量单位'}
TABLES = {'product': 'erp_products_v2', 'warehouse': 'erp_warehouses_v2', 'location': 'erp_locations_v2'}


def next_master_code(db, kind):
    """Suggest, without reserving, the next code in the most-used numeric series."""
    if kind not in KINDS:
        raise ValueError('基础资料类别无效')
    table = TABLES.get(kind, 'erp_basic_records_v2')
    rows = db.execute(f'SELECT id,code FROM {table}' +
                      (' WHERE kind=?' if kind not in TABLES else ''),
                      [kind] if kind not in TABLES else []).fetchall()
    series = defaultdict(list)
    codes = {row['code'].casefold() for row in rows}
    for row in rows:
        match = re.fullmatch(r'(.*?)([0-9]+)', row['code'])
        if match:
            prefix, digits = match.groups()
            series[prefix.casefold()].append((row['id'], prefix, digits))
    if series:
        group = max(series.values(), key=lambda items: (len(items), max(x[0] for x in items)))
        prefix = max(group)[1]
        width = max(len(x[2]) for x in group)
        number = max(int(x[2]) for x in group) + 1
        candidate = prefix + str(number).zfill(width)
        if len(candidate) <= 160:
            return candidate
    prefix = {'product': 'SP', 'warehouse': 'CK', 'location': 'CW', 'supplier': 'GYS',
              'department': 'BM', 'employee': 'ZY', 'currency': 'HB', 'unit': 'DW'}[kind]
    width = 5 if kind == 'supplier' else 3
    number = 1
    while (candidate := prefix + str(number).zfill(width)).casefold() in codes:
        number += 1
    return candidate


def require_active_stock_masters(db, lines):
    """A reversal must not recreate stock in disabled master records."""
    for line in lines:
        if not db.execute('''SELECT 1 FROM erp_products_v2 p
            JOIN erp_locations_v2 l ON l.id=?
            JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id
            WHERE p.id=? AND w.id=? AND p.active=1 AND w.active=1 AND l.active=1''',
            (line['location_id'], line['product_id'], line['warehouse_id'])).fetchone():
            raise ValueError('商品、仓库或仓位已停用，请先启用后反审核')


def initialize_schema(db):
    for table in [*TABLES.values(), 'erp_basic_records_v2']:
        columns = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
        if 'revision' not in columns:
            db.execute(f'ALTER TABLE {table} ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
        if 'details' not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN details TEXT NOT NULL DEFAULT ''")
    initialize_fields(db)
    from .product_unit import initialize_schema as initialize_units
    initialize_units(db)
    db.execute('''CREATE TABLE IF NOT EXISTS erp_master_history_v2 (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, record_id INTEGER NOT NULL,
        before_json TEXT NOT NULL, after_json TEXT NOT NULL, reason TEXT NOT NULL,
        actor_id INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')


def record(db, kind, identifier):
    if kind not in KINDS:
        raise ValueError('基础资料类别无效')
    table = TABLES.get(kind, 'erp_basic_records_v2')
    condition = '' if kind in TABLES else ' AND kind=?'
    return db.execute(f'SELECT * FROM {table} WHERE id=?{condition}', [identifier] + ([] if kind in TABLES else [kind])).fetchone()


def has_table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def used(db, kind, item):
    """Identity changes never reinterpret existing or recoverable business rows."""
    identifier = item['id']
    if kind in TABLES:
        column = {'product': 'product_id', 'warehouse': 'warehouse_id', 'location': 'location_id'}[kind]
        for table in ('erp_inventory_lines_v2', 'erp_stock_movements_v2', 'erp_stocktake_lines_v2'):
            if has_table(db, table) and db.execute(f'SELECT 1 FROM {table} WHERE {column}=? LIMIT 1', (identifier,)).fetchone():
                return True
    if kind == 'product':
        checks = [('SELECT 1 FROM erp_boms_v2 WHERE product_id=?', identifier),
                  ('SELECT 1 FROM erp_bom_lines_v2 WHERE material_id=?', identifier),
                  ('SELECT 1 FROM erp_purchase_lines_v2 WHERE product_id=?', identifier),
                  ('SELECT 1 FROM sales_order_lines_v2 WHERE product_code=? COLLATE NOCASE', item['code'])]
        return any(db.execute(sql, (arg,)).fetchone() for sql, arg in checks)
    if kind == 'warehouse':
        return any(db.execute(sql, (identifier,)).fetchone() for sql in (
            'SELECT 1 FROM erp_locations_v2 WHERE warehouse_id=?',
            'SELECT 1 FROM erp_production_tasks_v2 WHERE warehouse_id=?',
            'SELECT 1 FROM erp_purchase_lines_v2 WHERE planned_warehouse_id=?'))
    # Other families use text snapshots in current business documents. Their code
    # is stable by policy; names/notes remain editable through the versioned API.
    return kind not in TABLES


def disable_reason(db, kind, item):
    if kind not in TABLES:
        return ''
    identifier = item['id']
    column = {'product': 'product_id', 'warehouse': 'warehouse_id', 'location': 'location_id'}[kind]
    balances = defaultdict(Decimal)
    for row in db.execute(f'SELECT product_id,warehouse_id,location_id,delta FROM erp_stock_movements_v2 WHERE {column}=?', (identifier,)):
        balances[tuple(row[:3])] += Decimal(row['delta'])
    if any(balances.values()):
        return '仍有即时库存，请先完成库存处理再停用'
    # Reversed drafts also block, except generated stocktake adjustments (not editable).
    stocktake_guard = ' AND NOT EXISTS (SELECT 1 FROM erp_stocktake_docs_v2 s WHERE s.doc_id=d.id)' if has_table(db, 'erp_stocktake_docs_v2') else ''
    if db.execute(f"SELECT 1 FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id WHERE l.{column}=? AND l.retired=0 AND d.status='未审核'{stocktake_guard} LIMIT 1", (identifier,)).fetchone():
        return '仍有未审核出入库单，请先处理相关单据'
    if has_table(db, 'erp_stocktake_lines_v2') and db.execute(f"SELECT 1 FROM erp_stocktake_lines_v2 l JOIN erp_stocktakes_v2 d ON d.id=l.stocktake_id WHERE l.{column}=? AND d.status='未审核' LIMIT 1", (identifier,)).fetchone():
        return '仍有未审核盘点单，请先处理盘点'
    if kind == 'product':
        if db.execute("SELECT 1 FROM erp_boms_v2 b LEFT JOIN erp_bom_lines_v2 l ON l.bom_id=b.id WHERE b.status='已审核' AND (b.product_id=? OR l.material_id=?)", (identifier, identifier)).fetchone():
            return '仍被已审核 BOM 使用，请先调整 BOM'
        for table, orders, source_column, where, arg in [
            ('sales_order_lines_v2', 'sales_orders_v2', 'sales_line_id', 'l.product_code=? COLLATE NOCASE AND o.deleted=0', item['code']),
            ('erp_purchase_lines_v2', 'erp_purchase_orders_v2', 'purchase_line_id', "l.product_id=? AND o.status!='已删除'", identifier),
        ]:
            for line in db.execute(f'SELECT l.id,l.quantity FROM {table} l JOIN {orders} o ON o.id=l.order_id WHERE {where}', (arg,)):
                done = sum((Decimal(r[0]) for r in db.execute(f"SELECT i.quantity FROM erp_inventory_lines_v2 i JOIN erp_inventory_docs_v2 d ON d.id=i.doc_id WHERE i.{source_column}=? AND i.retired=0 AND d.status='已审核'", (line['id'],))), Decimal(0))
                if done < Decimal(line['quantity']):
                    return '仍有未完成的销售或采购订单，请先完成或删除草稿'
    if kind in {'product', 'warehouse'}:
        condition = 'r.material_id=?' if kind == 'product' else 'r.warehouse_id=?'
        for row in db.execute(f"SELECT r.required,r.issued FROM erp_reservations_v2 r JOIN erp_production_tasks_v2 t ON t.id=r.task_id WHERE {condition} AND t.status IN ('未审核','已审核')", (identifier,)):
            if Decimal(row['required']) > Decimal(row['issued']):
                return '仍有生产任务用料需求或库存占用，请先处理生产任务'
    if kind == 'warehouse':
        for task in db.execute("SELECT id,quantity FROM erp_production_tasks_v2 WHERE warehouse_id=? AND status IN ('未审核','已审核')", (identifier,)):
            done = sum((Decimal(r[0]) for r in db.execute("SELECT l.quantity FROM erp_inventory_docs_v2 d JOIN erp_inventory_lines_v2 l ON l.doc_id=d.id WHERE d.task_id=? AND d.kind='完工入库' AND d.status='已审核' AND l.retired=0", (task['id'],))), Decimal(0))
            if done < Decimal(task['quantity']):
                return '仍有未完成生产任务，请先处理生产任务'
        for line in db.execute("SELECT l.id,l.quantity FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE l.planned_warehouse_id=? AND o.status!='已删除'", (identifier,)):
            done = sum((Decimal(r[0]) for r in db.execute("SELECT l.quantity FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id WHERE l.purchase_line_id=? AND d.status='已审核' AND l.retired=0", (line['id'],))), Decimal(0))
            if done < Decimal(line['quantity']):
                return '仍有指定该仓库的未完成采购订单，请先处理采购订单'
    return ''


def update_master(path, kind, identifier, *, values, expected_revision, actor_id, action='save', reason='', image=None):
    from .inventory_store import initialize, _require_text, _log
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        item = record(db, kind, identifier)
        if not item:
            raise ValueError('基础资料不存在')
        if item['revision'] != expected_revision:
            raise ValueError('资料已被修改，请刷新后重新核对')
        changed = dict(item)
        if action == 'save':
            for key in ('code', 'name'):
                changed[key] = _require_text(values.get(key), '编码' if key == 'code' else '名称')
            changed['details'] = str(values.get('details') or '').strip()
            if len(changed['details']) > 500:
                raise ValueError('备注不能超过500字符')
            changed.update(validate_fields(db, kind, values, item))
            if kind == 'product':
                from .product_unit import resolve_unit
                changed.update(resolve_unit(db, values.get('unit_id'), values.get('unit'), product=item))
            if kind == 'location':
                changed['warehouse_id'] = int(values.get('warehouse_id') or 0)
                if changed['warehouse_id'] != item['warehouse_id'] and not db.execute('SELECT 1 FROM erp_warehouses_v2 WHERE id=? AND active=1', (changed['warehouse_id'],)).fetchone():
                    raise ValueError('目标仓库不存在或已停用')
            identities = ['code'] + (['unit', 'unit_id'] if kind == 'product' else ['warehouse_id'] if kind == 'location' else [])
            if any(changed[k] != item[k] for k in identities) and used(db, kind, item):
                raise ValueError('已使用的资料不能修改编码、单位或所属仓库；请新增资料')
        elif action in {'disable', 'enable'} and kind in TABLES:
            if not str(reason).strip():
                raise ValueError('请填写启用或停用原因')
            reason = _require_text(reason, '操作原因')
            if item['active'] == int(action == 'enable'):
                raise ValueError('资料状态已变化，请刷新后重试')
            if action == 'disable':
                blocked = disable_reason(db, kind, item)
                if blocked:
                    raise ValueError(blocked)
            elif kind == 'location' and not db.execute('SELECT 1 FROM erp_warehouses_v2 WHERE id=? AND active=1', (item['warehouse_id'],)).fetchone():
                raise ValueError('所属仓库已停用，请先启用仓库')
            changed['active'] = int(action == 'enable')
        else:
            raise ValueError('基础资料操作无效')
        table = TABLES.get(kind, 'erp_basic_records_v2')
        keys = ['code', 'name', 'details', 'active'] + (['unit', 'unit_id', 'unit_json'] if kind == 'product' else ['warehouse_id'] if kind == 'location' else [])
        keys += [field[0] for field in FIELDS.get(kind, [])]
        db.execute(f"UPDATE {table} SET {','.join(k+'=?' for k in keys)},revision=revision+1 WHERE id=?", [changed[k] for k in keys] + [identifier])
        if kind == 'product' and action == 'save':
            from .product_image import save
            save(db, identifier, image)
            if image is not None:
                changed['image_updated'] = True
        changed['revision'] += 1
        db.execute('INSERT INTO erp_master_history_v2(kind,record_id,before_json,after_json,reason,actor_id) VALUES(?,?,?,?,?,?)', (kind, identifier, json.dumps(decorate_record(db, item), ensure_ascii=False), json.dumps(decorate_record(db, changed), ensure_ascii=False), reason, actor_id))
        _log(db, kind, identifier, {'save': '修改基础资料', 'disable': '停用', 'enable': '启用'}[action], actor_id)


def query_records(db, kind, q='', status='all'):
    if kind not in KINDS or status not in {'all', 'active', 'disabled'}:
        raise ValueError('基础资料筛选条件无效')
    table = TABLES.get(kind, 'erp_basic_records_v2')
    clauses, args = [], []
    if kind not in TABLES:
        clauses.append('m.kind=?'); args.append(kind)
    if status != 'all':
        clauses.append('m.active=?'); args.append(int(status == 'active'))
    if q:
        # Literal keyword search (percent and underscore are not wildcards).
        clauses.append('(instr(lower(m.code),lower(?))>0 OR instr(lower(m.name),lower(?))>0)'); args += [q, q]
    join = ' LEFT JOIN erp_warehouses_v2 w ON w.id=m.warehouse_id' if kind == 'location' else ''
    extra = ',w.name AS warehouse_name,w.active AS warehouse_active' if kind == 'location' else ''
    return [decorate_record(db, r) for r in db.execute(f"SELECT m.*{extra} FROM {table} m{join} WHERE {' AND '.join(clauses) or '1=1'} ORDER BY m.code,m.id", args)]
