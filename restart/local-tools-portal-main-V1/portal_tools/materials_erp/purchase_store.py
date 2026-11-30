"""Purchase orders, stock-aware material planning, and source traceability."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .inventory_store import initialize, quantity, _require_text, _log, _stock
from .sales_store import connect
from .purchase_payment_store import check_order_payment_changes
from .purchase_supplier import resolve_supplier
from .document_people import resolve_people, save_people
from .purchase_currency import resolve_currency
from .purchase_contract import contract_values, line_snapshot, defaults, encode, decode, LINE_FIELDS


def next_purchase_order_no(db):
    """Suggest today's next number; saving still enforces unique order numbers."""
    day = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
    prefix = f'CGDD-{day}-'
    pattern = re.compile(re.escape(prefix) + r'([0-9]{5,})', re.IGNORECASE)
    highest = 0
    # Include deleted orders so their numbers are not reused.
    for row in db.execute('SELECT order_no FROM erp_purchase_orders_v2 WHERE order_no LIKE ?',
                          (prefix + '%',)):
        match = pattern.fullmatch(row['order_no'])
        if match:
            highest = max(highest, int(match.group(1)))
    return f'{prefix}{highest + 1:05d}'


def _purchase_people(db, values, current=None):
    """Purchase forms select only the employee; keep historical department data."""
    values = dict(values or {})
    current = dict(current or {})
    if 'employee_id' in values and 'department_id' not in values:
        raw = str(values['employee_id'] or '')
        if raw and raw != str(current.get('employee_id') or ''):
            if len(raw) <= 18 and raw.isascii() and raw.isdecimal():
                employee = db.execute("SELECT department_id FROM erp_basic_records_v2 WHERE id=? AND kind='employee' AND active=1", (int(raw),)).fetchone()
                if employee:
                    values['department_id'] = employee['department_id']
        # An unchanged employee uses the original document snapshots, even after a transfer.
    return resolve_people(db, values, current=current)


def _insert_order(db, *, order_no, supplier, currency, lines, actor_id, contract=None, supplier_id=None, currency_id=None, currency_snapshot=None, people=None):
    if not lines:
        raise ValueError('采购订单至少需要一条明细')
    resolved_people = _purchase_people(db, people)
    supplier_id, supplier, contract = resolve_supplier(db, supplier_id, supplier, contract)
    currency_id, currency, snapshot = resolve_currency(db, currency_id, currency)
    if currency_snapshot is not None:
        if currency_snapshot.get("id") != currency_id or currency_snapshot.get("code") != currency:
            raise ValueError("货币资料已变化，请核对后重新上传")
        snapshot = currency_snapshot
    cur = db.execute('INSERT INTO erp_purchase_orders_v2(order_no,supplier,currency,created_by,contract_json,supplier_id,currency_id,currency_json) VALUES(?,?,?,?,?,?,?,?)',
                     (_require_text(order_no, '采购单号'), _require_text(supplier, '供应商'), _require_text(currency, '币别'), actor_id, encode(contract_values(contract, defaults(db))), supplier_id, currency_id, encode(snapshot)))
    for line in lines:
        product_id = int(line['product_id'])
        product = db.execute('SELECT * FROM erp_products_v2 WHERE id=? AND active=1', (product_id,)).fetchone()
        if not product:
            raise ValueError('商品不存在或已停用')
        tax_rate = quantity(line.get('tax_rate', 0))
        if tax_rate > 100:
            raise ValueError('税率不能超过 100%')
        db.execute('INSERT INTO erp_purchase_lines_v2(order_id,product_id,quantity,tax_price,tax_rate,production_task_id,planned_warehouse_id,snapshot_json,plan_line_id) VALUES(?,?,?,?,?,?,?,?,?)',
                   (cur.lastrowid, product_id, str(quantity(line['quantity'], positive=True)), str(quantity(line.get('tax_price', 0))), str(tax_rate), line.get('task_id'), line.get('warehouse_id'), encode(line_snapshot(product,line)), line.get('plan_line_id')))
    save_people(db, cur.lastrowid, resolved_people, table='erp_purchase_orders_v2')
    _log(db, 'purchase', cur.lastrowid, '新增', actor_id)
    return cur.lastrowid


def create_purchase_order(path: Path, *, order_no: str, supplier: str, currency: str, lines: list[dict], actor_id: int, contract: dict | None = None, supplier_id=None, currency_id=None, people=None) -> int:
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        # Manually created orders are deliberately unallocated.
        safe_lines = [{k: line[k] for k in ('product_id', 'quantity', 'tax_price', 'tax_rate', *LINE_FIELDS) if k in line} for line in lines]
        return _insert_order(db, order_no=order_no, supplier=supplier, currency=currency, lines=safe_lines, actor_id=actor_id, contract=contract, supplier_id=supplier_id, currency_id=currency_id, people=people)


def set_purchase_approval(path: Path, order_id: int, *, approve: bool, actor_id: int):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (order_id,)).fetchone()
        if not order or order['status'] != ('未审核' if approve else '已审核'):
            raise ValueError('采购订单不存在或状态不允许操作')
        if not approve and db.execute('SELECT 1 FROM erp_inventory_lines_v2 i JOIN erp_purchase_lines_v2 p ON p.id=i.purchase_line_id WHERE p.order_id=? LIMIT 1', (order_id,)).fetchone():
            raise ValueError('采购订单已有入库单，不能反审核')
        db.execute('UPDATE erp_purchase_orders_v2 SET status=?,revision=revision+1 WHERE id=?', ('已审核' if approve else '未审核', order_id))
        _log(db, 'purchase', order_id, '审核' if approve else '反审核', actor_id)


def update_purchase_order(path: Path, order_id: int, *, supplier: str, currency: str, lines: list[dict], expected_ids: list[str], expected_revision: int, actor_id: int, contract: dict | None = None, supplier_id=None, currency_id=None, people=None):
    initialize(path)
    if not lines or len(lines) > 500:
        raise ValueError('采购订单须有 1 至 500 条明细')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (order_id,)).fetchone()
        if not order or order['status'] != '未审核':
            raise ValueError('仅未审核采购订单可以修改')
        if order['revision'] != expected_revision:
            raise ValueError('采购订单已变化，请刷新后重试')
        supplier_id, supplier, contract = resolve_supplier(db, supplier_id, supplier, contract, order=order)
        currency_id, currency, currency_snapshot = resolve_currency(db, currency_id, currency, order=order)
        resolved_people = _purchase_people(db, people, current=order)
        currency = _require_text(currency, '币别')
        supplier = _require_text(supplier, '供应商')
        existing = {str(r['id']): r for r in db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?', (order_id,))}
        ids = [str(line['id']) for line in lines if line.get('id')]
        if len(expected_ids) != len(set(expected_ids)) or set(expected_ids) != set(existing) or len(ids) != len(set(ids)) or not set(ids).issubset(existing):
            raise ValueError('采购明细已变化，请刷新后重试')
        if db.execute('SELECT 1 FROM erp_inventory_lines_v2 i JOIN erp_purchase_lines_v2 p ON p.id=i.purchase_line_id WHERE p.order_id=? LIMIT 1', (order_id,)).fetchone():
            raise ValueError('采购订单已有入库单，不能修改')
        for line in lines:
            line_id = str(line.get('id') or '')
            product_id = int(line['product_id'])
            product = db.execute('SELECT * FROM erp_products_v2 WHERE id=? AND active=1', (product_id,)).fetchone()
            if not product:
                raise ValueError('商品不存在或已停用')
            if line_id and existing[line_id]['production_task_id'] is not None and product_id != existing[line_id]['product_id']:
                raise ValueError('关联生产任务的明细不能更换商品，请删除该行后重新计算缺料')
            amount, price, rate = quantity(line['quantity'], positive=True), quantity(line['tax_price']), quantity(line['tax_rate'])
            if line_id and existing[line_id]['plan_line_id']:
                plan_id = existing[line_id]['plan_line_id']
                plan = db.execute('SELECT quantity,closed FROM erp_procurement_plan_lines_v2 WHERE id=?', (plan_id,)).fetchone()
                other = sum((Decimal(r[0]) for r in db.execute("SELECT l.quantity FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE l.plan_line_id=? AND l.id!=? AND o.status!='已删除'", (plan_id, line_id))), Decimal(0))
                if amount + other > Decimal(plan['quantity']) or (plan['closed'] and amount > Decimal(existing[line_id]['quantity'])):
                    raise ValueError('采购数量超过采购计划可转数量')
            if rate > 100:
                raise ValueError('税率不能超过 100%')
            snapshot = encode(line_snapshot(product, line, decode(existing[line_id]['snapshot_json']) if line_id else None))
            if line_id:
                db.execute('UPDATE erp_purchase_lines_v2 SET product_id=?,quantity=?,tax_price=?,tax_rate=?,snapshot_json=? WHERE id=? AND order_id=?', (product_id, str(amount), str(price), str(rate), snapshot, line_id, order_id))
            else:
                db.execute('INSERT INTO erp_purchase_lines_v2(order_id,product_id,quantity,tax_price,tax_rate,snapshot_json) VALUES(?,?,?,?,?,?)', (order_id, product_id, str(amount), str(price), str(rate), snapshot))
        for line_id in set(existing) - set(ids):
            db.execute('DELETE FROM erp_purchase_lines_v2 WHERE id=? AND order_id=?', (line_id, order_id))
        check_order_payment_changes(db, order_id, supplier=supplier, currency=currency,
                                    supplier_id=supplier_id, currency_id=currency_id)
        contract_json = encode(contract_values(contract, decode(order['contract_json'])))
        db.execute('UPDATE erp_purchase_orders_v2 SET supplier=?,currency=?,contract_json=?,supplier_id=?,currency_id=?,currency_json=?,revision=revision+1 WHERE id=?', (supplier, currency, contract_json, supplier_id, currency_id, encode(currency_snapshot), order_id))
        save_people(db, order_id, resolved_people, table='erp_purchase_orders_v2')
        _log(db, 'purchase', order_id, '修改', actor_id)


def delete_purchase_draft(path: Path, order_id: int, *, expected_revision: int, actor_id: int):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute('SELECT status,revision FROM erp_purchase_orders_v2 WHERE id=?', (order_id,)).fetchone()
        if not order or order['status'] != '未审核':
            raise ValueError('仅未审核采购订单可以删除')
        if order['revision'] != expected_revision:
            raise ValueError('采购订单已变化，请刷新后重试')
        if db.execute('SELECT 1 FROM erp_inventory_lines_v2 i JOIN erp_purchase_lines_v2 p ON p.id=i.purchase_line_id WHERE p.order_id=? LIMIT 1', (order_id,)).fetchone():
            raise ValueError('采购订单已有入库单，不能删除')
        if db.execute("SELECT 1 FROM erp_purchase_payments_v2 WHERE order_id=? AND status!='已删除' LIMIT 1", (order_id,)).fetchone():
            raise ValueError('采购订单已有付款单据，请先处理关联单据后再删除')
        db.execute("UPDATE erp_purchase_orders_v2 SET status='已删除',revision=revision+1 WHERE id=?", (order_id,))
        _log(db, 'purchase', order_id, '删除草稿', actor_id)


def _outstanding(db):
    allocated = defaultdict(Decimal)
    unallocated = defaultdict(Decimal)
    for line in db.execute("SELECT l.* FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE o.status!='已删除'").fetchall():
        received = sum((Decimal(r[0]) for r in db.execute("SELECT l.quantity FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id WHERE l.purchase_line_id=? AND l.retired=0 AND d.status='已审核'", (line['id'],))), Decimal(0))
        left = max(Decimal(0), Decimal(line['quantity']) - received)
        if line['production_task_id'] is not None:
            allocated[(line['production_task_id'], line['product_id'], line['planned_warehouse_id'])] += left
        else:
            unallocated[line['product_id']] += left
    return allocated, unallocated


def _shortage_plan(db, task_ids):
    ids = sorted({int(value) for value in task_ids})
    if not ids or len(ids) > 500:
        raise ValueError('请选择 1 至 500 个生产任务')
    placeholders = ','.join('?' for _ in ids)
    tasks = db.execute(f"SELECT id FROM erp_production_tasks_v2 WHERE status='已审核' AND id IN ({placeholders})", ids).fetchall()
    if len(tasks) != len(ids):
        raise ValueError('生产任务不存在或未审核')
    allocated, unallocated = _outstanding(db)
    groups = defaultdict(list)
    for row in db.execute("SELECT r.*,t.task_no FROM erp_reservations_v2 r JOIN erp_production_tasks_v2 t ON t.id=r.task_id WHERE t.status='已审核' ORDER BY r.task_id").fetchall():
        groups[(row['material_id'], row['warehouse_id'])].append(row)
    result = []
    for (product_id, warehouse_id), rows in sorted(groups.items()):
        selected = [r for r in rows if r['task_id'] in ids]
        if not selected:
            continue
        actual = _stock(db, product_id, warehouse_id)
        total_reserved = sum((Decimal(r['required']) - Decimal(r['issued']) for r in rows), Decimal(0))
        def net(r):
            demand = Decimal(r['required']) - Decimal(r['issued'])
            return max(Decimal(0), demand - allocated[(r['task_id'], product_id, warehouse_id)])
        # Stock is first reserved for other tasks, then assigned in task order.
        usable = max(Decimal(0), actual - sum((net(r) for r in rows if r['task_id'] not in ids), Decimal(0)))
        product = db.execute('SELECT code,name,unit FROM erp_products_v2 WHERE id=?', (product_id,)).fetchone()
        warehouse = db.execute('SELECT name FROM erp_warehouses_v2 WHERE id=?', (warehouse_id,)).fetchone()
        for r in selected:
            demand = Decimal(r['required']) - Decimal(r['issued'])
            pending = allocated[(r['task_id'], product_id, warehouse_id)]
            uncovered = net(r)
            stock_used = min(usable, uncovered)
            usable -= stock_used
            result.append({'task_id': r['task_id'], 'task_no': r['task_no'], 'product_id': product_id, 'product_code': product['code'], 'product_name': product['name'], 'unit': product['unit'], 'warehouse_id': warehouse_id, 'warehouse_name': warehouse['name'], 'required': demand, 'actual': actual, 'reserved': total_reserved, 'available': actual - total_reserved, 'pending': pending, 'unallocated': unallocated[product_id], 'stock_allocated': stock_used, 'shortage': uncovered - stock_used})
    return result


def shortage_plan(path: Path, task_ids: list[int]) -> list[dict]:
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN')
        return _shortage_plan(db, task_ids)


def create_purchase_from_plan(path: Path, *, task_ids: list[int], expected: dict, order_no: str, supplier: str, currency: str, adjustments: dict, actor_id: int, nonce: str, supplier_id=None, contract: dict | None = None, currency_id=None, people=None) -> int:
    """Recalculate inside the write lock; reject stale previews or changed task sets."""
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not nonce or len(nonce) > 160:
            raise ValueError('采购计划标识无效')
        if db.execute('SELECT 1 FROM erp_purchase_plan_commits_v2 WHERE nonce=?', (nonce,)).fetchone():
            raise ValueError('该采购计划已经提交')
        current = _shortage_plan(db, task_ids)
        keys = {f"{r['task_id']}:{r['product_id']}:{r['warehouse_id']}": r for r in current}
        if set(expected) != set(keys) or any(Decimal(str(expected[k])) != v['shortage'] for k, v in keys.items()):
            raise ValueError('缺料或库存已变化，请重新计算后再生成采购订单')
        if set(adjustments) != set(keys):
            raise ValueError('采购调整明细与预览不一致')
        lines = []
        for key, row in keys.items():
            value = adjustments[key]
            amount = quantity(value.get('quantity', 0))
            if amount:
                lines.append({'task_id': row['task_id'], 'product_id': row['product_id'], 'warehouse_id': row['warehouse_id'], 'quantity': amount, 'tax_price': value.get('tax_price', 0), 'tax_rate': value.get('tax_rate', 0)})
        db.execute('INSERT INTO erp_purchase_plan_commits_v2(nonce,actor_id) VALUES(?,?)', (nonce, actor_id))
        return _insert_order(db, order_no=order_no, supplier=supplier, currency=currency, lines=lines, actor_id=actor_id, supplier_id=supplier_id, contract=contract, currency_id=currency_id, people=people)
