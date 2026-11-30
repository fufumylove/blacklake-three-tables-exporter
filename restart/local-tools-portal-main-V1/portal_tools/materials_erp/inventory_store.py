"""Transactional inventory and production foundations for the new ERP ledger.

Quantities are decimal strings: SQLite REAL must not decide stock availability.
All stock transitions use BEGIN IMMEDIATE to serialize competing approvals.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .sales_store import connect, initialize as initialize_sales


def quantity(value, *, positive=False):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or (result <= 0 if positive else result < 0):
            raise InvalidOperation
        if result.as_tuple().exponent < -6 or result > Decimal("999999999999"):
            raise InvalidOperation
        return result
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("数量必须是有效的非负数字，最多六位小数") from exc


def initialize(path: Path):
    initialize_sales(path)
    with connect(path) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS erp_products_v2 (
            id INTEGER PRIMARY KEY, code TEXT NOT NULL COLLATE NOCASE UNIQUE,
            name TEXT NOT NULL, unit TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS erp_warehouses_v2 (
            id INTEGER PRIMARY KEY, code TEXT NOT NULL COLLATE NOCASE UNIQUE,
            name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS erp_locations_v2 (
            id INTEGER PRIMARY KEY, warehouse_id INTEGER NOT NULL REFERENCES erp_warehouses_v2(id),
            code TEXT NOT NULL COLLATE NOCASE, name TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1, UNIQUE(warehouse_id, code)
        );
        CREATE TABLE IF NOT EXISTS erp_boms_v2 (
            id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES erp_products_v2(id),
            version TEXT NOT NULL, status TEXT NOT NULL DEFAULT '未审核',
            UNIQUE(product_id, version)
        );
        CREATE TABLE IF NOT EXISTS erp_bom_lines_v2 (
            id INTEGER PRIMARY KEY, bom_id INTEGER NOT NULL REFERENCES erp_boms_v2(id),
            material_id INTEGER NOT NULL REFERENCES erp_products_v2(id), usage TEXT NOT NULL,
            UNIQUE(bom_id, material_id)
        );
        CREATE TABLE IF NOT EXISTS erp_production_tasks_v2 (
            id INTEGER PRIMARY KEY, task_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
            sales_line_id INTEGER NOT NULL REFERENCES sales_order_lines_v2(id),
            bom_id INTEGER NOT NULL REFERENCES erp_boms_v2(id),
            warehouse_id INTEGER NOT NULL REFERENCES erp_warehouses_v2(id),
            quantity TEXT NOT NULL, status TEXT NOT NULL DEFAULT '未审核',
            created_by INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS erp_reservations_v2 (
            id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES erp_production_tasks_v2(id),
            material_id INTEGER NOT NULL REFERENCES erp_products_v2(id),
            warehouse_id INTEGER NOT NULL REFERENCES erp_warehouses_v2(id),
            required TEXT NOT NULL, issued TEXT NOT NULL DEFAULT '0',
            UNIQUE(task_id, material_id)
        );
        CREATE TABLE IF NOT EXISTS erp_purchase_plan_commits_v2 (
            nonce TEXT PRIMARY KEY, actor_id INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS erp_purchase_orders_v2 (
            id INTEGER PRIMARY KEY, order_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
            supplier TEXT NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL DEFAULT '未审核',
            created_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS erp_purchase_lines_v2 (
            id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES erp_purchase_orders_v2(id),
            product_id INTEGER NOT NULL REFERENCES erp_products_v2(id), quantity TEXT NOT NULL,
            tax_price TEXT NOT NULL, tax_rate TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS erp_inventory_docs_v2 (
            id INTEGER PRIMARY KEY, doc_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
            kind TEXT NOT NULL CHECK(kind IN ('采购入库','生产领料','完工入库','销售出库','其他入库','其他出库')),
            status TEXT NOT NULL DEFAULT '未审核', task_id INTEGER REFERENCES erp_production_tasks_v2(id),
            created_by INTEGER NOT NULL, approved_by INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS erp_inventory_lines_v2 (
            id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES erp_inventory_docs_v2(id),
            product_id INTEGER NOT NULL REFERENCES erp_products_v2(id),
            warehouse_id INTEGER NOT NULL REFERENCES erp_warehouses_v2(id),
            location_id INTEGER NOT NULL REFERENCES erp_locations_v2(id), quantity TEXT NOT NULL,
            sales_line_id INTEGER REFERENCES sales_order_lines_v2(id),
            purchase_line_id INTEGER REFERENCES erp_purchase_lines_v2(id)
        );
        CREATE TABLE IF NOT EXISTS erp_stock_movements_v2 (
            id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES erp_inventory_docs_v2(id),
            line_id INTEGER NOT NULL REFERENCES erp_inventory_lines_v2(id),
            product_id INTEGER NOT NULL REFERENCES erp_products_v2(id),
            warehouse_id INTEGER NOT NULL REFERENCES erp_warehouses_v2(id),
            location_id INTEGER NOT NULL REFERENCES erp_locations_v2(id), delta TEXT NOT NULL,
            actor_id INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS erp_operation_log_v2 (
            id INTEGER PRIMARY KEY, entity TEXT NOT NULL, entity_id INTEGER NOT NULL,
            action TEXT NOT NULL, actor_id INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """)
        from .master_store import initialize_schema as initialize_master_schema
        initialize_master_schema(db)
        from .purchase_contract import initialize_schema as initialize_contract_schema
        initialize_contract_schema(db)
        from .purchase_supplier import initialize_schema as initialize_supplier_schema
        initialize_supplier_schema(db)
        from .purchase_currency import initialize_schema as initialize_currency_schema
        initialize_currency_schema(db)
        from .purchase_payment_store import initialize_schema as initialize_payment_schema
        initialize_payment_schema(db)
        from .document_people import initialize_schema as initialize_people_schema
        initialize_people_schema(db, table='erp_purchase_orders_v2')
        initialize_people_schema(db, table='erp_inventory_docs_v2')
        initialize_people_schema(db, table='erp_production_tasks_v2')
        # Existing local v2 ledgers may have been created before source links existed.
        columns = {row[1] for row in db.execute("PRAGMA table_info(erp_inventory_lines_v2)")}
        if "retired" not in columns:
            db.execute("ALTER TABLE erp_inventory_lines_v2 ADD COLUMN retired INTEGER NOT NULL DEFAULT 0")
        db.execute("""CREATE TABLE IF NOT EXISTS erp_inventory_history_v2 (
            id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES erp_inventory_docs_v2(id),
            action TEXT NOT NULL, snapshot_json TEXT NOT NULL, actor_id INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        bom_columns = {row[1] for row in db.execute("PRAGMA table_info(erp_boms_v2)")}
        task_columns = {row[1] for row in db.execute("PRAGMA table_info(erp_production_tasks_v2)")}
        if "revision" not in task_columns:
            db.execute("ALTER TABLE erp_production_tasks_v2 ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        doc_columns = {row[1] for row in db.execute("PRAGMA table_info(erp_inventory_docs_v2)")}
        if "revision" not in doc_columns:
            db.execute("ALTER TABLE erp_inventory_docs_v2 ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "revision" not in bom_columns:
            db.execute("ALTER TABLE erp_boms_v2 ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        purchase_columns = {row[1] for row in db.execute("PRAGMA table_info(erp_purchase_lines_v2)")}
        purchase_order_columns = {row[1] for row in db.execute("PRAGMA table_info(erp_purchase_orders_v2)")}
        if "revision" not in purchase_order_columns:
            db.execute("ALTER TABLE erp_purchase_orders_v2 ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "production_task_id" not in purchase_columns:
            db.execute("ALTER TABLE erp_purchase_lines_v2 ADD COLUMN production_task_id INTEGER REFERENCES erp_production_tasks_v2(id)")
        if "planned_warehouse_id" not in purchase_columns:
            db.execute("ALTER TABLE erp_purchase_lines_v2 ADD COLUMN planned_warehouse_id INTEGER REFERENCES erp_warehouses_v2(id)")
        if "sales_line_id" not in columns:
            db.execute("ALTER TABLE erp_inventory_lines_v2 ADD COLUMN sales_line_id INTEGER REFERENCES sales_order_lines_v2(id)")
        if "purchase_line_id" not in columns:
            db.execute("ALTER TABLE erp_inventory_lines_v2 ADD COLUMN purchase_line_id INTEGER REFERENCES erp_purchase_lines_v2(id)")
        from .procurement_plan_store import initialize_schema as initialize_plan_schema
        initialize_plan_schema(db)


def _require_text(value, label):
    value = str(value or "").strip()
    if not value or len(value) > 160:
        raise ValueError(f"{label}不能为空且不能超过160字符")
    return value


def _log(db, entity, entity_id, action, actor_id):
    db.execute("INSERT INTO erp_operation_log_v2(entity,entity_id,action,actor_id) VALUES(?,?,?,?)", (entity, entity_id, action, actor_id))


def add_master(path: Path, kind: str, *, code: str, name: str, actor_id: int, unit: str = "", unit_id=None, warehouse_id: int | None = None, details: str = "", fields=None, image=None) -> int:
    initialize(path)
    name = _require_text(name, "名称")
    if kind != "product" or fields is None:
        code = _require_text(code, "编码")
    details = str(details or "").strip()
    if len(details) > 500:
        raise ValueError("备注不能超过500字符")
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if kind == "product":
            from .product_fields import validate, next_code
            structured = validate(db, {**fields, 'unit': unit, 'unit_id': unit_id}) if fields is not None else {}
            if structured:
                code = next_code(db, structured['category']) if structured['category'] != 'CP' else _require_text(code, '成品编码')
            from .product_unit import resolve_unit
            resolved = resolve_unit(db, unit_id, unit)
            cursor = db.execute("INSERT INTO erp_products_v2(code,name,unit,unit_id,unit_json) VALUES(?,?,?,?,?)", (code, name, resolved['unit'], resolved['unit_id'], resolved['unit_json']))
            if structured:
                db.execute(f"UPDATE erp_products_v2 SET {','.join(k+'=?' for k in structured)} WHERE id=?", [*structured.values(), cursor.lastrowid])
        elif kind == "warehouse":
            cursor = db.execute("INSERT INTO erp_warehouses_v2(code,name) VALUES(?,?)", (code, name))
        elif kind == "location":
            if not db.execute("SELECT 1 FROM erp_warehouses_v2 WHERE id=? AND active=1", (warehouse_id,)).fetchone():
                raise ValueError("仓库不存在或已停用")
            cursor = db.execute("INSERT INTO erp_locations_v2(warehouse_id,code,name) VALUES(?,?,?)", (warehouse_id, code, name))
        elif kind in {"supplier", "department", "employee", "currency", "unit"}:
            from .master_fields import validate_fields
            structured = validate_fields(db, kind, fields or {})
            keys = ['kind', 'code', 'name', 'details', *structured]
            cursor = db.execute(f"INSERT INTO erp_basic_records_v2({','.join(keys)}) VALUES({','.join('?' for _ in keys)})", [kind, code, name, details, *structured.values()])
        else:
            raise ValueError("不支持的基础资料类型")
        from .master_store import TABLES
        if kind in TABLES:
            db.execute(f"UPDATE {TABLES[kind]} SET details=? WHERE id=?", (details, cursor.lastrowid))
        if kind == 'product':
            from .product_image import save
            save(db, cursor.lastrowid, image)
        _log(db, kind, cursor.lastrowid, "新增", actor_id)
        return cursor.lastrowid


def update_basic_master(path: Path, record_id: int, *, name: str, details: str, actor_id: int):
    initialize(path)
    name = _require_text(name, "名称")
    details = str(details or '').strip()
    if len(details) > 500:
        raise ValueError("备注不能超过500字符")
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("UPDATE erp_basic_records_v2 SET name=?,details=?,revision=revision+1 WHERE id=?", (name, details, record_id)).rowcount:
            raise ValueError("基础资料不存在")
        _log(db, "basic_record", record_id, "修改", actor_id)


def _stock(db, product_id, warehouse_id, location_id=None):
    query = "SELECT delta FROM erp_stock_movements_v2 WHERE product_id=? AND warehouse_id=?"
    args = [product_id, warehouse_id]
    if location_id is not None:
        query += " AND location_id=?"
        args.append(location_id)
    return sum((Decimal(row[0]) for row in db.execute(query, args)), Decimal(0))


def stock_balance(path: Path, product_id: int, warehouse_id: int) -> dict:
    initialize(path)
    with connect(path) as db:
        actual = _stock(db, product_id, warehouse_id)
        reserved = sum((Decimal(row[0]) - Decimal(row[1]) for row in db.execute("SELECT r.required,r.issued FROM erp_reservations_v2 r JOIN erp_production_tasks_v2 t ON t.id=r.task_id WHERE r.material_id=? AND r.warehouse_id=? AND t.status='已审核'", (product_id, warehouse_id))), Decimal(0))
        return {"actual": actual, "reserved": reserved, "available": actual - reserved}


def create_bom(path: Path, *, product_id: int, version: str, lines: list[dict], actor_id: int) -> int:
    initialize(path)
    if not lines:
        raise ValueError("BOM 至少需要一条物料")
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM erp_products_v2 WHERE id=? AND active=1", (product_id,)).fetchone():
            raise ValueError("成品不存在或已停用")
        cursor = db.execute("INSERT INTO erp_boms_v2(product_id,version,status) VALUES(?,?,'未审核')", (product_id, _require_text(version, "版本")))
        for line in lines:
            material = int(line["material_id"])
            if material == product_id or not db.execute("SELECT 1 FROM erp_products_v2 WHERE id=? AND active=1", (material,)).fetchone():
                raise ValueError("BOM 物料无效")
            db.execute("INSERT INTO erp_bom_lines_v2(bom_id,material_id,usage) VALUES(?,?,?)", (cursor.lastrowid, material, str(quantity(line["usage"], positive=True))))
        _log(db, "bom", cursor.lastrowid, "新增", actor_id)
        return cursor.lastrowid


def approve_bom(path: Path, bom_id: int, actor_id: int):
    initialize(path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE b.id=? AND p.active=0 UNION ALL SELECT 1 FROM erp_bom_lines_v2 l JOIN erp_products_v2 p ON p.id=l.material_id WHERE l.bom_id=? AND p.active=0", (bom_id, bom_id)).fetchone():
            raise ValueError('BOM 商品或物料已停用，请先修改 BOM')
        if db.execute("UPDATE erp_boms_v2 SET status='已审核',revision=revision+1 WHERE id=? AND status='未审核'", (bom_id,)).rowcount != 1:
            raise ValueError("BOM 不存在或状态不允许审核")
        _log(db, "bom", bom_id, "审核", actor_id)


def reverse_bom(path: Path, bom_id: int, actor_id: int):
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM erp_production_tasks_v2 WHERE bom_id=? LIMIT 1', (bom_id,)).fetchone():
            raise ValueError('BOM 已被生产任务引用，请建立新版本')
        if db.execute("UPDATE erp_boms_v2 SET status='未审核',revision=revision+1 WHERE id=? AND status='已审核'", (bom_id,)).rowcount != 1:
            raise ValueError('BOM 不存在或状态不允许反审核')
        _log(db, 'bom', bom_id, '反审核', actor_id)


def update_bom(path: Path, bom_id: int, *, version: str, lines: list[dict], expected_revision: int, actor_id: int):
    initialize(path)
    if not lines or len(lines) > 500:
        raise ValueError('BOM 须有 1 至 500 条物料明细')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        bom = db.execute('SELECT * FROM erp_boms_v2 WHERE id=?', (bom_id,)).fetchone()
        if not bom or bom['status'] != '未审核':
            raise ValueError('仅未审核 BOM 可以修改')
        if bom['revision'] != expected_revision:
            raise ValueError('BOM 已变化，请刷新后重试')
        if db.execute('SELECT 1 FROM erp_production_tasks_v2 WHERE bom_id=? LIMIT 1', (bom_id,)).fetchone():
            raise ValueError('BOM 已被生产任务引用，请建立新版本')
        values, seen = [], set()
        for line in lines:
            material = int(line['material_id'])
            if material in seen:
                raise ValueError('同一物料不能重复，请合并用量')
            seen.add(material)
            if material == bom['product_id'] or not db.execute('SELECT 1 FROM erp_products_v2 WHERE id=? AND active=1', (material,)).fetchone():
                raise ValueError('BOM 物料无效')
            values.append((bom_id, material, str(quantity(line['usage'], positive=True))))
        db.execute('UPDATE erp_boms_v2 SET version=?,revision=revision+1 WHERE id=?', (_require_text(version, '版本'), bom_id))
        db.execute('DELETE FROM erp_bom_lines_v2 WHERE bom_id=?', (bom_id,))
        db.executemany('INSERT INTO erp_bom_lines_v2(bom_id,material_id,usage) VALUES(?,?,?)', values)
        _log(db, 'bom', bom_id, '修改', actor_id)


def create_task_from_sales(path: Path, *, sales_line_id: int, bom_id: int, warehouse_id: int, task_no: str, task_quantity, actor_id: int, people=None) -> int:
    initialize(path)
    amount = quantity(task_quantity, positive=True)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        line = db.execute("SELECT l.*,o.status AS order_status FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE l.id=?", (sales_line_id,)).fetchone()
        bom = db.execute("SELECT b.*,p.code FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE b.id=? AND b.status='已审核' AND p.active=1", (bom_id,)).fetchone()
        if not line or line["order_status"] != "已审核" or not bom or line["product_code"].casefold() != bom["code"].casefold():
            raise ValueError("须选择已审核的销售明细及对应已审核 BOM")
        if not db.execute("SELECT 1 FROM erp_warehouses_v2 WHERE id=? AND active=1", (warehouse_id,)).fetchone():
            raise ValueError("领料仓库不存在或已停用")
        existing = sum((Decimal(r[0]) for r in db.execute("SELECT quantity FROM erp_production_tasks_v2 WHERE sales_line_id=? AND status IN ('未审核','已审核')", (sales_line_id,))), Decimal(0))
        if existing + amount > Decimal(line["quantity"]):
            raise ValueError("生产任务数量超过销售订单数量")
        from .document_people import resolve_people, save_people, TASK_PEOPLE_FIELDS
        resolved_people = resolve_people(db, people or {}, fields=TASK_PEOPLE_FIELDS)
        cursor = db.execute("INSERT INTO erp_production_tasks_v2(task_no,sales_line_id,bom_id,warehouse_id,quantity,created_by) VALUES(?,?,?,?,?,?)", (_require_text(task_no, "任务单号"), sales_line_id, bom_id, warehouse_id, str(amount), actor_id))
        for row in db.execute("SELECT material_id,usage FROM erp_bom_lines_v2 WHERE bom_id=?", (bom_id,)).fetchall():
            required = amount * Decimal(row["usage"])
            quantity(required, positive=True)
            db.execute("INSERT INTO erp_reservations_v2(task_id,material_id,warehouse_id,required) VALUES(?,?,?,?)", (cursor.lastrowid, row["material_id"], warehouse_id, str(required)))
        save_people(db, cursor.lastrowid, resolved_people, table='erp_production_tasks_v2')
        _log(db, "production", cursor.lastrowid, "新增", actor_id)
        return cursor.lastrowid


def approve_task(path: Path, task_id: int, actor_id: int):
    initialize(path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        from .task_lifecycle import validate_activation
        task = db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?', (task_id,)).fetchone()
        if not task or task['status'] != '未审核':
            raise ValueError('生产任务不存在或状态不允许审核')
        validate_activation(db, task)
        if db.execute("UPDATE erp_production_tasks_v2 SET status='已审核',revision=revision+1 WHERE id=? AND status='未审核'", (task_id,)).rowcount != 1:
            raise ValueError("生产任务不存在或状态不允许审核")
        _log(db, "production", task_id, "审核", actor_id)


def update_task(path: Path, task_id: int, *, task_no: str, bom_id: int,
                warehouse_id: int, task_quantity, expected_revision: int, actor_id: int, people=None):
    """Edit an uncommitted task and recalculate its material requirements atomically."""
    initialize(path)
    amount = quantity(task_quantity, positive=True)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        task = db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?', (task_id,)).fetchone()
        if not task or task['status'] != '未审核':
            raise ValueError('仅未审核生产任务可以修改')
        if task['revision'] != expected_revision:
            raise ValueError('生产任务已变化，请刷新后重试')
        if db.execute('SELECT 1 FROM erp_inventory_docs_v2 WHERE task_id=? LIMIT 1', (task_id,)).fetchone() or db.execute("SELECT 1 FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE l.production_task_id=? AND o.status!='已删除' LIMIT 1", (task_id,)).fetchone():
            raise ValueError('生产任务已有下游单据，不能修改')
        source = db.execute('SELECT l.*,o.status AS order_status FROM sales_order_lines_v2 l JOIN sales_orders_v2 o ON o.id=l.order_id WHERE l.id=?', (task['sales_line_id'],)).fetchone()
        bom = db.execute("SELECT b.*,p.code FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id WHERE b.id=? AND b.status='已审核' AND p.active=1", (bom_id,)).fetchone()
        if not source or source['order_status'] != '已审核' or not bom or source['product_code'].casefold() != bom['code'].casefold():
            raise ValueError('须选择已审核销售明细对应的已审核 BOM')
        if not db.execute('SELECT 1 FROM erp_warehouses_v2 WHERE id=? AND active=1', (warehouse_id,)).fetchone():
            raise ValueError('领料仓库不存在或已停用')
        other = sum((Decimal(r[0]) for r in db.execute("SELECT quantity FROM erp_production_tasks_v2 WHERE sales_line_id=? AND id!=? AND status IN ('未审核','已审核')", (task['sales_line_id'], task_id))), Decimal(0))
        if other + amount > Decimal(source['quantity']):
            raise ValueError('生产任务数量超过销售订单数量')
        materials = db.execute('SELECT l.*,p.active FROM erp_bom_lines_v2 l JOIN erp_products_v2 p ON p.id=l.material_id WHERE l.bom_id=?', (bom_id,)).fetchall()
        if not materials or any(not m['active'] for m in materials):
            raise ValueError('BOM 无有效物料或包含已停用物料')
        from .document_people import resolve_people, save_people, TASK_PEOPLE_FIELDS
        resolved_people = resolve_people(db, people or {}, current=task, fields=TASK_PEOPLE_FIELDS)
        requirements = [(task_id, m['material_id'], warehouse_id, str(quantity(amount * Decimal(m['usage']), positive=True))) for m in materials]
        db.execute('UPDATE erp_production_tasks_v2 SET task_no=?,bom_id=?,warehouse_id=?,quantity=?,revision=revision+1 WHERE id=?', (_require_text(task_no, '任务单号'), bom_id, warehouse_id, str(amount), task_id))
        db.execute('DELETE FROM erp_reservations_v2 WHERE task_id=?', (task_id,))
        db.executemany('INSERT INTO erp_reservations_v2(task_id,material_id,warehouse_id,required) VALUES(?,?,?,?)', requirements)
        save_people(db, task_id, resolved_people, table='erp_production_tasks_v2')
        _log(db, 'production', task_id, '修改并重新计算用料', actor_id)


INBOUND_KINDS = {"采购入库", "完工入库", "其他入库"}
OUTBOUND_KINDS = {"生产领料", "销售出库", "其他出库"}


def create_inventory_doc(path: Path, *, doc_no: str, kind: str, lines: list[dict], actor_id: int, task_id: int | None = None, people=None) -> int:
    initialize(path)
    from .inventory_validation import validated_lines
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        from .document_people import resolve_people, save_people, inventory_people_fields
        resolved_people = resolve_people(db, people or {}, fields=inventory_people_fields(kind))
        lines = validated_lines(db, kind, task_id, lines)
        cursor = db.execute("INSERT INTO erp_inventory_docs_v2(doc_no,kind,task_id,created_by) VALUES(?,?,?,?)", (_require_text(doc_no, "单据编号"), kind, task_id, actor_id))
        for line in lines:
            db.execute("INSERT INTO erp_inventory_lines_v2(doc_id,product_id,warehouse_id,location_id,quantity,sales_line_id,purchase_line_id) VALUES(?,?,?,?,?,?,?)", (cursor.lastrowid, *[line[k] for k in ('product_id','warehouse_id','location_id','quantity','sales_line_id','purchase_line_id')]))
        save_people(db, cursor.lastrowid, resolved_people, table='erp_inventory_docs_v2')
        _log(db, "inventory", cursor.lastrowid, "新增", actor_id)
        return cursor.lastrowid


def update_inventory_quantities(path: Path, doc_id: int, *, doc_no: str, quantities: dict,
                                expected_revision: int, actor_id: int, people=None):
    """Preserve line/source identity and movement history when editing reversed drafts."""
    initialize(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        doc = db.execute('SELECT * FROM erp_inventory_docs_v2 WHERE id=?', (doc_id,)).fetchone()
        if not doc or doc['status'] != '未审核':
            raise ValueError('仅未审核库存单据可以修改')
        if doc['revision'] != expected_revision:
            raise ValueError('库存单据已变化，请刷新后重试')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_stocktake_docs_v2'").fetchone() and db.execute('SELECT 1 FROM erp_stocktake_docs_v2 WHERE doc_id=?', (doc_id,)).fetchone():
            raise ValueError('盘点调整单不能单独修改')
        lines = db.execute('SELECT id FROM erp_inventory_lines_v2 WHERE doc_id=? AND retired=0', (doc_id,)).fetchall()
        if not lines or set(quantities) != {str(l['id']) for l in lines}:
            raise ValueError('库存单据明细已变化，请刷新后重试')
        from .inventory_edit import archive
        from .document_people import resolve_people, save_people, inventory_people_fields
        resolved_people = resolve_people(db, people or {}, current=doc, fields=inventory_people_fields(doc['kind']))
        archive(db, doc, '修改数量前', actor_id)
        values = [(str(quantity(quantities[str(l['id'])], positive=True)), l['id']) for l in lines]
        db.executemany('UPDATE erp_inventory_lines_v2 SET quantity=? WHERE id=?', values)
        db.execute('UPDATE erp_inventory_docs_v2 SET doc_no=?,revision=revision+1 WHERE id=?', (_require_text(doc_no, '单据编号'), doc_id))
        save_people(db, doc_id, resolved_people, table='erp_inventory_docs_v2')
        _log(db, 'inventory', doc_id, '修改', actor_id)


def _change_inventory_doc(path: Path, doc_id: int, actor_id: int, *, reverse: bool, expected_revision=None):
    initialize(path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        doc = db.execute("SELECT * FROM erp_inventory_docs_v2 WHERE id=?", (doc_id,)).fetchone()
        expected = "已审核" if reverse else "未审核"
        if not doc or doc["status"] != expected:
            raise ValueError("单据不存在或当前状态不允许此操作")
        if expected_revision is not None and doc['revision'] != expected_revision:
            raise ValueError('库存单据已变化，请刷新后重试')
        stocktake_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_stocktake_docs_v2'").fetchone()
        if stocktake_table and db.execute("SELECT 1 FROM erp_stocktake_docs_v2 WHERE doc_id=?", (doc_id,)).fetchone():
            raise ValueError("盘点调整须通过盘点单审核或反审核")
        lines = db.execute("SELECT * FROM erp_inventory_lines_v2 WHERE doc_id=? AND retired=0 ORDER BY id", (doc_id,)).fetchall()
        if not lines:
            raise ValueError("单据没有明细")
        if not reverse:
            from .inventory_validation import validated_lines, check_source_capacity
            lines = validated_lines(db, doc['kind'], doc['task_id'], lines)
            check_source_capacity(db, doc['kind'], doc['task_id'], lines)
        else:
            from .master_store import require_active_stock_masters
            require_active_stock_masters(db, lines)
        from .inventory_edit import archive
        archive(db, doc, '反审核前' if reverse else '审核前', actor_id)
        sign = Decimal(1 if doc["kind"] in INBOUND_KINDS else -1) * (-1 if reverse else 1)
        deltas = defaultdict(Decimal)
        by_product = defaultdict(Decimal)
        for line in lines:
            amount = quantity(line["quantity"], positive=True)
            deltas[(line["product_id"], line["warehouse_id"], line["location_id"])] += sign * amount
            by_product[line["product_id"]] += amount
        for (product_id, warehouse_id, location_id), delta in deltas.items():
            if _stock(db, product_id, warehouse_id, location_id) + delta < 0:
                raise ValueError("即时库存不足，无法审核或反审核")
        if doc["task_id"] is not None:
            task = db.execute("SELECT t.*,b.product_id FROM erp_production_tasks_v2 t JOIN erp_boms_v2 b ON b.id=t.bom_id WHERE t.id=? AND t.status='已审核'", (doc["task_id"],)).fetchone()
            if not task:
                raise ValueError("关联生产任务状态不允许操作")
            if doc["kind"] == "生产领料":
                if reverse and db.execute("SELECT 1 FROM erp_inventory_docs_v2 WHERE task_id=? AND kind='完工入库' AND status='已审核' LIMIT 1", (doc["task_id"],)).fetchone():
                    raise ValueError("生产任务已有已审核的完工入库，不能反审核领料")
                for product_id, amount in by_product.items():
                    reservation = db.execute("SELECT * FROM erp_reservations_v2 WHERE task_id=? AND material_id=?", (doc["task_id"], product_id)).fetchone()
                    issued = Decimal(reservation["issued"]) + (-amount if reverse else amount)
                    if issued < 0 or issued > Decimal(reservation["required"]):
                        raise ValueError("领料数量超出任务需求或已领数量")
                    db.execute("UPDATE erp_reservations_v2 SET issued=? WHERE id=?", (str(issued), reservation["id"]))
        for line in lines:
            db.execute("INSERT INTO erp_stock_movements_v2(doc_id,line_id,product_id,warehouse_id,location_id,delta,actor_id) VALUES(?,?,?,?,?,?,?)", (doc_id, line["id"], line["product_id"], line["warehouse_id"], line["location_id"], str(sign * Decimal(line["quantity"])), actor_id))
        db.execute("UPDATE erp_inventory_docs_v2 SET status=?,approved_by=?,revision=revision+1 WHERE id=?", ("未审核" if reverse else "已审核", None if reverse else actor_id, doc_id))
        _log(db, "inventory", doc_id, "反审核" if reverse else "审核", actor_id)


def approve_inventory_doc(path: Path, doc_id: int, actor_id: int, *, expected_revision=None):
    _change_inventory_doc(path, doc_id, actor_id, reverse=False, expected_revision=expected_revision)


def reverse_inventory_doc(path: Path, doc_id: int, actor_id: int, *, expected_revision=None):
    _change_inventory_doc(path, doc_id, actor_id, reverse=True, expected_revision=expected_revision)


def reverse_task(path: Path, task_id: int, actor_id: int):
    initialize(path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM erp_purchase_lines_v2 l JOIN erp_purchase_orders_v2 o ON o.id=l.order_id WHERE l.production_task_id=? AND o.status!='已删除' LIMIT 1", (task_id,)).fetchone():
            raise ValueError("任务已有采购订单，不能反审核")
        if db.execute("SELECT 1 FROM erp_inventory_docs_v2 WHERE task_id=? LIMIT 1", (task_id,)).fetchone():
            raise ValueError("任务已有下游单据，不能反审核")
        if db.execute("UPDATE erp_production_tasks_v2 SET status='未审核',revision=revision+1 WHERE id=? AND status='已审核'", (task_id,)).rowcount != 1:
            raise ValueError("任务不存在或状态不允许反审核")
        _log(db, "production", task_id, "反审核", actor_id)
