from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _as_float(value: object, *, label: str, minimum: float = 0.0, allow_blank: bool = False) -> float:
    text = str(value or "").strip()
    if not text:
        if allow_blank:
            return 0.0
        raise ValueError(f"{label}不能为空。")
    try:
        number = float(text)
    except Exception as exc:
        raise ValueError(f"{label} 需要是数字。") from exc
    if number < minimum:
        raise ValueError(f"{label} 不能小于 {minimum:g}。")
    return number


def _as_text(value: object, *, label: str = "", required: bool = False, limit: int = 160) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{label or '字段'}不能为空。")
    if len(text) > limit:
        raise ValueError(f"{label or '字段'}不能超过 {limit} 个字符。")
    return text


def _as_date(value: object, *, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空。")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except Exception as exc:
        raise ValueError(f"{label} 需要是 YYYY-MM-DD 格式。") from exc
    return text


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def _ensure_column(connection: sqlite3.Connection, table_name: str, column_name: str, ddl: str) -> None:
    existing_columns = {
        str(row["name"])
        for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if column_name in existing_columns:
        return
    connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {ddl}")


def ensure_store(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS materials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL COLLATE NOCASE UNIQUE,
                name TEXT NOT NULL,
                spec_text TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '',
                waste_rate REAL NOT NULL DEFAULT 0,
                safety_stock REAL NOT NULL DEFAULT 0,
                opening_qty REAL NOT NULL DEFAULT 0,
                supplier_name TEXT NOT NULL DEFAULT '',
                region TEXT NOT NULL DEFAULT 'cambodia',
                notes TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                contact_name TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS units (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                precision_digits INTEGER NOT NULL DEFAULT 2,
                notes TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS boms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_code TEXT NOT NULL,
                product_name TEXT NOT NULL,
                version_text TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS bom_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bom_id INTEGER NOT NULL REFERENCES boms(id) ON DELETE CASCADE,
                material_id INTEGER NOT NULL REFERENCES materials(id),
                usage_qty REAL NOT NULL,
                unit TEXT NOT NULL DEFAULT '',
                waste_rate REAL NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        _ensure_column(connection, "bom_lines", "unit", "unit TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "bom_lines", "waste_rate", "waste_rate REAL NOT NULL DEFAULT 0")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS purchase_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
                material_id INTEGER NOT NULL REFERENCES materials(id),
                supplier_name TEXT NOT NULL DEFAULT '',
                received_on TEXT NOT NULL,
                received_qty REAL NOT NULL,
                unit_cost REAL NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sales_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
                sales_batch_no TEXT NOT NULL DEFAULT '',
                customer_name TEXT NOT NULL,
                bom_id INTEGER REFERENCES boms(id),
                ordered_qty REAL NOT NULL,
                order_on TEXT NOT NULL,
                planned_ship_on TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '待出库',
                notes TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS outbound_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
                sales_order_id INTEGER REFERENCES sales_orders(id),
                destination TEXT NOT NULL DEFAULT '柬埔寨',
                shipped_on TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT '已出库',
                notes TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS outbound_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                outbound_batch_id INTEGER NOT NULL REFERENCES outbound_batches(id) ON DELETE CASCADE,
                material_id INTEGER NOT NULL REFERENCES materials(id),
                source_kind TEXT NOT NULL DEFAULT 'manual',
                base_qty REAL NOT NULL,
                waste_rate REAL NOT NULL DEFAULT 0,
                consumed_qty REAL NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS operation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                username TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                route TEXT NOT NULL DEFAULT '',
                module TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                target_type TEXT NOT NULL DEFAULT '',
                target_label TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                details_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_materials_code ON materials(code)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_suppliers_name ON suppliers(name)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_units_name ON units(name)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_purchase_receipts_material ON purchase_receipts(material_id, received_on DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_sales_orders_bom ON sales_orders(bom_id, created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_outbound_batches_sales_order ON outbound_batches(sales_order_id, created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_outbound_items_material ON outbound_items(material_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_bom_lines_bom ON bom_lines(bom_id, sort_order, id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_operation_logs_created_at ON operation_logs(created_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_operation_logs_status ON operation_logs(status, created_at DESC)")
    return db_path


def _inventory_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        WITH purchase_totals AS (
            SELECT material_id, SUM(received_qty) AS received_qty, MAX(received_on) AS last_received_on
            FROM purchase_receipts
            GROUP BY material_id
        ),
        outbound_totals AS (
            SELECT oi.material_id, SUM(oi.consumed_qty) AS outbound_qty, MAX(ob.shipped_on) AS last_shipped_on
            FROM outbound_items oi
            JOIN outbound_batches ob ON ob.id = oi.outbound_batch_id
            GROUP BY oi.material_id
        )
        SELECT
            m.*,
            COALESCE(pt.received_qty, 0) AS received_qty,
            COALESCE(ot.outbound_qty, 0) AS outbound_qty,
            ROUND(m.opening_qty + COALESCE(pt.received_qty, 0) - COALESCE(ot.outbound_qty, 0), 4) AS available_qty,
            COALESCE(pt.last_received_on, '') AS last_received_on,
            COALESCE(ot.last_shipped_on, '') AS last_shipped_on
        FROM materials m
        LEFT JOIN purchase_totals pt ON pt.material_id = m.id
        LEFT JOIN outbound_totals ot ON ot.material_id = m.id
        ORDER BY m.is_active DESC, m.updated_at DESC, m.code COLLATE NOCASE ASC
        """
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        available = float(item.get("available_qty") or 0)
        safety = float(item.get("safety_stock") or 0)
        item["suggested_purchase_qty"] = round(max(safety - available, 0), 4)
        item["inventory_status"] = "low" if item["suggested_purchase_qty"] > 0 else "ok"
        items.append(item)
    return items


def list_materials(db_path: Path) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        return _inventory_rows(connection)


def get_material(db_path: Path, material_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM materials WHERE id = ?",
            (int(material_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_suppliers(db_path: Path) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM suppliers
            ORDER BY is_active DESC, updated_at DESC, name COLLATE NOCASE ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def get_supplier(db_path: Path, supplier_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM suppliers WHERE id = ?",
            (int(supplier_id),),
        ).fetchone()
    return _row_to_dict(row)


def list_units(db_path: Path) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM units
            ORDER BY is_active DESC, updated_at DESC, name COLLATE NOCASE ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def get_unit(db_path: Path, unit_id: int) -> dict[str, Any] | None:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM units WHERE id = ?",
            (int(unit_id),),
        ).fetchone()
    return _row_to_dict(row)


def create_unit(
    db_path: Path,
    *,
    code: object = "",
    name: object,
    precision_digits: object = 2,
    notes: object = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    precision = int(_as_float(precision_digits, label="小数位数", minimum=0, allow_blank=True))
    if precision > 6:
        raise ValueError("小数位数不能超过 6。")
    payload = {
        "code": _as_text(code, label="单位编号", limit=80),
        "name": _as_text(name, label="单位名称", required=True, limit=40),
        "precision_digits": precision,
        "notes": _as_text(notes, label="备注", limit=300),
    }
    try:
        with _connect(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO units (
                    code, name, precision_digits, notes, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    payload["code"],
                    payload["name"],
                    payload["precision_digits"],
                    payload["notes"],
                    now,
                    now,
                ),
            )
            unit_id = int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个单位名称已经存在。") from exc
    unit = get_unit(db_path, unit_id)
    if unit is None:
        raise RuntimeError("单位创建后读取失败。")
    return unit


def create_supplier(
    db_path: Path,
    *,
    code: object = "",
    name: object,
    contact_name: object = "",
    phone: object = "",
    email: object = "",
    address: object = "",
    notes: object = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    payload = {
        "code": _as_text(code, label="供应商编号", limit=80),
        "name": _as_text(name, label="供应商名称", required=True, limit=160),
        "contact_name": _as_text(contact_name, label="联系人", limit=80),
        "phone": _as_text(phone, label="联系电话", limit=80),
        "email": _as_text(email, label="邮箱", limit=120),
        "address": _as_text(address, label="地址", limit=240),
        "notes": _as_text(notes, label="备注", limit=600),
    }
    try:
        with _connect(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO suppliers (
                    code, name, contact_name, phone, email, address, notes, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    payload["code"],
                    payload["name"],
                    payload["contact_name"],
                    payload["phone"],
                    payload["email"],
                    payload["address"],
                    payload["notes"],
                    now,
                    now,
                ),
            )
            supplier_id = int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个供应商名称已经存在。") from exc
    supplier = get_supplier(db_path, supplier_id)
    if supplier is None:
        raise RuntimeError("供应商创建后读取失败。")
    return supplier


def create_material(
    db_path: Path,
    *,
    code: object,
    name: object,
    spec_text: object = "",
    unit: object = "",
    waste_rate: object = 0,
    safety_stock: object = 0,
    opening_qty: object = 0,
    supplier_name: object = "",
    region: object = "cambodia",
    notes: object = "",
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    payload = {
        "code": _as_text(code, label="物料编号", required=True, limit=80),
        "name": _as_text(name, label="物料名称", required=True, limit=160),
        "spec_text": _as_text(spec_text, label="规格说明", limit=200),
        "unit": _as_text(unit, label="单位", required=True, limit=40),
        "waste_rate": 0.0,
        "safety_stock": _as_float(safety_stock, label="安全库存", minimum=0, allow_blank=True),
        "opening_qty": _as_float(opening_qty, label="期初库存", minimum=0, allow_blank=True),
        "supplier_name": _as_text(supplier_name, label="默认供应商", limit=160),
        "region": _as_text(region, label="区域", limit=80) or "cambodia",
        "notes": _as_text(notes, label="备注", limit=600),
    }
    try:
        with _connect(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO materials (
                    code, name, spec_text, unit, waste_rate, safety_stock, opening_qty,
                    supplier_name, region, notes, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    payload["code"],
                    payload["name"],
                    payload["spec_text"],
                    payload["unit"],
                    payload["waste_rate"],
                    payload["safety_stock"],
                    payload["opening_qty"],
                    payload["supplier_name"],
                    payload["region"],
                    payload["notes"],
                    now,
                    now,
                ),
            )
            material_id = int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个物料编号已经存在。") from exc
    material = get_material(db_path, material_id)
    if material is None:
        raise RuntimeError("物料创建后读取失败。")
    return material


def update_material(
    db_path: Path,
    material_id: int,
    *,
    name: object,
    spec_text: object,
    unit: object,
    waste_rate: object,
    safety_stock: object,
    opening_qty: object,
    supplier_name: object,
    region: object,
    notes: object,
    is_active: object = 1,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        connection.execute(
            """
            UPDATE materials
            SET name = ?, spec_text = ?, unit = ?, waste_rate = ?, safety_stock = ?, opening_qty = ?,
                supplier_name = ?, region = ?, notes = ?, is_active = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                _as_text(name, label="物料名称", required=True, limit=160),
                _as_text(spec_text, label="规格说明", limit=200),
                _as_text(unit, label="单位", required=True, limit=40),
                0.0,
                _as_float(safety_stock, label="安全库存", minimum=0, allow_blank=True),
                _as_float(opening_qty, label="期初库存", minimum=0, allow_blank=True),
                _as_text(supplier_name, label="默认供应商", limit=160),
                _as_text(region, label="区域", limit=80) or "cambodia",
                _as_text(notes, label="备注", limit=600),
                1 if str(is_active or "1") == "1" else 0,
                now,
                int(material_id),
            ),
        )
    material = get_material(db_path, int(material_id))
    if material is None:
        raise ValueError("物料不存在。")
    return material


def list_boms(db_path: Path) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        bom_rows = connection.execute(
            """
            SELECT *
            FROM boms
            ORDER BY is_active DESC, updated_at DESC, id DESC
            """
        ).fetchall()
        line_rows = connection.execute(
            """
            SELECT
                bl.*,
                m.code AS material_code,
                m.name AS material_name,
                m.spec_text AS material_spec,
                COALESCE(NULLIF(bl.unit, ''), m.unit) AS material_unit,
                bl.waste_rate AS material_waste_rate
            FROM bom_lines bl
            JOIN materials m ON m.id = bl.material_id
            ORDER BY bl.sort_order ASC, bl.id ASC
            """
        ).fetchall()
    lines_by_bom: dict[int, list[dict[str, Any]]] = {}
    for row in line_rows:
        item = dict(row)
        lines_by_bom.setdefault(int(item["bom_id"]), []).append(item)
    results: list[dict[str, Any]] = []
    for row in bom_rows:
        item = dict(row)
        item["lines"] = lines_by_bom.get(int(item["id"]), [])
        item["material_count"] = len(item["lines"])
        results.append(item)
    return results


def get_bom(db_path: Path, bom_id: int) -> dict[str, Any] | None:
    for item in list_boms(db_path):
        if int(item["id"]) == int(bom_id):
            return item
    return None


def create_bom(
    db_path: Path,
    *,
    product_code: object,
    product_name: object,
    version_text: object = "",
    unit: object = "",
    notes: object = "",
    lines: list[dict[str, object]],
) -> dict[str, Any]:
    ensure_store(db_path)
    validated_lines: list[tuple[int, float, str, float, str, int]] = []
    sort_order = 0
    for row in lines:
        material_id = str(row.get("material_id") or "").strip()
        usage_qty = str(row.get("usage_qty") or "").strip()
        unit_text = _as_text(row.get("unit") or "", label="BOM 行单位", limit=40)
        waste_rate = str(row.get("waste_rate") or "").strip()
        note_text = _as_text(row.get("note") or "", label="BOM 行备注", limit=200)
        if not material_id and not usage_qty and not unit_text and not waste_rate and not note_text:
            continue
        if not material_id:
            raise ValueError("BOM 行里有明细但没有选择物料。")
        validated_lines.append(
            (
                int(material_id),
                _as_float(usage_qty, label="BOM 单件用量", minimum=0.0001),
                unit_text,
                _as_float(waste_rate, label="BOM 行损耗率", minimum=0, allow_blank=True),
                note_text,
                sort_order,
            )
        )
        sort_order += 1

    if not validated_lines:
        raise ValueError("请至少填写 1 行 BOM 物料。")

    now = time.time()
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO boms (
                product_code, product_name, version_text, unit, notes, is_active, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                _as_text(product_code, label="产品编号", required=True, limit=80),
                _as_text(product_name, label="产品名称", required=True, limit=160),
                _as_text(version_text, label="BOM 版本", limit=80),
                _as_text(unit, label="产品单位", required=True, limit=40),
                _as_text(notes, label="BOM 备注", limit=600),
                now,
                now,
            ),
        )
        bom_id = int(cursor.lastrowid)
        for material_id, usage_qty, unit_text, waste_rate, note_text, sort_order in validated_lines:
            connection.execute(
                """
                INSERT INTO bom_lines (bom_id, material_id, usage_qty, unit, waste_rate, note, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (bom_id, material_id, usage_qty, unit_text, waste_rate, note_text, sort_order),
            )
    bom = get_bom(db_path, bom_id)
    if bom is None:
        raise RuntimeError("BOM 创建后读取失败。")
    return bom


def create_purchase_receipt(
    db_path: Path,
    *,
    receipt_no: object,
    material_id: object,
    supplier_name: object,
    received_on: object,
    received_qty: object,
    unit_cost: object = 0,
    notes: object = "",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    try:
        with _connect(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO purchase_receipts (
                    receipt_no, material_id, supplier_name, received_on, received_qty, unit_cost,
                    notes, created_by_user_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _as_text(receipt_no, label="采购批次号", required=True, limit=80),
                    int(material_id),
                    _as_text(supplier_name, label="供应商", limit=160),
                    _as_date(received_on, label="入库日期"),
                    _as_float(received_qty, label="入库数量", minimum=0.0001),
                    _as_float(unit_cost, label="参考单价", minimum=0, allow_blank=True),
                    _as_text(notes, label="备注", limit=600),
                    created_by_user_id,
                    now,
                ),
            )
            receipt_id = int(cursor.lastrowid)
            row = connection.execute(
                """
                SELECT pr.*, m.code AS material_code, m.name AS material_name, m.unit AS material_unit
                FROM purchase_receipts pr
                JOIN materials m ON m.id = pr.material_id
                WHERE pr.id = ?
                """,
                (receipt_id,),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个采购批次号已经存在。") from exc
    item = _row_to_dict(row)
    if item is None:
        raise RuntimeError("采购批次创建后读取失败。")
    return item


def list_purchase_receipts(db_path: Path, *, limit: int = 120) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT pr.*, m.code AS material_code, m.name AS material_name, m.unit AS material_unit
            FROM purchase_receipts pr
            JOIN materials m ON m.id = pr.material_id
            ORDER BY pr.received_on DESC, pr.created_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    return [dict(row) for row in rows]


def create_sales_order(
    db_path: Path,
    *,
    order_no: object,
    sales_batch_no: object,
    customer_name: object,
    bom_id: object,
    ordered_qty: object,
    order_on: object,
    planned_ship_on: object = "",
    notes: object = "",
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    selected_bom = get_bom(db_path, int(bom_id))
    if selected_bom is None:
        raise ValueError("请选择有效的 BOM。")

    now = time.time()
    try:
        with _connect(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO sales_orders (
                    order_no, sales_batch_no, customer_name, bom_id, ordered_qty, order_on,
                    planned_ship_on, status, notes, created_by_user_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, '待出库', ?, ?, ?, ?)
                """,
                (
                    _as_text(order_no, label="销售单号", required=True, limit=80),
                    _as_text(sales_batch_no, label="销售批次号", limit=80),
                    _as_text(customer_name, label="客户名称", required=True, limit=160),
                    int(bom_id),
                    _as_float(ordered_qty, label="销售数量", minimum=0.0001),
                    _as_date(order_on, label="下单日期"),
                    _as_date(planned_ship_on, label="计划出货日期") if str(planned_ship_on or "").strip() else "",
                    _as_text(notes, label="备注", limit=600),
                    created_by_user_id,
                    now,
                    now,
                ),
            )
            order_id = int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError("这个销售单号已经存在。") from exc
    order = get_sales_order(db_path, order_id)
    if order is None:
        raise RuntimeError("销售订单创建后读取失败。")
    return order


def _requirements_for_order(order: dict[str, Any], bom: dict[str, Any], inventory_by_material: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    ordered_qty = float(order.get("ordered_qty") or 0)
    results: list[dict[str, Any]] = []
    for line in bom.get("lines", []):
        material_id = int(line["material_id"])
        usage_qty = float(line.get("usage_qty") or 0)
        waste_rate = float(line.get("material_waste_rate") or 0)
        base_required = round(ordered_qty * usage_qty, 4)
        consumed_required = round(base_required * (1 + waste_rate / 100), 4)
        material_inventory = inventory_by_material.get(material_id, {})
        available_qty = float(material_inventory.get("available_qty") or 0)
        results.append(
            {
                "material_id": material_id,
                "material_code": line.get("material_code") or "",
                "material_name": line.get("material_name") or "",
                "material_unit": line.get("material_unit") or "",
                "material_spec": line.get("material_spec") or "",
                "usage_qty": usage_qty,
                "waste_rate": waste_rate,
                "base_required_qty": base_required,
                "consumed_required_qty": consumed_required,
                "available_qty": available_qty,
                "shortage_qty": round(max(consumed_required - available_qty, 0), 4),
            }
        )
    return results


def list_sales_orders(db_path: Path, *, limit: int = 120) -> list[dict[str, Any]]:
    ensure_store(db_path)
    boms = list_boms(db_path)
    bom_map = {int(item["id"]): item for item in boms}
    inventory_map = {int(item["id"]): item for item in list_materials(db_path)}
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT so.*, b.product_code, b.product_name, b.version_text, b.unit AS bom_unit
            FROM sales_orders so
            LEFT JOIN boms b ON b.id = so.bom_id
            ORDER BY so.order_on DESC, so.created_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        bom = bom_map.get(int(item.get("bom_id") or 0))
        item["requirements"] = _requirements_for_order(item, bom, inventory_map) if bom else []
        item["has_shortage"] = any(float(req["shortage_qty"]) > 0 for req in item["requirements"])
        results.append(item)
    return results


def get_sales_order(db_path: Path, order_id: int) -> dict[str, Any] | None:
    for item in list_sales_orders(db_path, limit=500):
        if int(item["id"]) == int(order_id):
            return item
    return None


def _current_available_by_material(connection: sqlite3.Connection) -> dict[int, float]:
    available: dict[int, float] = {}
    for item in _inventory_rows(connection):
        available[int(item["id"])] = float(item.get("available_qty") or 0)
    return available


def _manual_outbound_lines(lines: list[dict[str, object]], connection: sqlite3.Connection) -> list[dict[str, Any]]:
    validated: list[dict[str, Any]] = []
    available_map = _current_available_by_material(connection)
    cache: dict[int, dict[str, Any]] = {}

    for index, row in enumerate(lines):
        material_id_text = str(row.get("material_id") or "").strip()
        base_qty_text = str(row.get("base_qty") or "").strip()
        note_text = _as_text(row.get("note") or "", label="出库行备注", limit=200)
        if not material_id_text and not base_qty_text:
            continue
        if not material_id_text:
            raise ValueError("出库行里有数量但没有选择物料。")
        material_id = int(material_id_text)
        material = cache.get(material_id)
        if material is None:
            row_material = connection.execute(
                "SELECT * FROM materials WHERE id = ?",
                (material_id,),
            ).fetchone()
            if row_material is None:
                raise ValueError("出库行里选择了不存在的物料。")
            material = dict(row_material)
            cache[material_id] = material

        base_qty = _as_float(base_qty_text, label="出库数量", minimum=0.0001)
        waste_rate = 0.0
        consumed_qty = base_qty
        available_qty = round(available_map.get(material_id, 0), 4)
        if consumed_qty > available_qty + 1e-9:
            raise ValueError(
                f"{material.get('name') or material.get('code')} 当前可用 {available_qty:g}，不足以完成这次出库（需 {consumed_qty:g}）。"
            )
        available_map[material_id] = round(available_qty - consumed_qty, 4)
        validated.append(
            {
                "material_id": material_id,
                "source_kind": "manual",
                "base_qty": base_qty,
                "waste_rate": waste_rate,
                "consumed_qty": consumed_qty,
                "note": note_text,
                "sort_order": index,
            }
        )

    if not validated:
        raise ValueError("请至少填写 1 行出库物料。")
    return validated


def create_outbound_batch(
    db_path: Path,
    *,
    batch_no: object,
    shipped_on: object,
    destination: object,
    notes: object = "",
    sales_order_id: int | None = None,
    manual_lines: list[dict[str, object]] | None = None,
    created_by_user_id: int | None = None,
) -> dict[str, Any]:
    ensure_store(db_path)
    now = time.time()
    with _connect(db_path) as connection:
        sales_order = None
        if sales_order_id is not None:
            sales_row = connection.execute(
                """
                SELECT so.*, b.product_code, b.product_name, b.version_text, b.unit AS bom_unit
                FROM sales_orders so
                LEFT JOIN boms b ON b.id = so.bom_id
                WHERE so.id = ?
                """,
                (int(sales_order_id),),
            ).fetchone()
            if sales_row is None:
                raise ValueError("关联的销售订单不存在。")
            sales_order = dict(sales_row)

        if sales_order is not None:
            bom = get_bom(db_path, int(sales_order["bom_id"])) if sales_order.get("bom_id") else None
            if bom is None:
                raise ValueError("销售订单没有可用的 BOM，暂时不能自动出库。")
            available_map = _current_available_by_material(connection)
            lines: list[dict[str, Any]] = []
            for index, requirement in enumerate(_requirements_for_order(sales_order, bom, {key: {"available_qty": value} for key, value in available_map.items()})):
                material_id = int(requirement["material_id"])
                consumed_qty = float(requirement["consumed_required_qty"])
                if consumed_qty > available_map.get(material_id, 0) + 1e-9:
                    raise ValueError(
                        f"{requirement['material_name']} 当前可用 {available_map.get(material_id, 0):g}，不足以完成自动出库（需 {consumed_qty:g}）。"
                    )
                available_map[material_id] = round(float(available_map.get(material_id, 0)) - consumed_qty, 4)
                lines.append(
                    {
                        "material_id": material_id,
                        "source_kind": "sales_bom",
                        "base_qty": float(requirement["base_required_qty"]),
                        "waste_rate": float(requirement["waste_rate"]),
                        "consumed_qty": consumed_qty,
                        "note": f"来自销售单 {sales_order['order_no']}",
                        "sort_order": index,
                    }
                )
        else:
            lines = _manual_outbound_lines(list(manual_lines or []), connection)

        try:
            cursor = connection.execute(
                """
                INSERT INTO outbound_batches (
                    batch_no, sales_order_id, destination, shipped_on, status, notes, created_by_user_id, created_at
                )
                VALUES (?, ?, ?, ?, '已出库', ?, ?, ?)
                """,
                (
                    _as_text(batch_no, label="出库批次号", required=True, limit=80),
                    int(sales_order_id) if sales_order_id is not None else None,
                    _as_text(destination, label="目的地", required=True, limit=160),
                    _as_date(shipped_on, label="出库日期"),
                    _as_text(notes, label="备注", limit=600),
                    created_by_user_id,
                    now,
                ),
            )
            outbound_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ValueError("这个出库批次号已经存在。") from exc

        for line in lines:
            connection.execute(
                """
                INSERT INTO outbound_items (
                    outbound_batch_id, material_id, source_kind, base_qty, waste_rate, consumed_qty, note, sort_order
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    outbound_id,
                    int(line["material_id"]),
                    str(line["source_kind"]),
                    float(line["base_qty"]),
                    float(line["waste_rate"]),
                    float(line["consumed_qty"]),
                    str(line.get("note") or ""),
                    int(line["sort_order"]),
                ),
            )

        if sales_order_id is not None:
            connection.execute(
                """
                UPDATE sales_orders
                SET status = '已出库', updated_at = ?
                WHERE id = ?
                """,
                (time.time(), int(sales_order_id)),
            )

    batch = get_outbound_batch(db_path, outbound_id)
    if batch is None:
        raise RuntimeError("出库批次创建后读取失败。")
    return batch


def list_outbound_batches(db_path: Path, *, limit: int = 120) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        batch_rows = connection.execute(
            """
            SELECT
                ob.*,
                so.order_no AS sales_order_no,
                so.customer_name AS sales_customer_name
            FROM outbound_batches ob
            LEFT JOIN sales_orders so ON so.id = ob.sales_order_id
            ORDER BY ob.shipped_on DESC, ob.created_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        item_rows = connection.execute(
            """
            SELECT
                oi.*,
                m.code AS material_code,
                m.name AS material_name,
                m.unit AS material_unit
            FROM outbound_items oi
            JOIN materials m ON m.id = oi.material_id
            ORDER BY oi.sort_order ASC, oi.id ASC
            """
        ).fetchall()

    items_by_batch: dict[int, list[dict[str, Any]]] = {}
    for row in item_rows:
        item = dict(row)
        items_by_batch.setdefault(int(item["outbound_batch_id"]), []).append(item)

    results: list[dict[str, Any]] = []
    for row in batch_rows:
        item = dict(row)
        item["items"] = items_by_batch.get(int(item["id"]), [])
        item["line_count"] = len(item["items"])
        item["consumed_total"] = round(sum(float(line.get("consumed_qty") or 0) for line in item["items"]), 4)
        results.append(item)
    return results


def get_outbound_batch(db_path: Path, outbound_id: int) -> dict[str, Any] | None:
    for item in list_outbound_batches(db_path, limit=500):
        if int(item["id"]) == int(outbound_id):
            return item
    return None


def log_operation(
    db_path: Path,
    *,
    actor: dict[str, Any] | None,
    route: object,
    module: object,
    action: object,
    status: object,
    target_type: object = "",
    target_label: object = "",
    error_message: object = "",
    details: dict[str, Any] | None = None,
) -> None:
    ensure_store(db_path)
    actor = actor or {}
    with _connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO operation_logs (
                created_at, user_id, username, display_name, route, module, action, status,
                target_type, target_label, error_message, details_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                actor.get("id"),
                str(actor.get("username") or ""),
                str(actor.get("display_name") or ""),
                str(route or ""),
                _as_text(module, label="日志模块", limit=80),
                _as_text(action, label="日志动作", limit=120),
                _as_text(status, label="日志状态", limit=40),
                _as_text(target_type, label="日志对象类型", limit=80),
                _as_text(target_label, label="日志对象", limit=200),
                _as_text(error_message, label="日志错误信息", limit=600),
                json.dumps(details or {}, ensure_ascii=False),
            ),
        )


def list_operation_logs(db_path: Path, *, limit: int = 200) -> list[dict[str, Any]]:
    ensure_store(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM operation_logs
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["details"] = {}
        try:
            parsed = json.loads(str(item.get("details_json") or "{}"))
            item["details"] = parsed if isinstance(parsed, dict) else {}
        except Exception:
            item["details"] = {}
        results.append(item)
    return results


def dashboard_metrics(db_path: Path) -> dict[str, Any]:
    materials = list_materials(db_path)
    suppliers = list_suppliers(db_path)
    units = list_units(db_path)
    boms = list_boms(db_path)
    sales_orders = list_sales_orders(db_path, limit=500)
    outbound_batches = list_outbound_batches(db_path, limit=500)
    low_stock_count = sum(1 for item in materials if item["suggested_purchase_qty"] > 0)
    available_total = round(sum(float(item.get("available_qty") or 0) for item in materials), 4)
    return {
        "material_count": len(materials),
        "supplier_count": len(suppliers),
        "unit_count": len(units),
        "bom_count": len(boms),
        "sales_order_count": len(sales_orders),
        "outbound_batch_count": len(outbound_batches),
        "low_stock_count": low_stock_count,
        "available_total": available_total,
    }
