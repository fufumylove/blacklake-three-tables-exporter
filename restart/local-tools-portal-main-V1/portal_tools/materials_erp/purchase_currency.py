"""Explicit currency identities with immutable purchase-order display snapshots."""
from .purchase_contract import decode


def initialize_schema(db):
    columns = {r[1] for r in db.execute('PRAGMA table_info(erp_purchase_orders_v2)')}
    if 'currency_id' not in columns:
        db.execute('ALTER TABLE erp_purchase_orders_v2 ADD COLUMN currency_id INTEGER REFERENCES erp_basic_records_v2(id)')
    if 'currency_json' not in columns:
        db.execute("ALTER TABLE erp_purchase_orders_v2 ADD COLUMN currency_json TEXT NOT NULL DEFAULT '{}'")


def currency_choices(db):
    return [dict(row) for row in db.execute("SELECT id,code,name,symbol FROM erp_basic_records_v2 WHERE kind='currency' AND active=1 ORDER BY code,id")]


def resolve_currency(db, currency_id, value, *, order=None):
    old_id = order['currency_id'] if order else None
    if currency_id is None:
        currency_id = old_id
        if old_id and str(value or '').strip() != order['currency']:
            raise ValueError('请先切换货币资料，或选择手工填写后修改币别')
    if currency_id in (None, ''):
        return None, value, {}
    raw = str(currency_id)
    if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
        raise ValueError('货币资料无效，请重新选择')
    identifier = int(raw)
    if identifier == old_id:
        # Never rewrite an existing commercial document from current master data.
        return identifier, order['currency'], decode(order['currency_json'])
    record = db.execute("SELECT id,code,name,symbol FROM erp_basic_records_v2 WHERE id=? AND kind='currency' AND active=1", (identifier,)).fetchone()
    if not record:
        raise ValueError('货币不存在或已停用，请重新选择')
    snapshot = dict(record)
    return identifier, record['code'], snapshot
