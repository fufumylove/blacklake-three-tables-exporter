"""Versioned inventory editing and recoverable deletion without rewriting movements."""
import json
from collections import defaultdict
from decimal import Decimal

from .inventory_store import initialize, _require_text, _log
from .inventory_validation import validated_lines, check_source_capacity
from .sales_store import connect


def source_snapshot(db, line):
    result = {}
    for column, table, orders in [('sales_line_id', 'sales_order_lines_v2', 'sales_orders_v2'),
                                  ('purchase_line_id', 'erp_purchase_lines_v2', 'erp_purchase_orders_v2')]:
        if line[column] is not None:
            source = db.execute(f'SELECT l.*,o.order_no FROM {table} l JOIN {orders} o ON o.id=l.order_id WHERE l.id=?', (line[column],)).fetchone()
            result[column] = dict(source) if source else None
    return result


def task_snapshot(db, task_id):
    if task_id is None:
        return None
    task = db.execute('SELECT id,task_no,sales_line_id,bom_id,warehouse_id,quantity FROM erp_production_tasks_v2 WHERE id=?', (task_id,)).fetchone()
    return dict(task) if task else None


def archive(db, doc, action, actor_id, reason=''):
    lines = [dict(r) for r in db.execute('SELECT l.*,p.code,p.name,p.unit,w.name AS warehouse_name,loc.name AS location_name FROM erp_inventory_lines_v2 l JOIN erp_products_v2 p ON p.id=l.product_id JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id JOIN erp_locations_v2 loc ON loc.id=l.location_id WHERE l.doc_id=? AND l.retired=0 ORDER BY l.id', (doc['id'],))]
    for line in lines:
        line['sources'] = source_snapshot(db, line)
    snapshot = {'doc': dict(doc), 'lines': lines, 'task': task_snapshot(db, doc['task_id']), 'reason': reason}
    db.execute('INSERT INTO erp_inventory_history_v2(doc_id,action,snapshot_json,actor_id) VALUES(?,?,?,?)',
               (doc['id'], action, json.dumps(snapshot, ensure_ascii=False), actor_id))
    return snapshot


def _draft(db, doc_id, expected_revision, status='未审核'):
    doc = db.execute('SELECT * FROM erp_inventory_docs_v2 WHERE id=?', (doc_id,)).fetchone()
    if not doc or doc['status'] != status:
        raise ValueError('仅未审核库存单可修改或删除；恢复须选择回收站中的单据')
    if doc['revision'] != expected_revision:
        raise ValueError('库存单据已变化，请刷新后重试')
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_stocktake_docs_v2'").fetchone() and db.execute('SELECT 1 FROM erp_stocktake_docs_v2 WHERE doc_id=?', (doc_id,)).fetchone():
        raise ValueError('盘点调整单须通过盘点单处理')
    return doc


def update_inventory_doc(path, doc_id, *, doc_no, task_id, lines, expected_revision, actor_id, people=None):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        doc = _draft(db, doc_id, expected_revision)
        from .document_people import resolve_people, save_people, inventory_people_fields
        resolved_people = resolve_people(db, people or {}, current=doc, fields=inventory_people_fields(doc['kind']))
        cleaned = validated_lines(db, doc['kind'], task_id, lines)
        check_source_capacity(db, doc['kind'], task_id, cleaned)
        archive(db, doc, '修改前', actor_id)
        # Old rows remain as the targets of immutable movement entries. Source IDs
        # live in the archive, so retired rows cannot block later upstream editing.
        db.execute('UPDATE erp_inventory_lines_v2 SET retired=1,sales_line_id=NULL,purchase_line_id=NULL WHERE doc_id=? AND retired=0', (doc_id,))
        for line in cleaned:
            db.execute('INSERT INTO erp_inventory_lines_v2(doc_id,product_id,warehouse_id,location_id,quantity,sales_line_id,purchase_line_id) VALUES(?,?,?,?,?,?,?)',
                       (doc_id, *[line[key] for key in ('product_id','warehouse_id','location_id','quantity','sales_line_id','purchase_line_id')]))
        db.execute('UPDATE erp_inventory_docs_v2 SET doc_no=?,task_id=?,revision=revision+1 WHERE id=?', (_require_text(doc_no, '单据编号'), task_id, doc_id))
        save_people(db, doc_id, resolved_people, table='erp_inventory_docs_v2')
        _log(db, 'inventory', doc_id, '修改商品、仓位、来源及经办信息', actor_id)


def change_inventory_draft(path, doc_id, *, action, expected_revision, reason, actor_id):
    initialize(path)
    reason = _require_text(reason, '操作原因')
    if action not in {'删除', '恢复'}:
        raise ValueError('库存单据操作无效')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        doc = _draft(db, doc_id, expected_revision, '已删除' if action == '恢复' else '未审核')
        if action == '删除':
            net = defaultdict(Decimal)
            for movement in db.execute('SELECT product_id,warehouse_id,location_id,delta FROM erp_stock_movements_v2 WHERE doc_id=?', (doc_id,)):
                net[tuple(movement[:3])] += Decimal(movement['delta'])
            if any(net.values()):
                raise ValueError('库存流水尚未冲回，不能删除该单据')
            archive(db, doc, '删除前', actor_id, reason)
            db.execute('UPDATE erp_inventory_lines_v2 SET sales_line_id=NULL,purchase_line_id=NULL WHERE doc_id=? AND retired=0', (doc_id,))
            db.execute("UPDATE erp_inventory_docs_v2 SET status='已删除',task_id=NULL,revision=revision+1 WHERE id=?", (doc_id,))
        else:
            record = db.execute("SELECT snapshot_json FROM erp_inventory_history_v2 WHERE doc_id=? AND action='删除前' ORDER BY id DESC LIMIT 1", (doc_id,)).fetchone()
            if not record:
                raise ValueError('缺少可恢复的原单据记录')
            snapshot = json.loads(record['snapshot_json'])
            task_id = snapshot['doc']['task_id']
            if task_snapshot(db, task_id) != snapshot['task']:
                raise ValueError('原生产任务已变化，请核对任务并重新制单')
            for line in snapshot['lines']:
                if source_snapshot(db, line) != line['sources']:
                    raise ValueError('原来源订单明细已变化，请核对来源并重新制单')
            lines = validated_lines(db, doc['kind'], task_id, snapshot['lines'])
            check_source_capacity(db, doc['kind'], task_id, lines)
            for line in lines:
                db.execute('UPDATE erp_inventory_lines_v2 SET sales_line_id=?,purchase_line_id=? WHERE id=? AND doc_id=? AND retired=0', (line['sales_line_id'], line['purchase_line_id'], line['id'], doc_id))
            db.execute("UPDATE erp_inventory_docs_v2 SET status='未审核',task_id=?,revision=revision+1 WHERE id=?", (task_id, doc_id))
            restored = db.execute('SELECT * FROM erp_inventory_docs_v2 WHERE id=?', (doc_id,)).fetchone()
            archive(db, restored, '恢复草稿', actor_id, reason)
        _log(db, 'inventory', doc_id, action + '：' + reason, actor_id)
