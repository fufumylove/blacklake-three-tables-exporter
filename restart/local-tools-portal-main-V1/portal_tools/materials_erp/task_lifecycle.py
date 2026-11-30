"""Atomic retirement/restoration of production tasks and their reservations."""
from decimal import Decimal
from .sales_store import connect
from .inventory_store import initialize, _log, _require_text

ACTIVE_TASK_SQL = "status IN ('未审核','已审核')"


def validate_activation(db, task):
    source = db.execute('SELECT l.quantity,l.product_code,o.status,o.deleted FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE l.id=?', (task['sales_line_id'],)).fetchone()
    bom = db.execute('SELECT b.status,p.code,p.active FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE b.id=?', (task['bom_id'],)).fetchone()
    if not source or source['status'] != '已审核' or source['deleted'] or not bom or bom['status'] != '已审核' or not bom['active'] or source['product_code'].casefold() != bom['code'].casefold():
        raise ValueError('销售订单及对应 BOM 必须有效且已审核')
    if not db.execute('SELECT 1 FROM erp_warehouses_v2 WHERE id=? AND active=1', (task['warehouse_id'],)).fetchone():
        raise ValueError('领料仓库不存在或已停用')
    requirements = db.execute('SELECT r.required,p.active FROM erp_reservations_v2 r JOIN erp_products_v2 p ON p.id=r.material_id WHERE r.task_id=?', (task['id'],)).fetchall()
    if not requirements or any(not r['active'] or Decimal(r['required']) <= 0 for r in requirements):
        raise ValueError('任务用料无效或存在已停用物料')
    planned = sum((Decimal(r[0]) for r in db.execute("SELECT quantity FROM erp_production_tasks_v2 WHERE sales_line_id=? AND id!=? AND " + ACTIVE_TASK_SQL, (task['sales_line_id'],task['id']))), Decimal(0))
    if planned + Decimal(task['quantity']) > Decimal(source['quantity']):
        raise ValueError('恢复或审核后的生产任务数量超过销售订单数量')


def change_task_state(path, task_id, *, action, expected_revision, reason, actor_id):
    transitions = {'取消': ('已取消', {'未审核','已审核'}), '删除': ('已删除', {'未审核','已取消'}), '恢复': ('未审核', {'已取消','已删除'})}
    if action not in transitions:
        raise ValueError('任务操作无效')
    reason = _require_text(reason, '操作原因')
    if len(reason) > 300:
        raise ValueError('操作原因不能超过 300 字')
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        task = db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?',(task_id,)).fetchone()
        target, allowed = transitions[action]
        if not task or task['status'] not in allowed:
            raise ValueError('任务状态不允许此操作；已审核任务须先取消或反审核，才能删除')
        if task['revision'] != expected_revision:
            raise ValueError('生产任务已变化，请刷新后重试')
        if db.execute('SELECT 1 FROM erp_inventory_docs_v2 WHERE task_id=? LIMIT 1',(task_id,)).fetchone() or db.execute("SELECT 1 FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE l.production_task_id=? AND o.status!='已删除' LIMIT 1",(task_id,)).fetchone():
            raise ValueError('任务已有采购、领料或完工单据，不能取消、删除或恢复；请先处理关联单据')
        if action == '恢复':
            validate_activation(db, task)
        db.execute('UPDATE erp_production_tasks_v2 SET status=?,revision=revision+1 WHERE id=?',(target,task_id))
        # Stock is ledger-derived. Retiring a task releases reservations without inventing stock movements.
        _log(db, 'production', task_id, action + '任务：' + reason, actor_id)
