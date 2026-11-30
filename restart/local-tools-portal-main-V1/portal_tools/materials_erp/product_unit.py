"""Explicit product units without reinterpreting historical quantities."""
import json


def initialize_schema(db):
    columns = {r[1] for r in db.execute('PRAGMA table_info(erp_products_v2)')}
    if 'unit_id' not in columns:
        db.execute('ALTER TABLE erp_products_v2 ADD COLUMN unit_id INTEGER REFERENCES erp_basic_records_v2(id)')
    if 'unit_json' not in columns:
        db.execute("ALTER TABLE erp_products_v2 ADD COLUMN unit_json TEXT NOT NULL DEFAULT '{}'")


def unit_choices(db):
    return [dict(r) for r in db.execute("SELECT id,code,name,symbol FROM erp_basic_records_v2 WHERE kind='unit' AND active=1 ORDER BY code,id")]


def resolve_unit(db, unit_id, value, *, product=None):
    old_id = product['unit_id'] if product else None
    if unit_id is None:
        unit_id = old_id
        if old_id and str(value or '').strip() != product['unit']:
            raise ValueError('请先切换计量单位资料，或选择手工填写后修改单位')
    if unit_id in (None, ''):
        value = str(value or '').strip()
        if not value or len(value) > 160:
            raise ValueError('单位不能为空且不能超过160字符')
        return dict(unit_id=None, unit=value, unit_json='{}')
    raw = str(unit_id)
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 18 or int(raw) <= 0:
        raise ValueError('计量单位资料无效，请重新选择')
    identifier = int(raw)
    if identifier == old_id:
        return dict(unit_id=identifier, unit=product['unit'], unit_json=product['unit_json'])
    row = db.execute("SELECT id,code,name,symbol,english_name FROM erp_basic_records_v2 WHERE id=? AND kind='unit' AND active=1", (identifier,)).fetchone()
    if not row:
        raise ValueError('计量单位不存在或已停用，请重新选择')
    return dict(unit_id=identifier, unit=row['name'], unit_json=json.dumps(dict(row), ensure_ascii=False))
