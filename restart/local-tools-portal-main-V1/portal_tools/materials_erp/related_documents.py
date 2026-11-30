"""Read-only document links, scoped to source rows and destination view access."""
from decimal import Decimal

from .purchase_contract import decode


def related_documents(db, source, identifier, can_view, *, available_endpoints=None):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    records = {}

    def collect(rows, endpoint, key, kind, basis):
        if available_endpoints is not None and endpoint not in available_endpoints:
            return
        for row in rows:
            record_key = (endpoint, row['id'])
            if record_key not in records:
                records[record_key] = dict(id=row['id'], number=row['number'], status=row['status'],
                    kind=row['kind'] if 'kind' in row.keys() else kind, basis=basis,
                    endpoint=endpoint, params={key: row['id']}, quantities={})
            unit = row['unit']
            if 'snapshot_json' in row.keys():
                unit = decode(row['snapshot_json']).get('unit', unit)
            totals = records[record_key]['quantities']
            totals[unit] = totals.get(unit, Decimal(0)) + Decimal(row['quantity'])

    if source in ('sales', 'purchase') and can_view('inventory') and 'erp_inventory_lines_v2' in tables:
        source_table, source_key = ('sales_order_lines_v2', 'sales_line_id') if source == 'sales' else ('erp_purchase_lines_v2', 'purchase_line_id')
        rows = db.execute(f"""SELECT d.id,d.doc_no AS number,d.status,d.kind,l.quantity,p.unit
            FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id
            JOIN {source_table} s ON s.id=l.{source_key}
            JOIN erp_products_v2 p ON p.id=l.product_id
            WHERE s.order_id=? AND l.retired=0 AND d.status!='已删除' ORDER BY d.id,l.id""", (identifier,))
        collect(rows, 'materials_erp_v2_inventory_detail', 'doc_id', '', '本订单出入库')

    if source == 'sales' and can_view('production') and 'erp_production_tasks_v2' in tables:
        rows = db.execute("""SELECT t.id,t.task_no AS number,t.status,t.quantity,l.unit
            FROM erp_production_tasks_v2 t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id
            WHERE l.order_id=? AND t.status!='已删除' ORDER BY t.id""", (identifier,))
        collect(rows, 'materials_erp_v2_task_detail', 'task_id', '生产任务', '安排生产')

    if source == 'purchase' and can_view('production') and 'erp_production_tasks_v2' in tables:
        rows = db.execute("""SELECT t.id,t.task_no AS number,t.status,l.quantity,p.unit,l.snapshot_json
            FROM erp_purchase_lines_v2 l JOIN erp_production_tasks_v2 t ON t.id=l.production_task_id
            JOIN erp_products_v2 p ON p.id=l.product_id
            WHERE l.order_id=? AND t.status!='已删除' ORDER BY t.id,l.id""", (identifier,))
        collect(rows, 'materials_erp_v2_task_detail', 'task_id', '来源生产任务', '本订单采购物料')

    if source == 'task':
        if can_view('sales'):
            rows = db.execute("""SELECT o.id,o.order_no AS number,o.status,t.quantity,l.unit
                FROM erp_production_tasks_v2 t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id
                JOIN sales_orders_v2 o ON o.id=l.order_id WHERE t.id=? AND o.deleted=0""", (identifier,))
            collect(rows, 'materials_erp_sales_detail', 'order_id', '来源销售订单', '本任务成品')
        if can_view('purchase'):
            rows = db.execute("""SELECT o.id,o.order_no AS number,o.status,l.quantity,p.unit,l.snapshot_json
                FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id
                JOIN erp_products_v2 p ON p.id=l.product_id
                WHERE l.production_task_id=? AND o.status!='已删除' ORDER BY o.id,l.id""", (identifier,))
            collect(rows, 'materials_erp_v2_purchase_detail', 'order_id', '采购订单', '本任务采购物料')

    for record in records.values():
        record['quantities'] = [(unit or '未填单位', format(value, 'f')) for unit, value in record['quantities'].items()]
    return list(records.values())
