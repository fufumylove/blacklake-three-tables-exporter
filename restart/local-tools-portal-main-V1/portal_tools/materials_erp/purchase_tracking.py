"""Read-only purchase fulfilment from saved lines and approved receipts."""
from decimal import Decimal

from .purchase_contract import decode


def purchase_tracking(db, order, *, can_view_inventory):
    if not order:
        return {}
    order_id = order['id']
    rows = []
    for line in db.execute('''SELECT l.*,p.code,p.name,p.unit FROM erp_purchase_lines_v2 l
            JOIN erp_products_v2 p ON p.id=l.product_id WHERE l.order_id=? ORDER BY l.id''', (order_id,)):
        line = dict(line)
        snapshot = decode(line['snapshot_json'])
        rows.append(dict(id=line['id'], code=snapshot.get('code', line['code']),
                         name=snapshot.get('name', line['name']), unit=snapshot.get('unit', line['unit']),
                         ordered=Decimal(line['quantity']), received=Decimal(0), pending=Decimal(0)))
    by_id = {row['id']: row for row in rows}
    if can_view_inventory:
        for receipt in db.execute('''SELECT l.purchase_line_id,l.quantity,d.status
                FROM erp_inventory_lines_v2 l JOIN erp_inventory_docs_v2 d ON d.id=l.doc_id
                JOIN erp_purchase_lines_v2 p ON p.id=l.purchase_line_id
                WHERE p.order_id=? AND l.retired=0 AND d.kind='采购入库'
                AND d.status IN ('未审核','已审核')''', (order_id,)):
            row = by_id[receipt['purchase_line_id']]
            row['received' if receipt['status'] == '已审核' else 'pending'] += Decimal(receipt['quantity'])
    for row in rows:
        row['remaining'] = max(Decimal(0), row['ordered'] - row['received'])
    receipt_status = '无库存查看权限'
    if can_view_inventory:
        receipt_status = ('全部入库' if rows and all(r['remaining'] == 0 for r in rows)
                          else '部分入库' if any(r['received'] > 0 for r in rows)
                          else '待审核入库' if any(r['pending'] > 0 for r in rows) else '未入库')
    # Deleted or edited receipts retain their original source links in history snapshots.
    events = [dict(e) for e in db.execute('''SELECT id,action,actor_id,created_at,? AS number
                FROM erp_operation_log_v2 WHERE entity='purchase' AND entity_id=?''', (order['order_no'], order_id))]
    if can_view_inventory:
        events.extend(dict(e) for e in db.execute('''SELECT log.id,log.action,log.actor_id,log.created_at,d.doc_no AS number
                FROM erp_operation_log_v2 log JOIN erp_inventory_docs_v2 d ON d.id=log.entity_id
                WHERE log.entity='inventory' AND d.id IN (
                    SELECT l.doc_id FROM erp_inventory_lines_v2 l
                    JOIN erp_purchase_lines_v2 p ON p.id=l.purchase_line_id WHERE p.order_id=?
                    UNION
                    SELECT h.doc_id FROM erp_inventory_history_v2 h,
                        json_each(h.snapshot_json, '$.lines') AS line
                    WHERE json_extract(line.value, '$.sources.purchase_line_id.order_id')=?)''',
                    (order_id, order_id)))
    events.sort(key=lambda e: (e['created_at'], e['id']), reverse=True)
    return dict(lines=rows, receipt_status=receipt_status, events=events, can_view_inventory=can_view_inventory)
