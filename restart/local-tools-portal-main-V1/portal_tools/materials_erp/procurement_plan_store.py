"""Persist material requests, then atomically convert selected lines by supplier."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .sales_store import connect
from .inventory_store import initialize, quantity, _log
from .purchase_store import _shortage_plan, _insert_order, next_purchase_order_no
from .purchase_supplier import resolve_supplier


def initialize_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS erp_procurement_plans_v2 (
            id INTEGER PRIMARY KEY, plan_no TEXT NOT NULL UNIQUE,
            created_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS erp_procurement_plan_lines_v2 (
            id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES erp_procurement_plans_v2(id),
            task_id INTEGER NOT NULL REFERENCES erp_production_tasks_v2(id),
            product_id INTEGER NOT NULL REFERENCES erp_products_v2(id),
            warehouse_id INTEGER NOT NULL REFERENCES erp_warehouses_v2(id),
            quantity TEXT NOT NULL, tax_price TEXT NOT NULL DEFAULT '0',
            tax_rate TEXT NOT NULL DEFAULT '0', closed INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS erp_procurement_plan_source_v2
            ON erp_procurement_plan_lines_v2(task_id,product_id,warehouse_id);
    """)
    if 'plan_line_id' not in {r[1] for r in db.execute('PRAGMA table_info(erp_purchase_lines_v2)')}:
        db.execute('ALTER TABLE erp_purchase_lines_v2 ADD COLUMN plan_line_id INTEGER REFERENCES erp_procurement_plan_lines_v2(id)')
    db.execute('CREATE INDEX IF NOT EXISTS erp_purchase_plan_line_v2 ON erp_purchase_lines_v2(plan_line_id)')


def plan_rows(db):
    converted = defaultdict(Decimal)
    orders = defaultdict(dict)
    for line in db.execute("SELECT l.plan_line_id,l.quantity,o.id,o.order_no FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE l.plan_line_id IS NOT NULL AND o.status!='已删除'"):
        converted[line['plan_line_id']] += Decimal(line['quantity'])
        orders[line['plan_line_id']][line['id']] = line['order_no']
    rows = []
    for raw in db.execute('''SELECT l.*,h.plan_no,t.task_no,t.status AS task_status,
            p.code,p.name,p.unit,p.supplier_id,w.name AS warehouse_name
            FROM erp_procurement_plan_lines_v2 l JOIN erp_procurement_plans_v2 h ON h.id=l.plan_id
            JOIN erp_production_tasks_v2 t ON t.id=l.task_id JOIN erp_products_v2 p ON p.id=l.product_id
            JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id ORDER BY h.id DESC,l.id'''):
        row = dict(raw)
        row['converted'] = converted[row['id']]
        row['remaining'] = max(Decimal(0), Decimal(row['quantity']) - row['converted'])
        row['orders'] = orders[row['id']]
        row['state'] = '已关闭' if row['closed'] else '已转采购' if not row['remaining'] else '部分转采购' if row['converted'] else '待采购'
        rows.append(row)
    return rows


def pending_plans(db):
    pending = defaultdict(Decimal)
    for row in plan_rows(db):
        if not row['closed']:
            pending[(row['task_id'], row['product_id'], row['warehouse_id'])] += row['remaining']
    return pending


def claim_nonce(db, nonce, actor_id):
    if not nonce or len(nonce) > 160:
        raise ValueError('采购计划标识无效')
    if db.execute('SELECT 1 FROM erp_purchase_plan_commits_v2 WHERE nonce=?', (nonce,)).fetchone():
        raise ValueError('本次操作已经提交，请刷新列表')
    db.execute('INSERT INTO erp_purchase_plan_commits_v2(nonce,actor_id) VALUES(?,?)', (nonce, actor_id))


def save_plan(path, *, task_ids, expected, adjustments, actor_id, nonce):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        claim_nonce(db, nonce, actor_id)
        current = _shortage_plan(db, task_ids)
        keys = {f"{r['task_id']}:{r['product_id']}:{r['warehouse_id']}": r for r in current}
        if set(expected) != set(keys) or any(Decimal(str(expected[k])) != r['shortage'] for k, r in keys.items()):
            raise ValueError('缺料或库存已变化，请重新计算后再生成计划单')
        if set(adjustments) != set(keys):
            raise ValueError('计划明细与预览不一致')
        pending = pending_plans(db)
        lines = []
        for key, row in keys.items():
            value = adjustments[key]
            amount = quantity(value.get('quantity', 0))
            if not amount:
                continue
            open_qty = pending[(row['task_id'], row['product_id'], row['warehouse_id'])]
            if amount > max(Decimal(0), row['shortage'] - open_qty):
                raise ValueError(f"物料 {row['product_code']} 的计划数量超过剩余缺料；已有未转计划 {open_qty}，请重新计算或查看采购计划单")
            price, rate = quantity(value.get('tax_price', 0)), quantity(value.get('tax_rate', 0))
            if rate > 100:
                raise ValueError('税率不能超过 100%')
            lines.append((row, amount, price, rate))
        if not lines:
            raise ValueError('请至少填写一条大于 0 的计划数量')
        day = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
        # IDs never reuse a number, including closed plans.
        identifier = db.execute('SELECT COALESCE(MAX(id),0)+1 FROM erp_procurement_plans_v2').fetchone()[0]
        plan_no = f'CGJH-{day}-{identifier:05d}'
        plan_id = db.execute('INSERT INTO erp_procurement_plans_v2(plan_no,created_by) VALUES(?,?)', (plan_no, actor_id)).lastrowid
        for row, amount, price, rate in lines:
            db.execute('INSERT INTO erp_procurement_plan_lines_v2(plan_id,task_id,product_id,warehouse_id,quantity,tax_price,tax_rate) VALUES(?,?,?,?,?,?,?)',
                (plan_id, row['task_id'], row['product_id'], row['warehouse_id'], str(amount), str(price), str(rate)))
        _log(db, 'procurement_plan', plan_id, '新增', actor_id)
        return plan_id


def convert_plan_lines(path, *, selections, currency, currency_id, people, actor_id, nonce):
    if not selections or len(selections) > 500:
        raise ValueError('请选择 1 至 500 条计划明细')
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        claim_nonce(db, nonce, actor_id)
        rows = {str(row['id']): row for row in plan_rows(db)}
        if any(str(key) not in rows for key in selections):
            raise ValueError('所选计划不存在，请刷新列表')
        current = _shortage_plan(db, [rows[str(key)]['task_id'] for key in selections])
        available = {(r['task_id'], r['product_id'], r['warehouse_id']): r['shortage'] for r in current}
        groups = {}
        for key, value in selections.items():
            row = rows.get(str(key))
            if not row or row['closed'] or not row['remaining']:
                raise ValueError('所选计划已关闭或已全部转采购，请刷新列表')
            if row['task_status'] != '已审核':
                raise ValueError(f"生产任务 {row['task_no']} 未审核或已取消，不能转采购")
            if quantity(value.get('expected_remaining')) != row['remaining']:
                raise ValueError('计划已转采购数量发生变化，请刷新列表')
            amount = quantity(value.get('quantity'), positive=True)
            if amount > row['remaining']:
                raise ValueError(f"物料 {row['code']} 的采购数量超过计划未转数量")
            source = (row['task_id'], row['product_id'], row['warehouse_id'])
            if amount > available.get(source, Decimal(0)):
                raise ValueError(f"物料 {row['code']} 的当前缺料已变化，请减少采购数量或关闭未转需求")
            available[source] -= amount
            if not value.get('supplier_id'):
                raise ValueError(f"请为物料 {row['code']} 选择供应商")
            supplier_id, _, _ = resolve_supplier(db, value['supplier_id'], '', None)
            groups.setdefault(supplier_id, []).append(dict(product_id=row['product_id'], task_id=row['task_id'],
                warehouse_id=row['warehouse_id'], plan_line_id=row['id'], quantity=amount,
                tax_price=value.get('tax_price', row['tax_price']), tax_rate=value.get('tax_rate', row['tax_rate'])))
        orders = []
        for supplier_id, lines in groups.items():
            order_id = _insert_order(db, order_no=next_purchase_order_no(db), supplier='', supplier_id=supplier_id,
                currency=currency, currency_id=currency_id, people=people, lines=lines, actor_id=actor_id)
            orders.append(order_id)
        for plan_id in {rows[str(key)]['plan_id'] for key in selections}:
            _log(db, 'procurement_plan', plan_id, '转采购订单', actor_id)
        return orders


def close_plan_lines(path, *, identifiers, actor_id):
    if not identifiers or len(identifiers) > 500:
        raise ValueError('请选择需要关闭的计划明细')
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        for identifier in identifiers:
            row = db.execute('SELECT plan_id FROM erp_procurement_plan_lines_v2 WHERE id=? AND closed=0', (identifier,)).fetchone()
            if not row:
                raise ValueError('计划明细不存在或已关闭')
            db.execute('UPDATE erp_procurement_plan_lines_v2 SET closed=1 WHERE id=?', (identifier,))
            _log(db, 'procurement_plan', row['plan_id'], '关闭未转需求', actor_id)
