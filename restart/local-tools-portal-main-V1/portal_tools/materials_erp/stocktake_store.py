"""Stocktake snapshots and reversible, transactional stock adjustments."""
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .inventory_store import initialize as initialize_inventory, quantity, _require_text, _stock, _log
from .sales_store import connect
from .document_people import initialize_schema, resolve_people, save_people, inventory_people_fields

PEOPLE_FIELDS = inventory_people_fields("物料清点")


def initialize(path: Path):
    initialize_inventory(path)
    with connect(path) as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS erp_stocktakes_v2 (
          id INTEGER PRIMARY KEY, doc_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
          status TEXT NOT NULL DEFAULT '未审核', created_by INTEGER NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS erp_stocktake_lines_v2 (
          id INTEGER PRIMARY KEY, stocktake_id INTEGER NOT NULL REFERENCES erp_stocktakes_v2(id),
          product_id INTEGER NOT NULL REFERENCES erp_products_v2(id),
          warehouse_id INTEGER NOT NULL REFERENCES erp_warehouses_v2(id),
          location_id INTEGER NOT NULL REFERENCES erp_locations_v2(id),
          snapshot TEXT NOT NULL, counted TEXT NOT NULL,
          UNIQUE(stocktake_id,product_id,warehouse_id,location_id)
        );
        CREATE TABLE IF NOT EXISTS erp_stocktake_docs_v2 (
          stocktake_id INTEGER NOT NULL REFERENCES erp_stocktakes_v2(id),
          doc_id INTEGER NOT NULL UNIQUE REFERENCES erp_inventory_docs_v2(id),
          PRIMARY KEY(stocktake_id,doc_id)
        );
        ''')
        if 'revision' not in {row['name'] for row in db.execute('PRAGMA table_info(erp_stocktakes_v2)')}:
            db.execute('ALTER TABLE erp_stocktakes_v2 ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
        initialize_schema(db, table='erp_stocktakes_v2')


def _validated_lines(db, lines, previous=None):
    if not lines or len(lines) > 500:
        raise ValueError('盘点单需要 1 至 500 条明细')
    previous = previous or {}
    seen, result = set(), []
    for line in lines:
        product, warehouse, location = key = tuple(int(line[k]) for k in ('product_id', 'warehouse_id', 'location_id'))
        if key in seen:
            raise ValueError('盘点明细中商品和仓位重复')
        seen.add(key)
        if not db.execute('SELECT 1 FROM erp_products_v2 WHERE id=? AND active=1', (product,)).fetchone():
            raise ValueError('商品不存在或已停用')
        if not db.execute('SELECT 1 FROM erp_locations_v2 l JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id WHERE l.id=? AND l.warehouse_id=? AND l.active=1 AND w.active=1', (location, warehouse)).fetchone():
            raise ValueError('仓库或仓位无效')
        snapshot = previous[key] if key in previous else str(_stock(db, *key))
        result.append((*key, snapshot, str(quantity(line['counted']))))
    return result


def _draft(db, identifier, revision, status='未审核'):
    doc = db.execute('SELECT * FROM erp_stocktakes_v2 WHERE id=?', (identifier,)).fetchone()
    if not doc or doc['status'] != status:
        raise ValueError('盘点单状态不允许此操作')
    if doc['revision'] != revision:
        raise ValueError('盘点单已变化，请刷新后重试')
    return doc


def update_stocktake(path, identifier, *, doc_no, lines, expected_revision, actor_id, people=None):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        current = _draft(db, identifier, expected_revision)
        resolved = resolve_people(db, people or {}, current=current, fields=PEOPLE_FIELDS)
        previous = {(r['product_id'], r['warehouse_id'], r['location_id']): r['snapshot'] for r in db.execute('SELECT * FROM erp_stocktake_lines_v2 WHERE stocktake_id=?', (identifier,))}
        values = _validated_lines(db, lines, previous)
        db.execute('UPDATE erp_stocktakes_v2 SET doc_no=?,revision=revision+1 WHERE id=?', (_require_text(doc_no, '盘点单号'), identifier))
        db.execute('DELETE FROM erp_stocktake_lines_v2 WHERE stocktake_id=?', (identifier,))
        db.executemany('INSERT INTO erp_stocktake_lines_v2(stocktake_id,product_id,warehouse_id,location_id,snapshot,counted) VALUES(?,?,?,?,?,?)', [(identifier, *line) for line in values])
        save_people(db, identifier, resolved, table='erp_stocktakes_v2')
        _log(db, 'stocktake', identifier, '修改盘点信息及明细（保留原账面数）', actor_id)


def change_stocktake_draft(path, identifier, *, action, expected_revision, reason, actor_id):
    if action not in {'删除', '恢复', '重新取账面数'}:
        raise ValueError('盘点操作无效')
    reason = _require_text(reason, '操作原因')
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        _draft(db, identifier, expected_revision, '已删除' if action == '恢复' else '未审核')
        if action == '重新取账面数':
            for line in db.execute('SELECT * FROM erp_stocktake_lines_v2 WHERE stocktake_id=?', (identifier,)).fetchall():
                current = _stock(db, line['product_id'], line['warehouse_id'], line['location_id'])
                db.execute('UPDATE erp_stocktake_lines_v2 SET snapshot=? WHERE id=?', (str(current), line['id']))
        db.execute('UPDATE erp_stocktakes_v2 SET status=?,revision=revision+1 WHERE id=?', ('已删除' if action == '删除' else '未审核', identifier))
        _log(db, 'stocktake', identifier, action + '：' + reason, actor_id)


def create_stocktake(path: Path, *, doc_no: str, lines: list[dict], actor_id: int, people=None) -> int:
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        resolved = resolve_people(db, people or {}, fields=PEOPLE_FIELDS)
        values = _validated_lines(db, lines)
        doc = db.execute('INSERT INTO erp_stocktakes_v2(doc_no,created_by) VALUES(?,?)', (_require_text(doc_no, '盘点单号'), actor_id))
        db.executemany('INSERT INTO erp_stocktake_lines_v2(stocktake_id,product_id,warehouse_id,location_id,snapshot,counted) VALUES(?,?,?,?,?,?)', [(doc.lastrowid, *line) for line in values])
        save_people(db, doc.lastrowid, resolved, table='erp_stocktakes_v2')
        _log(db, 'stocktake', doc.lastrowid, '新增', actor_id)
        return doc.lastrowid


def set_stocktake_approval(path: Path, stocktake_id: int, *, approve: bool, actor_id: int, expected_revision=None):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        doc = db.execute('SELECT * FROM erp_stocktakes_v2 WHERE id=?', (stocktake_id,)).fetchone()
        if not doc or doc['status'] != ('未审核' if approve else '已审核'):
            raise ValueError('盘点单不存在或状态不允许操作')
        if expected_revision is not None and doc['revision'] != expected_revision:
            raise ValueError('盘点单已变化，请刷新后重试')
        lines = db.execute('SELECT * FROM erp_stocktake_lines_v2 WHERE stocktake_id=?', (stocktake_id,)).fetchall()
        if approve:
            _validated_lines(db, [dict(line) for line in lines])
            for line in lines:
                if _stock(db, line['product_id'], line['warehouse_id'], line['location_id']) != Decimal(line['snapshot']):
                    raise ValueError('盘点后的库存已变化，请重新盘点')
            by_direction = defaultdict(list)
            for line in lines:
                delta = Decimal(line['counted']) - Decimal(line['snapshot'])
                if delta:
                    by_direction['其他入库' if delta > 0 else '其他出库'].append((line, delta))
            for kind, adjustment in by_direction.items():
                inventory = db.execute("INSERT INTO erp_inventory_docs_v2(doc_no,kind,status,created_by,approved_by) VALUES(?,?,'已审核',?,?)", ('盘点-' + uuid4().hex, kind, actor_id, actor_id))
                # Carry the saved count participants into this adjustment, not the approver.
                save_people(db, inventory.lastrowid, {key: doc[key] for key in ('department_id', 'department_json', 'employee_id', 'employee_json')}, table='erp_inventory_docs_v2')
                db.execute('INSERT INTO erp_stocktake_docs_v2(stocktake_id,doc_id) VALUES(?,?)', (stocktake_id, inventory.lastrowid))
                for line, delta in adjustment:
                    item = db.execute('INSERT INTO erp_inventory_lines_v2(doc_id,product_id,warehouse_id,location_id,quantity) VALUES(?,?,?,?,?)', (inventory.lastrowid, line['product_id'], line['warehouse_id'], line['location_id'], str(abs(delta))))
                    db.execute('INSERT INTO erp_stock_movements_v2(doc_id,line_id,product_id,warehouse_id,location_id,delta,actor_id) VALUES(?,?,?,?,?,?,?)', (inventory.lastrowid, item.lastrowid, line['product_id'], line['warehouse_id'], line['location_id'], str(delta), actor_id))
        else:
            from .master_store import require_active_stock_masters
            require_active_stock_masters(db, lines)
            adjustments = db.execute("SELECT d.id AS doc_id,l.* FROM erp_stocktake_docs_v2 s JOIN erp_inventory_docs_v2 d ON d.id=s.doc_id JOIN erp_inventory_lines_v2 l ON l.doc_id=d.id WHERE s.stocktake_id=? AND d.status='已审核'", (stocktake_id,)).fetchall()
            for line in adjustments:
                original = db.execute('SELECT delta FROM erp_stock_movements_v2 WHERE line_id=? ORDER BY id LIMIT 1', (line['id'],)).fetchone()
                delta = -Decimal(original['delta'])
                if _stock(db, line['product_id'], line['warehouse_id'], line['location_id']) + delta < 0:
                    raise ValueError('即时库存不足，无法反审核盘点')
                db.execute('INSERT INTO erp_stock_movements_v2(doc_id,line_id,product_id,warehouse_id,location_id,delta,actor_id) VALUES(?,?,?,?,?,?,?)', (line['doc_id'], line['id'], line['product_id'], line['warehouse_id'], line['location_id'], str(delta), actor_id))
                db.execute("UPDATE erp_inventory_docs_v2 SET status='未审核',approved_by=NULL WHERE id=?", (line['doc_id'],))
        db.execute('UPDATE erp_stocktakes_v2 SET status=?,revision=revision+1 WHERE id=?', ('已审核' if approve else '未审核', stocktake_id))
        _log(db, 'stocktake', stocktake_id, '审核' if approve else '反审核', actor_id)
