"""Supplier identity and commercial snapshots for purchase drafts."""

SUPPLIER_FIELDS = {
    'supplier_contact': 'contact_name', 'supplier_phone': 'phone',
    'supplier_address': 'address', 'payment_terms': 'payment_terms',
}


def initialize_schema(db):
    if 'supplier_id' not in {r[1] for r in db.execute('PRAGMA table_info(erp_purchase_orders_v2)')}:
        db.execute('ALTER TABLE erp_purchase_orders_v2 ADD COLUMN supplier_id INTEGER REFERENCES erp_basic_records_v2(id)')
    db.execute('CREATE INDEX IF NOT EXISTS erp_purchase_supplier_v2 ON erp_purchase_orders_v2(supplier_id)')


def supplier_choices(db):
    # Purchase viewers need only the supplier fields used to prepare a contract.
    return [dict(row) for row in db.execute("SELECT id,code,name,contact_name,phone,address,payment_terms FROM erp_basic_records_v2 WHERE kind='supplier' AND active=1 ORDER BY code,id")]


def resolve_supplier(db, supplier_id, name, contract, *, order=None):
    """None keeps a legacy caller's association; an empty string explicitly unlinks.

    Only a new selection takes master defaults. Saving the same identity never
    refreshes an existing contract, even after the master is renamed or disabled.
    Explicit contract values remain editable snapshots, including empty values.
    """
    old_id = order['supplier_id'] if order else None
    if supplier_id is None:
        supplier_id = old_id
        if old_id and str(name or '').strip() != order['supplier']:
            raise ValueError('请先切换供应商资料，或选择手工填写后修改供应商名称')
    if supplier_id in (None, ''):
        return None, name, dict(contract or {})
    raw = str(supplier_id)
    if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
        raise ValueError('供应商资料无效，请重新选择')
    identifier = int(raw)
    supplier = db.execute("SELECT * FROM erp_basic_records_v2 WHERE id=? AND kind='supplier'", (identifier,)).fetchone()
    if not supplier or (not supplier['active'] and identifier != old_id):
        raise ValueError('供应商不存在或已停用，请重新选择')
    if identifier == old_id:
        return identifier, order['supplier'], dict(contract or {})
    values = {key: supplier[field] for key, field in SUPPLIER_FIELDS.items()}
    values.update(contract or {})
    return identifier, supplier['name'], values
