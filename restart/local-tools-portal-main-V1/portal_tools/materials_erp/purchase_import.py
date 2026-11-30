"""Backup purchase-order import: preview, exact master lookup and atomic contracts."""
from collections import defaultdict
import csv
import io
import sqlite3
import zipfile

from openpyxl import load_workbook

from .inventory_store import quantity, _require_text, _log
from .purchase_store import _insert_order
from .purchase_supplier import resolve_supplier
from .purchase_currency import resolve_currency

HEADERS = ('采购单号', '供应商', '币别', '商品编码', '数量', '含税单价', '税率（%）')
FIELDS = ('order_no', 'supplier', 'currency', 'product_code', 'quantity', 'tax_price', 'tax_rate')
TEMPLATE_HEADERS = HEADERS + ('供应商编码', '货币编码')


def initialize_batches(db):
    db.execute('''CREATE TABLE IF NOT EXISTS erp_purchase_import_batches_v2 (
        token TEXT PRIMARY KEY, actor_id INTEGER NOT NULL, payload TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'preview', result TEXT, created_at INTEGER NOT NULL
    )''')


def _text(value):
    if value is None:
        return ''
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value).strip()


def parse_purchase_file(data, filename):
    if len(data) > 5 * 1024 * 1024:
        raise ValueError('文件不能超过 5 MB')
    workbook = None
    if filename.lower().endswith('.xlsx'):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 40 * 1024 * 1024:
                raise ValueError('文件解压后过大')
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
        if workbook.active is None:
            workbook.close()
            raise ValueError('工作簿中没有可读取的工作表')
        rows = workbook.active.iter_rows(values_only=True)
    elif filename.lower().endswith('.csv'):
        try:
            decoded = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            decoded = data.decode('gb18030')
        rows = csv.reader(io.StringIO(decoded))
    else:
        raise ValueError('请选择 CSV 或 XLSX 文件')
    try:
        headers = tuple(_text(value) for value in next(rows, ()))
        if len(set(headers)) != len(headers) or not all(header in headers for header in HEADERS):
            raise ValueError('表头不符合采购订单模板，请先下载备用模板')
        positions = [headers.index(header) for header in HEADERS]
        items, errors = [], []
        for number, values in enumerate(rows, start=2):
            if number > 5001:
                raise ValueError('单次最多导入 5000 行，请去掉多余的空白行')
            if not any(_text(value) for value in values):
                continue
            row = {key: _text(values[pos]) if pos < len(values) else '' for key, pos in zip(FIELDS, positions)}
            position = headers.index('供应商编码') if '供应商编码' in headers else len(values)
            row['supplier_code'] = _text(values[position]) if position < len(values) else ''
            position = headers.index('货币编码') if '货币编码' in headers else len(values)
            row['currency_code'] = _text(values[position]) if position < len(values) else ''
            row['source_row'] = number
            try:
                if any(str(value).startswith('=') for value in row.values()):
                    raise ValueError('请将公式转换为值后导入')
                for key, label in zip(FIELDS[:4], HEADERS[:4]):
                    row[key] = _require_text(row[key], label)
                row['quantity'] = str(quantity(row['quantity'], positive=True))
                row['tax_price'] = str(quantity(row['tax_price']))
                row['tax_rate'] = str(quantity(row['tax_rate']))
                if quantity(row['tax_rate']) > 100:
                    raise ValueError('税率不能超过 100%')
                items.append(row)
            except ValueError as exc:
                errors.append(dict(row=number, order_no=row['order_no'], reason=str(exc)))
        if not items and not errors:
            raise ValueError('文件中没有采购明细')
        return dict(items=items, errors=errors)
    finally:
        if workbook is not None:
            workbook.close()


def _supplier_snapshot(db, item):
    code = item.get('supplier_code', '')
    if not code:
        return None
    supplier = db.execute("SELECT id,code,name FROM erp_basic_records_v2 WHERE kind='supplier' AND code=? AND active=1", (code,)).fetchone()
    if supplier is None:
        raise ValueError('供应商编码不存在或已停用：' + code)
    if supplier['name'] != item['supplier']:
        raise ValueError('供应商编码与名称不一致：' + code)
    identifier, name, contract = resolve_supplier(db, supplier['id'], item['supplier'], None)
    return dict(id=identifier, code=supplier['code'], name=name, contract=contract)


def _currency_snapshot(db, item):
    code = item.get('currency_code', '')
    if not code:
        return None
    record = db.execute("SELECT id FROM erp_basic_records_v2 WHERE kind='currency' AND code=? AND active=1", (code,)).fetchone()
    if not record:
        raise ValueError('货币编码不存在或已停用：' + code)
    _, _, current = resolve_currency(db, record['id'], item['currency'])
    snapshot = item.get('currency_snapshot', current)
    if not snapshot or snapshot['id'] != current['id'] or snapshot['code'] != current['code']:
        raise ValueError('货币资料已变化，请核对后重新上传')
    if item['currency'] not in (snapshot['code'], snapshot['name']):
        raise ValueError('货币编码与币别不一致：' + code)
    return snapshot


def prepare_purchase(db, parsed):
    """Freeze uploaded supplier selections in the private, owner-bound batch.

    Contact and term snapshots shown in the preview survive later master edits.
    Invalid codes require a corrected upload, never an automatic name match.
    """
    items = []
    for item in parsed['items']:
        row = dict(item)
        try:
            row['supplier_snapshot'] = _supplier_snapshot(db, row)
        except ValueError as exc:
            row['supplier_error'] = str(exc)
        try:
            row['currency_snapshot'] = _currency_snapshot(db, row)
        except ValueError as exc:
            row['currency_error'] = str(exc)
        items.append(row)
    return dict(parsed, items=items)


def preview_purchase(db, parsed):
    errors = list(parsed['errors'])
    items = []
    for item in parsed['items']:
        row = dict(item)
        try:
            if row.get('supplier_error'):
                raise ValueError(row['supplier_error'])
            current = _supplier_snapshot(db, row)
            snapshot = row.get('supplier_snapshot', current)
            if current and (not snapshot or snapshot['id'] != current['id'] or snapshot['name'] != current['name']):
                raise ValueError('供应商资料已变化，请核对后重新上传')
            row['supplier_snapshot'] = snapshot
        except ValueError as exc:
            errors.append(dict(row=item['source_row'], order_no=item['order_no'], reason=str(exc)))
        try:
            if row.get('currency_error'):
                raise ValueError(row['currency_error'])
            row['currency_snapshot'] = _currency_snapshot(db, row)
        except ValueError as exc:
            errors.append(dict(row=item['source_row'], order_no=item['order_no'], reason=str(exc)))
        product = db.execute('SELECT id,name,unit FROM erp_products_v2 WHERE code=? AND active=1', (item['product_code'],)).fetchone()
        if product is None:
            errors.append(dict(row=item['source_row'], order_no=item['order_no'], reason='商品编码不存在或已停用：' + item['product_code']))
        else:
            items.append(dict(row, product_id=product['id'], product_name=product['name'], unit=product['unit']))
    groups = defaultdict(list)
    for row in items:
        groups[row['order_no'].casefold()].append(row)
    for lines in groups.values():
        first = lines[0]
        reason = ''
        if len(lines) > 500:
            reason = '一张采购订单最多500条明细'
        elif any((row['supplier'], row['currency'], row.get('supplier_code', '').casefold(), row.get('currency_code', '').casefold()) != (first['supplier'], first['currency'], first.get('supplier_code', '').casefold(), first.get('currency_code', '').casefold()) for row in lines):
            reason = '同一采购单的供应商或币别不一致（含供应商编码、货币编码）'
        elif db.execute('SELECT 1 FROM erp_purchase_orders_v2 WHERE order_no=?', (first['order_no'],)).fetchone():
            reason = '采购单号已存在，不能重复导入'
        if reason:
            errors.append(dict(row=first['source_row'], order_no=first['order_no'], reason=reason))
    invalid = {row['order_no'].casefold() for row in errors}
    eligible = 0 if any(not row['order_no'] for row in errors) else sum(key not in invalid for key in groups)
    for row in items:
        row['importable'] = eligible > 0 and row['order_no'].casefold() not in invalid
    return dict(items=items, errors=errors, eligible_count=eligible, order_count=len(groups))


def commit_purchase(db, parsed, actor_id):
    """Caller holds BEGIN IMMEDIATE; product/state checks are repeated before insertion."""
    current = preview_purchase(db, parsed)
    failures = current['errors']
    if any(not row['order_no'] for row in failures):
        return dict(imported=[], failures=failures + [dict(row='', order_no='', reason='存在无法归属采购单的错误行，本次未导入')])
    invalid = {row['order_no'].casefold() for row in failures}
    groups = defaultdict(list)
    for row in current['items']:
        groups[row['order_no'].casefold()].append(row)
    imported, orders = [], []
    for key, lines in groups.items():
        if key in invalid:
            continue
        first = lines[0]
        db.execute('SAVEPOINT purchase_contract')
        try:
            snapshot = first.get('supplier_snapshot') or {}
            currency_snapshot = first.get('currency_snapshot')
            identifier = _insert_order(db, order_no=first['order_no'], supplier=first['supplier'], currency=first['currency'], lines=lines, actor_id=actor_id,
                supplier_id=snapshot.get('id'), contract=snapshot.get('contract'), currency_id=currency_snapshot['id'] if currency_snapshot else None, currency_snapshot=currency_snapshot)
            _log(db, 'purchase', identifier, '模板导入', actor_id)
            db.execute('RELEASE purchase_contract')
            imported.append(first['order_no'])
            orders.append(dict(id=identifier, order_no=first['order_no']))
        except (ValueError, sqlite3.IntegrityError) as exc:
            db.execute('ROLLBACK TO purchase_contract')
            db.execute('RELEASE purchase_contract')
            failures.append(dict(row=first['source_row'], order_no=first['order_no'], reason='单号重复或关联资料无效' if isinstance(exc, sqlite3.IntegrityError) else str(exc)))
    return dict(imported=imported, orders=orders, failures=failures)
