"""Recoverable deletion of unlinked sales drafts without recycling source IDs."""
from .sales_store import initialize, connect


def set_draft_deleted(path, order_id, *, deleted, expected_revision, actor_id):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute('SELECT * FROM sales_orders_v2 WHERE id=?', (order_id,)).fetchone()
        if not order or order['status'] != '未审核' or bool(order['deleted']) == deleted:
            raise ValueError('仅未审核销售订单可以删除或恢复，请刷新后确认状态')
        if order['revision'] != expected_revision:
            raise ValueError('订单已变化，请刷新后重试')
        for table in ('erp_production_tasks_v2','erp_inventory_lines_v2'):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() and db.execute(f'SELECT 1 FROM {table} t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id WHERE l.order_id=? LIMIT 1', (order_id,)).fetchone():
                raise ValueError('订单存在下游单据，不能删除或恢复')
        db.execute('UPDATE sales_orders_v2 SET deleted=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?', (int(deleted), order_id))
        db.execute('INSERT INTO sales_import_audit_v2(order_no,action,actor_id) VALUES(?,?,?)',
                   (order['order_no'], '移入回收站' if deleted else '恢复草稿', actor_id))
