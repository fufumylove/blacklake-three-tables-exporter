"""Shared source and master-data checks for inventory drafts and approval."""
from collections import defaultdict
from decimal import Decimal


def validated_lines(db, kind, task_id, lines):
    from .inventory_store import INBOUND_KINDS, OUTBOUND_KINDS, quantity
    if kind not in INBOUND_KINDS | OUTBOUND_KINDS or not 1 <= len(lines) <= 500:
        raise ValueError('库存单须有 1 至 500 条明细')
    if (kind in {'生产领料', '完工入库'}) != (task_id is not None):
        raise ValueError('生产领料及完工入库须关联生产任务')
    task = None
    if task_id is not None:
        task = db.execute("SELECT t.*,b.product_id FROM erp_production_tasks_v2 t JOIN erp_boms_v2 b ON b.id=t.bom_id WHERE t.id=? AND t.status='已审核'", (task_id,)).fetchone()
        if not task:
            raise ValueError('生产任务不存在或未审核')
    result = []
    for row in lines:
        line = dict(row)
        for key in ('product_id', 'warehouse_id', 'location_id'):
            line[key] = int(line[key])
        for key in ('sales_line_id', 'purchase_line_id'):
            line[key] = int(line[key]) if line.get(key) not in (None, '') else None
        product = db.execute('SELECT * FROM erp_products_v2 WHERE id=? AND active=1', (line['product_id'],)).fetchone()
        if not product:
            raise ValueError('商品不存在或已停用')
        if not db.execute('SELECT 1 FROM erp_locations_v2 l JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id WHERE l.id=? AND l.warehouse_id=? AND l.active=1 AND w.active=1', (line['location_id'], line['warehouse_id'])).fetchone():
            raise ValueError('仓库或仓位无效')
        if kind == '生产领料' and (line['warehouse_id'] != task['warehouse_id'] or not db.execute('SELECT 1 FROM erp_reservations_v2 WHERE task_id=? AND material_id=?', (task_id, line['product_id'])).fetchone()):
            raise ValueError('领料商品或仓库与生产任务不符')
        if kind == '完工入库' and line['product_id'] != task['product_id']:
            raise ValueError('完工商品与生产任务不符')
        if kind == '销售出库':
            source = db.execute('SELECT l.product_code,o.status,o.deleted FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE l.id=?', (line['sales_line_id'],)).fetchone()
            if not source or source['deleted'] or source['status'] != '已审核' or source['product_code'].casefold() != product['code'].casefold():
                raise ValueError('销售出库须关联已审核销售订单的对应商品明细')
        elif line['sales_line_id'] is not None:
            raise ValueError('该单据不允许关联销售明细')
        if kind == '采购入库':
            source = db.execute('SELECT l.product_id,l.planned_warehouse_id,o.status FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE l.id=?', (line['purchase_line_id'],)).fetchone()
            if not source or source['status'] != '已审核' or source['product_id'] != line['product_id']:
                raise ValueError('采购入库须关联已审核采购订单的对应商品明细')
            if source['planned_warehouse_id'] is not None and source['planned_warehouse_id'] != line['warehouse_id']:
                raise ValueError('采购入库仓库与生产缺料采购的目标仓库不符')
        elif line['purchase_line_id'] is not None:
            raise ValueError('该单据不允许关联采购明细')
        line['quantity'] = str(quantity(line['quantity'], positive=True))
        result.append(line)
    return result


def check_source_capacity(db, kind, task_id, lines):
    """Only current approved lines consume order/task capacity; drafts do not."""
    if kind in {'销售出库', '采购入库'}:
        column, table = ('sales_line_id', 'sales_order_lines_v2') if kind == '销售出库' else ('purchase_line_id', 'erp_purchase_lines_v2')
        totals = defaultdict(Decimal)
        for line in lines:
            totals[line[column]] += Decimal(line['quantity'])
        for source_id, amount in totals.items():
            source = db.execute(f'SELECT quantity FROM {table} WHERE id=?', (source_id,)).fetchone()
            previous = sum((Decimal(r[0]) for r in db.execute(f"SELECT l.quantity FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id WHERE l.{column}=? AND l.retired=0 AND d.status='已审核'", (source_id,))), Decimal(0))
            if not source or previous + amount > Decimal(source['quantity']):
                raise ValueError('累计出入库数量超过来源订单数量')
    elif kind == '完工入库':
        task = db.execute('SELECT quantity FROM erp_production_tasks_v2 WHERE id=?', (task_id,)).fetchone()
        previous = sum((Decimal(r[0]) for r in db.execute("SELECT l.quantity FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id WHERE d.task_id=? AND d.kind='完工入库' AND d.status='已审核' AND l.retired=0", (task_id,))), Decimal(0))
        if previous + sum((Decimal(l['quantity']) for l in lines), Decimal(0)) > Decimal(task['quantity']):
            raise ValueError('完工入库数量超过生产任务数量')
    elif kind == '生产领料':
        totals = defaultdict(Decimal)
        for line in lines:
            totals[line['product_id']] += Decimal(line['quantity'])
        for product_id, amount in totals.items():
            reservation = db.execute('SELECT required,issued FROM erp_reservations_v2 WHERE task_id=? AND material_id=?', (task_id, product_id)).fetchone()
            if not reservation or Decimal(reservation['issued']) + amount > Decimal(reservation['required']):
                raise ValueError('领料数量超出任务需求或已领数量')
