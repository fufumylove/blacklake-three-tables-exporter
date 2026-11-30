"""Idempotent Q8 order projection; protected and locally edited orders fail closed."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import json
import sqlite3

from .sales_store import connect
from .inventory_store import initialize as initialize_erp

TABLES = {'sales': ('sales_orders_v2', 'sales_order_lines_v2'),
          'purchase': ('erp_purchase_orders_v2', 'erp_purchase_lines_v2')}


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)


def digest(value):
    return hashlib.sha256(packed(value).encode()).hexdigest()


def initialize(path):
    initialize_erp(path)
    with connect(path) as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS erp_q8_links (
          kind TEXT NOT NULL, source_id TEXT NOT NULL, order_id INTEGER NOT NULL,
          source_hash TEXT NOT NULL, target_hash TEXT NOT NULL,
          PRIMARY KEY(kind,source_id), UNIQUE(kind,order_id));
        CREATE TABLE IF NOT EXISTS erp_q8_issues (
          kind TEXT NOT NULL, source_id TEXT NOT NULL, order_no TEXT NOT NULL,
          order_id INTEGER, reason TEXT NOT NULL, source_json TEXT NOT NULL,
          run_id TEXT NOT NULL, resolved INTEGER NOT NULL DEFAULT 0,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY(kind,source_id));
        CREATE TABLE IF NOT EXISTS erp_q8_runs (
          run_id TEXT PRIMARY KEY, summary_json TEXT NOT NULL,
          completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        ''')


def fingerprint(db, kind, order_id):
    header, lines = TABLES[kind]
    row = db.execute(f'SELECT * FROM {header} WHERE id=?', (order_id,)).fetchone()
    return digest([dict(row), [dict(r) for r in db.execute(f'SELECT * FROM {lines} WHERE order_id=? ORDER BY id', (order_id,))]])


def protected(db, kind, row):
    if row['status'] != '未审核' or (kind == 'sales' and row['deleted']):
        return 'ERP 订单已审核或已删除，保留原单据，请核对畅想变更'
    line_table = TABLES[kind][1]
    column = 'sales_line_id' if kind == 'sales' else 'purchase_line_id'
    if db.execute(f'SELECT 1 FROM erp_inventory_lines_v2 i JOIN {line_table} l ON l.id=i.{column} WHERE l.order_id=? LIMIT 1', (row['id'],)).fetchone():
        return 'ERP 订单已有关联出入库单，保留原单据，请核对畅想变更'
    if kind == 'sales' and db.execute('SELECT 1 FROM erp_production_tasks_v2 t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id WHERE l.order_id=? LIMIT 1', (row['id'],)).fetchone():
        return 'ERP 订单已有关联生产任务，保留原单据，请核对畅想变更'
    if kind == 'purchase':
        if db.execute('SELECT 1 FROM erp_purchase_lines_v2 WHERE order_id=? AND production_task_id IS NOT NULL LIMIT 1', (row['id'],)).fetchone():
            return 'ERP 采购单已关联生产任务，保留原单据'
        if db.execute("SELECT 1 FROM erp_purchase_payments_v2 WHERE order_id=? AND status!='已删除' LIMIT 1", (row['id'],)).fetchone():
            return 'ERP 采购单已有付款记录，保留原单据，请核对畅想变更'
    return ''


def text(value, label, required=True, limit=160):
    value = str(value or '').strip()
    if (required and not value) or len(value) > limit:
        raise ValueError(label+'为空或超长，需要核对')
    return value


def day(value, required=False):
    value = str(value or '')[:10]
    if not value and not required:
        return ''
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError('畅想日期无效，需要核对') from None


def number(value, positive=False):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n < 0 or (positive and n == 0) or n > Decimal('999999999999'):
            raise InvalidOperation
        n = n.normalize()
        if n.as_tuple().exponent < -6:
            raise InvalidOperation
        return format(n, 'f')
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('畅想数量或单价无效，需要核对') from None


def normalize(kind, header, lines):
    sales = kind == 'sales'
    prefix = 'Sales' if sales else 'Purchase'
    if header.get(prefix+'OrderStatus') == '已作废':
        raise ValueError('畅想订单已作废，请核对；ERP 不自动删除或反审核')
    out = dict(order_no=text(header.get(prefix+'OrderNo'), '订单号'),
               order_on=day(header.get('OrderDate'), True),
               currency=text(header.get('Currency' if sales else 'PurchaseCurrency'), '币别'),
               notes=text(header.get('Remark'), '备注', False, 10000))
    if sales:
        out.update(customer_code=text(header.get('CustomerNo'), '客户编号'),
                   customer_name=text(header.get('CustomerShortName'), '客户名称'),
                   po_number=text(header.get('CustomerContractNo'), '客户合同号', False))
    else:
        out.update(supplier_code=text(header.get('SupplierNo'), '供应商编号'),
                   supplier=text(header.get('SupplierShortName'), '供应商名称'))
    if not lines or len(lines) > 500:
        raise ValueError('畅想订单明细为空或超过 500 行，需要核对')
    if len({r['rid'] for r in lines}) != len(lines):
        raise ValueError('畅想明细标识重复，需要核对')
    out['lines'] = []
    for r in sorted(lines, key=lambda r: (Decimal(str(r.get('sort_id') or 0)), r['rid'])):
        out['lines'].append(dict(source_id=r['rid'], product_code=text(r.get('ItemNo'), '商品编号'),
            product_name=text(r.get('CHNItemName') or r.get('ENGItemName'), '商品名称'),
            unit=text(r.get('Unit'), '计量单位'), quantity=number(r.get('OrderQty'), True),
            tax_price=number(r.get('SalesPrice' if sales else 'PurchasePrice')),
            delivery_on=day(r.get('DeliveryDate') or header.get('DeliveryDate')),
            specification=text(r.get('CHNSpecification'), '规格', False, 10000)))
    return out


def product(db, line):
    r = db.execute('SELECT * FROM erp_products_v2 WHERE code=? COLLATE NOCASE', (line['product_code'],)).fetchone()
    if r:
        if not r['active'] or r['unit'].strip().casefold() != line['unit'].casefold():
            raise ValueError('商品 '+line['product_code']+' 已停用或计量单位不同，需要核对')
        return r['id']
    return db.execute("INSERT INTO erp_products_v2(code,name,unit) VALUES(?,?,?)",
                      (line['product_code'], line['product_name'], line['unit'])).lastrowid


def apply_order(db, kind, order, old, actor_id):
    header, lines_table = TABLES[kind]
    local_fields = {}
    if old and kind == 'sales':
        for r in db.execute('SELECT product_code,tax_rate,purchaser FROM sales_order_lines_v2 WHERE order_id=?',(old['id'],)):
            key=r['product_code'].casefold();value=(r['tax_rate'],r['purchaser'])
            if key in local_fields and local_fields[key]!=value:
                raise ValueError('同一商品有不同采购员或税率，无法自动保留，请核对')
            local_fields[key]=value
    # No approval, inventory movement, payment or source write is performed here.
    if kind == 'sales':
        columns = ['order_no','order_on','customer_code','customer_name','po_number','currency','notes']
        values = [order[k] for k in columns]
    else:
        supplier = db.execute("SELECT id,active FROM erp_basic_records_v2 WHERE kind='supplier' AND code=? COLLATE NOCASE", (order['supplier_code'],)).fetchone()
        if supplier and not supplier['active']:
            raise ValueError('供应商已停用，需要核对')
        supplier_id = supplier['id'] if supplier else db.execute("INSERT INTO erp_basic_records_v2(kind,code,name) VALUES('supplier',?,?)", (order['supplier_code'],order['supplier'])).lastrowid
        columns = ['order_no','supplier','currency','supplier_id','contract_json']
        contract = json.loads(old['contract_json'] or '{}') if old else {}
        contract.update(order_on=order['order_on'], document_notes=order['notes'])
        values = [order['order_no'],order['supplier'],order['currency'],supplier_id,packed(contract)]
    columns += ['currency_id','currency_json']
    values += [None,'{}']
    if old:
        order_id = old['id']
        db.execute(f'UPDATE {header} SET '+','.join(c+'=?' for c in columns)+',revision=revision+1 WHERE id=?', [*values,order_id])
        db.execute(f'DELETE FROM {lines_table} WHERE order_id=?', (order_id,))
    else:
        order_id = db.execute(f'INSERT INTO {header}('+','.join(columns)+',created_by) VALUES('+','.join('?' for _ in range(len(values)+1))+')', [*values,actor_id]).lastrowid
    for i, line in enumerate(order['lines'], 1):
        product_id = product(db,line)
        if kind == 'sales':
            rate,purchaser=local_fields.get(line['product_code'].casefold(),('0',''))
            db.execute('INSERT INTO sales_order_lines_v2(order_id,line_no,product_code,product_name,unit,quantity,tax_price,delivery_on,tax_rate,purchaser) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (order_id,i,line['product_code'],line['product_name'],line['unit'],line['quantity'],line['tax_price'],line['delivery_on'],rate,purchaser))
        else:
            snapshot = dict(code=line['product_code'],name=line['product_name'],unit=line['unit'],delivery_on=line['delivery_on'],specification=line['specification'])
            db.execute('INSERT INTO erp_purchase_lines_v2(order_id,product_id,quantity,tax_price,tax_rate,snapshot_json) VALUES(?,?,?,?,?,?)',
                       (order_id,product_id,line['quantity'],line['tax_price'],'0',packed(snapshot)))
    db.execute('INSERT INTO erp_operation_log_v2(entity,entity_id,action,actor_id) VALUES(?,?,?,?)',
               (kind,order_id,'畅想自动更新' if old else '畅想自动新增',actor_id))
    return order_id


def sync(path, data, run_id, actor_id=1):
    initialize(path)
    summary = Counter()
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        existing_run = db.execute('SELECT summary_json FROM erp_q8_runs WHERE run_id=?', (run_id,)).fetchone()
        if existing_run:
            return json.loads(existing_run[0])
        for kind in TABLES:
            source_table = 'salesorders' if kind == 'sales' else 'purchaseorders'
            number_key = 'SalesOrderNo' if kind == 'sales' else 'PurchaseOrderNo'
            grouped = defaultdict(list)
            for line in data[source_table+'line']:
                grouped[line['pid']].append(line)
            duplicate = Counter(str(h.get(number_key) or '').strip().casefold() for h in data[source_table])
            source_ids={h['rid'] for h in data[source_table]}
            summary[kind+'_orphan_lines']=sum(len(v) for k,v in grouped.items() if k not in source_ids)
            seen = set()
            for h in data[source_table]:
                ident = text(h['rid'], '源订单标识');seen.add(ident)
                no = str(h.get(number_key) or '').strip()
                raw = {'header':h, 'lines':sorted(grouped[ident],key=lambda r:r['rid'])}
                source_hash = digest(raw)
                link = db.execute('SELECT * FROM erp_q8_links WHERE kind=? AND source_id=?', (kind,ident)).fetchone()
                if link and link['source_hash'] == source_hash:
                    summary[kind+'_unchanged'] += 1
                    db.execute('UPDATE erp_q8_issues SET resolved=1 WHERE kind=? AND source_id=?', (kind,ident))
                    continue
                row = db.execute(f'SELECT * FROM {TABLES[kind][0]} WHERE '+('id=?' if link else 'order_no=? COLLATE NOCASE'), (link['order_id'] if link else no,)).fetchone()
                db.execute('SAVEPOINT order_sync')
                try:
                    if duplicate[no.casefold()] != 1:
                        raise ValueError('畅想订单号重复，无法唯一对应 ERP 订单')
                    normalized = normalize(kind,h,grouped[ident])
                    if link and not row:
                        raise ValueError('原 ERP 订单已移除，需要核对')
                    if row:
                        reason = protected(db,kind,row)
                        if reason:
                            raise ValueError(reason)
                        if link and link['target_hash'] != fingerprint(db,kind,row['id']):
                            raise ValueError('ERP 订单已有人工修改，保留本地内容，请核对畅想变更')
                        if not link and kind == 'sales' and row['customer_code'].casefold()!=normalized['customer_code'].casefold():
                            raise ValueError('同号 ERP 订单的客户不同，需要核对')
                        other = db.execute('SELECT source_id FROM erp_q8_links WHERE kind=? AND order_id=?', (kind,row['id'])).fetchone()
                        if other and other[0]!=ident:
                            raise ValueError('同号 ERP 订单已绑定另一畅想记录')
                    order_id = apply_order(db,kind,normalized,row,actor_id)
                    db.execute('INSERT OR REPLACE INTO erp_q8_links VALUES(?,?,?,?,?)', (kind,ident,order_id,source_hash,fingerprint(db,kind,order_id)))
                    db.execute('UPDATE erp_q8_issues SET resolved=1 WHERE kind=? AND source_id=?', (kind,ident))
                    db.execute('RELEASE order_sync')
                    summary[kind+('_updated' if row else '_created')] += 1
                except (ValueError,sqlite3.IntegrityError) as exc:
                    db.execute('ROLLBACK TO order_sync');db.execute('RELEASE order_sync')
                    reason = str(exc) if isinstance(exc,ValueError) else 'ERP 关联资料冲突，需要核对'
                    db.execute('''INSERT INTO erp_q8_issues(kind,source_id,order_no,order_id,reason,source_json,run_id)
                      VALUES(?,?,?,?,?,?,?) ON CONFLICT(kind,source_id) DO UPDATE SET
                      order_no=excluded.order_no,order_id=excluded.order_id,reason=excluded.reason,
                      source_json=excluded.source_json,run_id=excluded.run_id,resolved=0,updated_at=CURRENT_TIMESTAMP''',
                      (kind,ident,no,row['id'] if row else None,reason,packed(raw),run_id))
                    summary[kind+'_review'] += 1
            for link in db.execute('SELECT * FROM erp_q8_links WHERE kind=?',(kind,)).fetchall():
                if link['source_id'] not in seen:
                    row=db.execute(f'SELECT order_no FROM {TABLES[kind][0]} WHERE id=?',(link['order_id'],)).fetchone()
                    db.execute('''INSERT INTO erp_q8_issues(kind,source_id,order_no,order_id,reason,source_json,run_id)
                        VALUES(?,?,?,?,?,'{}',?) ON CONFLICT(kind,source_id) DO UPDATE SET
                        reason=excluded.reason,run_id=excluded.run_id,resolved=0,updated_at=CURRENT_TIMESTAMP''',
                        (kind,link['source_id'],row[0] if row else '',link['order_id'],'畅想记录已不存在，ERP 保留原单据，请核对',run_id))
                    summary[kind+'_review']+=1
        summary['run_id']=run_id
        db.execute('INSERT INTO erp_q8_runs(run_id,summary_json) VALUES(?,?)',(run_id,packed(summary)))
    return dict(summary)
