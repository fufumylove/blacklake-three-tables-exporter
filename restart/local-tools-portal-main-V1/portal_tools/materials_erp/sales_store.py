"""Isolated sales-order persistence for the rebuilt materials ERP."""
from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
import sqlite3
import json

from .purchase_currency import resolve_currency
from .document_people import resolve_people, save_people


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def initialize(path: Path) -> None:
    with connect(path) as db:
        from .basic_schema import initialize_schema
        initialize_schema(db)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS sales_orders_v2 (
                id INTEGER PRIMARY KEY,
                order_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
                order_on TEXT NOT NULL,
                customer_code TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                po_number TEXT NOT NULL,
                currency TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '未审核' CHECK(status IN ('未审核','已审核')),
                created_by INTEGER,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS sales_order_lines_v2 (
                id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL REFERENCES sales_orders_v2(id) ON DELETE CASCADE,
                line_no INTEGER NOT NULL,
                product_code TEXT NOT NULL,
                product_name TEXT NOT NULL,
                unit TEXT NOT NULL,
                quantity TEXT NOT NULL,
                tax_price TEXT NOT NULL,
                delivery_on TEXT NOT NULL,
                UNIQUE(order_id, line_no)
            );
            CREATE TABLE IF NOT EXISTS sales_import_audit_v2 (
                id INTEGER PRIMARY KEY,
                order_no TEXT NOT NULL,
                action TEXT NOT NULL,
                actor_id INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS sales_import_batches_v2 (
                token TEXT PRIMARY KEY, actor_id INTEGER NOT NULL,
                payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'preview',
                result TEXT, created_at INTEGER NOT NULL
            );
        """)
        columns = {r[1] for r in db.execute("PRAGMA table_info(sales_order_lines_v2)")}
        if "tax_rate" not in columns:
            db.execute("ALTER TABLE sales_order_lines_v2 ADD COLUMN tax_rate TEXT NOT NULL DEFAULT '0'")
        if "purchaser" not in columns:
            db.execute("ALTER TABLE sales_order_lines_v2 ADD COLUMN purchaser TEXT NOT NULL DEFAULT ''")
        order_columns = {r[1] for r in db.execute("PRAGMA table_info(sales_orders_v2)")}
        if "revision" not in order_columns:
            db.execute("ALTER TABLE sales_orders_v2 ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "deleted" not in order_columns:
            db.execute("ALTER TABLE sales_orders_v2 ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1))")

        if "currency_id" not in order_columns:
            db.execute("ALTER TABLE sales_orders_v2 ADD COLUMN currency_id INTEGER REFERENCES erp_basic_records_v2(id)")
        if "currency_json" not in order_columns:
            db.execute("ALTER TABLE sales_orders_v2 ADD COLUMN currency_json TEXT NOT NULL DEFAULT '{}'")
        from .document_people import initialize_schema as initialize_people
        initialize_people(db)


def import_orders(path: Path, parsed: dict, *, mode: str, actor_id: int | None, connection: sqlite3.Connection | None = None) -> dict:
    """Apply each complete contract atomically; invalid or audited contracts never change."""
    if mode not in {"新增", "覆盖新增"}:
        raise ValueError("导入模式无效")
    if connection is None:
        initialize(path)
    groups = defaultdict(list)
    for item in parsed["items"]:
        groups[item["order_no"].casefold()].append(item)
    failures = list(parsed.get("errors", []))
    if any(not str(e.get("order_no", "")).strip() for e in failures):
        return {"imported": [], "failures": failures + [{"row": "", "order_no": "", "reason": "存在无法归属合同的错误行，本次未导入"}]}
    invalid = {str(e.get("order_no", "")).casefold() for e in failures}
    imported = []
    with (connect(path) if connection is None else nullcontext(connection)) as db:
        if connection is None:
            db.execute("BEGIN IMMEDIATE")
        for key, lines in groups.items():
            first = lines[0]
            order_no = first["order_no"]
            reason = ""
            if key in invalid:
                reason = "该合同含有无效明细，整单未导入"
            elif any(any(line[field] != first[field] for field in ("order_on", "customer_code", "customer_name", "po_number", "currency", "notes")) for line in lines):
                reason = "同一合同的表头信息不一致"
            current = db.execute("SELECT * FROM sales_orders_v2 WHERE order_no = ?", (order_no,)).fetchone()
            if not reason and current and current['deleted']:
                reason = '订单在回收站中，请先恢复，再选择覆盖新增'
            elif not reason and current and current["status"] != "未审核":
                reason = "订单已审核，不允许覆盖"
            elif not reason and current and mode == "新增":
                reason = "订单已存在"
            if not reason and current:
                try:
                    resolve_currency(db, None, first['currency'], order=current)
                except ValueError as exc:
                    reason = str(exc)
            if reason:
                failures.append({"row": first["source_row"], "order_no": order_no, "reason": reason})
                continue
            if current:
                order_id = current["id"]
                db.execute("UPDATE sales_orders_v2 SET order_on=?, customer_code=?, customer_name=?, po_number=?, currency=?, notes=?, revision=revision+1, updated_at=CURRENT_TIMESTAMP WHERE id=?", (first["order_on"], first["customer_code"], first["customer_name"], first["po_number"], first["currency"], first["notes"], order_id))
                db.execute("DELETE FROM sales_order_lines_v2 WHERE order_id=?", (order_id,))
            else:
                cursor = db.execute("INSERT INTO sales_orders_v2 (order_no, order_on, customer_code, customer_name, po_number, currency, notes, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (order_no, first["order_on"], first["customer_code"], first["customer_name"], first["po_number"], first["currency"], first["notes"], actor_id))
                order_id = cursor.lastrowid
            db.executemany("INSERT INTO sales_order_lines_v2 (order_id, line_no, product_code, product_name, unit, quantity, tax_price, delivery_on, tax_rate, purchaser) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [(order_id, n, line["product_code"], line["product_name"], line["unit"], line["quantity"], line["tax_price"], line["delivery_on"], line.get("tax_rate", "0"), line.get("purchaser", "")) for n, line in enumerate(lines, 1)])
            db.execute("INSERT INTO sales_import_audit_v2 (order_no, action, actor_id) VALUES (?, ?, ?)", (order_no, "覆盖" if current else "新增", actor_id))
            imported.append(order_no)
    return {"imported": imported, "failures": failures}


def set_order_approval(path: Path, order_id: int, *, approve: bool, actor_id: int, expected_revision: int | None = None) -> None:
    initialize(path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM sales_orders_v2 WHERE id=?", (order_id,)).fetchone()
        if not current or current['deleted'] or current["status"] != ("未审核" if approve else "已审核"):
            raise ValueError("订单不存在或状态不允许操作")
        if expected_revision is not None and current['revision'] != expected_revision:
            raise ValueError('订单已变化，请刷新后重试')
        if not db.execute("SELECT 1 FROM sales_order_lines_v2 WHERE order_id=?", (order_id,)).fetchone():
            raise ValueError("订单没有商品明细")
        if not approve:
            tasks_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_production_tasks_v2'").fetchone()
            if tasks_table and db.execute("SELECT 1 FROM erp_production_tasks_v2 t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id WHERE l.order_id=? LIMIT 1", (order_id,)).fetchone():
                raise ValueError("订单已有生产任务，不能反审核")
            inventory_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_inventory_lines_v2'").fetchone()
            if inventory_table and db.execute("SELECT 1 FROM erp_inventory_lines_v2 i JOIN sales_order_lines_v2 l ON l.id=i.sales_line_id WHERE l.order_id=? LIMIT 1", (order_id,)).fetchone():
                raise ValueError("订单已有销售出库单，不能反审核")
        db.execute("UPDATE sales_orders_v2 SET status=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?", ("已审核" if approve else "未审核", order_id))
        db.execute("INSERT INTO sales_import_audit_v2(order_no,action,actor_id) VALUES(?,?,?)", (current["order_no"], "审核" if approve else "反审核", actor_id))


def create_sales_order(path: Path, *, header: dict, lines: list[dict], actor_id: int) -> int:
    """Create a complete manual contract with snapshots of active master products."""
    from .inventory_store import initialize as initialize_inventory, quantity, _require_text
    from .sales_import import _date
    initialize_inventory(path)
    if not lines or len(lines) > 500:
        raise ValueError('订单须有 1 至 500 条商品明细')
    fields = [_require_text(header.get(key), label) for key, label in (
        ('order_no', '销售合同'), ('customer_code', '客户编码'),
        ('customer_name', '客户名称'), ('currency', '币别'))]
    order_on = _date(header.get('order_on'))
    po_number, notes = (str(header.get(key) or '').strip() for key in ('po_number', 'notes'))
    if len(po_number) > 160 or len(notes) > 2000:
        raise ValueError('PO 或备注过长')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM sales_orders_v2 WHERE order_no=?', (fields[0],)).fetchone():
            raise ValueError('销售合同已存在，请返回列表查看或修改原单')
        currency_id, currency, snapshot = resolve_currency(db, header.get('currency_id'), fields[3])
        people = resolve_people(db, header)
        order_id = db.execute('INSERT INTO sales_orders_v2(order_no,order_on,customer_code,customer_name,po_number,currency,notes,created_by,currency_id,currency_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (fields[0], order_on, fields[1], fields[2], po_number, currency, notes, actor_id, currency_id, json.dumps(snapshot, ensure_ascii=False))).lastrowid
        save_people(db, order_id, people)
        for number, line in enumerate(lines, 1):
            product = db.execute('SELECT code,name,unit FROM erp_products_v2 WHERE id=? AND active=1', (int(line['product_id']),)).fetchone()
            if not product:
                raise ValueError(f'第 {number} 行商品不存在或已停用')
            rate = quantity(line.get('tax_rate', '0'))
            if rate > 100:
                raise ValueError(f'第 {number} 行税率不能超过 100%')
            db.execute('INSERT INTO sales_order_lines_v2(order_id,line_no,product_code,product_name,unit,quantity,tax_price,tax_rate,delivery_on) VALUES(?,?,?,?,?,?,?,?,?)',
                       (order_id, number, product['code'], product['name'], product['unit'],
                        str(quantity(line.get('quantity'), positive=True)), str(quantity(line.get('tax_price'))), str(rate), _date(line.get('delivery_on'))))
        db.execute('INSERT INTO sales_import_audit_v2(order_no,action,actor_id) VALUES(?,?,?)', (fields[0], '手工新增', actor_id))
        return order_id


def update_order_prices(path: Path, order_id: int, *, currency: str, lines: dict, actor_id: int, currency_id=None):
    """Update all prices atomically while the sales order is a draft."""
    from .inventory_store import quantity, _require_text
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute('SELECT * FROM sales_orders_v2 WHERE id=?', (order_id,)).fetchone()
        if not order or order['deleted'] or order['status'] != '未审核':
            raise ValueError('仅未审核订单可以修改')
        currency_id, currency, snapshot = resolve_currency(db, currency_id, currency, order=order)
        existing = {str(r['id']) for r in db.execute('SELECT id FROM sales_order_lines_v2 WHERE order_id=?', (order_id,))}
        if not existing or set(lines) != existing:
            raise ValueError('订单明细已变化，请刷新后重试')
        for line_id, values in lines.items():
            price = quantity(values['tax_price'])
            rate = quantity(values['tax_rate'])
            if rate > 100:
                raise ValueError('税率不能超过 100%')
            db.execute('UPDATE sales_order_lines_v2 SET tax_price=?,tax_rate=? WHERE id=? AND order_id=?', (str(price), str(rate), int(line_id), order_id))
        db.execute('UPDATE sales_orders_v2 SET currency=?,currency_id=?,currency_json=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?', (_require_text(currency, '币别'), currency_id, json.dumps(snapshot, ensure_ascii=False), order_id))
        db.execute('INSERT INTO sales_import_audit_v2(order_no,action,actor_id) VALUES(?,?,?)', (order['order_no'], '修改价格', actor_id))


def update_order_details(path: Path, order_id: int, *, header: dict, lines: list[dict], expected_ids: list[str], expected_revision: int, actor_id: int):
    """Update an entire draft without changing IDs of existing lines."""
    from .inventory_store import quantity, _require_text
    from .sales_import import _date
    initialize(path)
    if not lines or len(lines) > 5000:
        raise ValueError('订单须有 1 至 5000 条商品明细')
    order_on = _date(header.get('order_on'))
    customer_code = _require_text(header.get('customer_code'), '客户编码')
    customer_name = _require_text(header.get('customer_name'), '客户名称')
    currency = _require_text(header.get('currency'), '币别')
    po_number = str(header.get('po_number') or '').strip()
    notes = str(header.get('notes') or '').strip()
    if len(po_number) > 160 or len(notes) > 2000:
        raise ValueError('PO 或备注过长')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        order = db.execute('SELECT * FROM sales_orders_v2 WHERE id=?', (order_id,)).fetchone()
        if not order or order['deleted'] or order['status'] != '未审核':
            raise ValueError('仅未审核订单可以修改')
        currency_id, currency, snapshot = resolve_currency(db, header.get('currency_id'), currency, order=order)
        if order['revision'] != expected_revision:
            raise ValueError('订单已变化，请刷新后重试')
        people = resolve_people(db, header, current=order)
        cleaned = []
        for number, line in enumerate(lines, 1):
            product_values = {field: str(line.get(field) or '').strip() for field in ('product_code', 'product_name', 'unit')}
            product_id = str(line.get('product_id') or '').strip()
            if product_id:
                if not product_id.isascii() or not product_id.isdecimal() or len(product_id) > 18:
                    raise ValueError(f'第 {number} 行商品选择无效，请重新选择')
                product = (db.execute('SELECT code,name,unit FROM erp_products_v2 WHERE id=? AND active=1', (int(product_id),)).fetchone()
                           if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_products_v2'").fetchone() else None)
                if not product:
                    raise ValueError(f'第 {number} 行商品不存在或已停用，请重新选择')
                for field, source in [('product_code', 'code'), ('product_name', 'name'), ('unit', 'unit')]:
                    if product_values[field] and product_values[field] != product[source]:
                        raise ValueError(f'第 {number} 行商品资料已变化或与选择不一致，请重新选择商品')
                    product_values[field] = product[source]
            rate = quantity(line.get('tax_rate'))
            if rate > 100:
                raise ValueError('税率不能超过 100%')
            cleaned.append((line.get('id'), _require_text(product_values['product_code'], '商品编码'),
                            _require_text(product_values['product_name'], '商品名称'), _require_text(product_values['unit'], '单位'),
                            str(quantity(line.get('quantity'), positive=True)), str(quantity(line.get('tax_price'))),
                            _date(line.get('delivery_on')), str(rate)))
        existing = {str(r['id']) for r in db.execute('SELECT id FROM sales_order_lines_v2 WHERE order_id=?', (order_id,))}
        submitted = [str(row[0]) for row in cleaned if row[0]]
        if len(expected_ids) != len(set(expected_ids)) or set(expected_ids) != existing or len(submitted) != len(set(submitted)) or not set(submitted).issubset(existing):
            raise ValueError('订单明细已变化，请刷新后重试')
        # Linked source lines must not be changed or removed, even if a legacy
        # ledger contains an unexpected draft downstream reference.
        for table, column in [('erp_production_tasks_v2', 'sales_line_id'), ('erp_inventory_lines_v2', 'sales_line_id')]:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() and db.execute(f'SELECT 1 FROM {table} t JOIN sales_order_lines_v2 l ON l.id=t.{column} WHERE l.order_id=? LIMIT 1', (order_id,)).fetchone():
                raise ValueError('订单存在下游单据，不能修改')
        removed = existing - set(submitted)
        for line_id in removed:
            db.execute('DELETE FROM sales_order_lines_v2 WHERE id=? AND order_id=?', (line_id, order_id))
        # Move existing line numbers out of the way before reordering.
        db.execute('UPDATE sales_order_lines_v2 SET line_no=-line_no WHERE order_id=?', (order_id,))
        for number, (line_id, *values) in enumerate(cleaned, 1):
            if line_id:
                db.execute('UPDATE sales_order_lines_v2 SET line_no=?,product_code=?,product_name=?,unit=?,quantity=?,tax_price=?,delivery_on=?,tax_rate=? WHERE id=? AND order_id=?', (number, *values, line_id, order_id))
            else:
                db.execute('INSERT INTO sales_order_lines_v2(order_id,line_no,product_code,product_name,unit,quantity,tax_price,delivery_on,tax_rate) VALUES(?,?,?,?,?,?,?,?,?)', (order_id, number, *values))
        db.execute('UPDATE sales_orders_v2 SET order_on=?,customer_code=?,customer_name=?,po_number=?,currency=?,notes=?,currency_id=?,currency_json=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?', (order_on, customer_code, customer_name, po_number, currency, notes, currency_id, json.dumps(snapshot, ensure_ascii=False), order_id))
        db.execute('INSERT INTO sales_import_audit_v2(order_no,action,actor_id) VALUES(?,?,?)', (order['order_no'], '修改订单', actor_id))
        save_people(db, order_id, people)
