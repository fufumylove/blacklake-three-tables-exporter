"""Purchase-linked payment documents and transaction-safe settlement totals."""
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
from zoneinfo import ZoneInfo

from .amounts import gross_amount
from .sales_store import connect

KINDS = {'payment': '付款单', 'prepayment': '预付款单'}
TEXT_FIELDS = {'account': '付款账户', 'payment_method': '付款方式', 'reference': '付款流水号', 'notes': '备注'}


def initialize_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS erp_purchase_payments_v2 (
            id INTEGER PRIMARY KEY,
            doc_no TEXT NOT NULL COLLATE NOCASE UNIQUE,
            kind TEXT NOT NULL CHECK(kind IN ('payment','prepayment')),
            order_id INTEGER NOT NULL REFERENCES erp_purchase_orders_v2(id),
            supplier TEXT NOT NULL, currency TEXT NOT NULL,
            paid_on TEXT NOT NULL, amount TEXT NOT NULL,
            account TEXT NOT NULL DEFAULT '', payment_method TEXT NOT NULL DEFAULT '',
            reference TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '未审核', revision INTEGER NOT NULL DEFAULT 0,
            request_token TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
            created_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS erp_purchase_payments_order ON erp_purchase_payments_v2(order_id,status);
    """)


def payment_summary(db, order_id):
    total = sum((gross_amount(row['quantity'], row['tax_price']) for row in db.execute(
        'SELECT quantity,tax_price FROM erp_purchase_lines_v2 WHERE order_id=?', (order_id,))), Decimal('0.00'))
    documents = [dict(row) for row in db.execute(
        "SELECT * FROM erp_purchase_payments_v2 WHERE order_id=? AND status!='已删除' ORDER BY id DESC", (order_id,))]
    approved = {kind: Decimal('0.00') for kind in KINDS}
    pending = Decimal('0.00')
    for doc in documents:
        if doc['status'] == '已审核':
            approved[doc['kind']] += Decimal(doc['amount'])
        else:
            pending += Decimal(doc['amount'])
    paid = sum(approved.values(), Decimal('0.00'))
    return dict(total=total, prepayment=approved['prepayment'], payment=approved['payment'],
                paid=paid, remaining=total-paid, pending=pending, documents=documents)


def check_order_payment_changes(db, order_id, *, supplier, currency, supplier_id, currency_id):
    """Run within the order's write transaction, after its new lines are saved."""
    summary = payment_summary(db, order_id)
    order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (order_id,)).fetchone()
    identity = (supplier, currency, supplier_id, currency_id)
    current = tuple(order[key] for key in ('supplier', 'currency', 'supplier_id', 'currency_id'))
    if summary['documents'] and identity != current:
        raise ValueError('采购订单已关联付款单据，请先处理关联单据后再更换供应商或币别')
    if summary['total'] < summary['paid']:
        raise ValueError('订单金额不能低于已审核付款及预付款合计')


def _fields(values):
    try:
        amount = Decimal(str(values.get('amount', '')).strip())
    except InvalidOperation:
        raise ValueError('请填写有效付款金额') from None
    if not amount.is_finite() or not 0 < amount <= Decimal('999999999999.99'):
        raise ValueError('付款金额须大于零且不超过 999999999999.99')
    if amount != amount.quantize(Decimal('0.01')):
        raise ValueError('付款金额最多保留两位小数')
    paid_on = str(values.get('paid_on', '')).strip()
    try:
        if date.fromisoformat(paid_on).isoformat() != paid_on:
            raise ValueError()
    except ValueError:
        raise ValueError('请填写有效付款日期') from None
    result = dict(amount=format(amount, '.2f'), paid_on=paid_on)
    for field, label in TEXT_FIELDS.items():
        text = str(values.get(field, '')).strip()
        if len(text) > 500:
            raise ValueError(f'{label}最多 500 字')
        result[field] = text
    return result


def _source(db, order_id):
    row = db.execute("SELECT * FROM erp_purchase_orders_v2 WHERE id=? AND status!='已删除'", (order_id,)).fetchone()
    if row is None:
        raise ValueError('采购订单不存在或已删除')
    return row


def create_payment(path, *, kind, order_id, source_revision, values, request_token, actor_id):
    from .inventory_store import initialize, _log
    if kind not in KINDS:
        raise ValueError('付款单类型无效')
    if not request_token or len(request_token) > 100:
        raise ValueError('提交标识无效，请刷新后重试')
    fields = _fields(values)
    payload = dict(kind=kind, order_id=order_id, source_revision=source_revision, **fields)
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    initialize(path)
    with closing(connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT * FROM erp_purchase_payments_v2 WHERE request_token=?', (request_token,)).fetchone()
        if previous:
            if previous['request_hash'] != fingerprint or previous['created_by'] != actor_id:
                raise ValueError('该提交已处理，请刷新后重新操作')
            return previous['id']
        order = _source(db, order_id)
        if order['revision'] != source_revision:
            raise ValueError('采购订单已变化，请刷新后核对金额')
        summary = payment_summary(db, order_id)
        if Decimal(fields['amount']) > summary['remaining']:
            raise ValueError('付款金额超过订单剩余应付金额')
        prefix = ('FKD' if kind == 'payment' else 'YFKD') + datetime.now(ZoneInfo('Asia/Shanghai')).strftime('-%Y%m%d-')
        last = db.execute('SELECT doc_no FROM erp_purchase_payments_v2 WHERE doc_no LIKE ? ORDER BY id DESC LIMIT 1', (prefix+'%',)).fetchone()
        number = int(last['doc_no'].rsplit('-', 1)[1]) + 1 if last else 1
        doc_no = f'{prefix}{number:05d}'
        cursor = db.execute('''INSERT INTO erp_purchase_payments_v2
            (doc_no,kind,order_id,supplier,currency,paid_on,amount,account,payment_method,reference,notes,request_token,request_hash,created_by)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (doc_no,kind,order_id,order['supplier'],order['currency'],fields['paid_on'],fields['amount'],
             fields['account'],fields['payment_method'],fields['reference'],fields['notes'],request_token,fingerprint,actor_id))
        _log(db, 'purchase_payment', cursor.lastrowid, '新增'+KINDS[kind], actor_id)
        return cursor.lastrowid


def change_payment(path, doc_id, *, action, expected_revision, actor_id, values=None):
    from .inventory_store import initialize, _log
    if action not in {'保存', '审核', '反审核', '删除'}:
        raise ValueError('付款单操作无效')
    initialize(path)
    with closing(connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        doc = db.execute('SELECT * FROM erp_purchase_payments_v2 WHERE id=?', (doc_id,)).fetchone()
        if not doc or doc['revision'] != expected_revision:
            raise ValueError('付款单据已变化，请刷新后重试')
        required_status = '已审核' if action == '反审核' else '未审核'
        if doc['status'] != required_status:
            raise ValueError('当前单据状态不允许此操作')
        _source(db, doc['order_id'])
        if action == '保存':
            fields = _fields(values or {})
            if Decimal(fields['amount']) > payment_summary(db, doc['order_id'])['remaining']:
                raise ValueError('付款金额超过订单剩余应付金额')
            db.execute('''UPDATE erp_purchase_payments_v2 SET paid_on=?,amount=?,account=?,payment_method=?,reference=?,notes=?,revision=revision+1 WHERE id=?''',
                       (*[fields[key] for key in ('paid_on','amount','account','payment_method','reference','notes')], doc_id))
        else:
            if action == '审核' and Decimal(doc['amount']) > payment_summary(db, doc['order_id'])['remaining']:
                raise ValueError('付款金额超过订单剩余应付金额，请核对其他付款单据')
            status = {'审核': '已审核', '反审核': '未审核', '删除': '已删除'}[action]
            db.execute('UPDATE erp_purchase_payments_v2 SET status=?,revision=revision+1 WHERE id=?', (status, doc_id))
        _log(db, 'purchase_payment', doc_id, action, actor_id)
