"""Structured fields shared by master editors, lists, history and printouts."""
import re
from .currency_defaults import DEFAULTS, validate as validate_currency


from . import product_fields

FIELDS = {
    'product': product_fields.FIELDS,
    'supplier': [('contact_name', '联系人', 'text', 80),
                 ('phone', '联系电话', 'tel', 80), ('email', '电子邮箱', 'email', 160),
                 ('address', '联系地址', 'text', 300), ('tax_number', '税号', 'text', 80),
                 ('payment_terms', '结算条款', 'textarea', 500)],
    'department': [('parent_id', '上级部门', 'department', None)],
    'employee': [('department_id', '所属部门', 'department', None),
                 ('job_title', '职务', 'text', 80), ('phone', '联系电话', 'tel', 80),
                 ('email', '电子邮箱', 'email', 160)],
    'currency': [('amount_precision', '金额小数位', 'number', 1),
                 ('price_precision', '单价小数位', 'number', 1),
                 ('description', '描述', 'text', 160), ('symbol', '货币符号', 'text', 16),
                 ('display_format', '显示格式', 'choice', 32), ('show_symbol', '显示货币符号', 'choice', 1),
                 ('rate_type', '汇率类型', 'choice', 16), ('exchange_rate', '汇率', 'number', 32),
                 ('conversion_method', '折算方式', 'choice', 40), ('english_name', '英文名称', 'text', 160)],
    'unit': [('symbol', '单位符号', 'text', 16), ('english_name', '英文名称', 'text', 160)],
}
FIELD_LABELS = {key: label for fields in FIELDS.values() for key, label, *_ in fields}


def initialize_schema(db):
    columns = {r[1] for r in db.execute('PRAGMA table_info(erp_basic_records_v2)')}
    product_fields.initialize_schema(db)
    for key in {key for kind, fields in FIELDS.items() if kind != 'product' for key, *_ in fields}:
        if key not in columns:
            declaration = ('INTEGER REFERENCES erp_basic_records_v2(id)' if key.endswith('_id')
                           else "TEXT NOT NULL DEFAULT ''")
            if key in DEFAULTS:
                declaration = "TEXT NOT NULL DEFAULT '" + DEFAULTS[key] + "'"
            db.execute(f'ALTER TABLE erp_basic_records_v2 ADD COLUMN {key} {declaration}')
    db.execute('CREATE INDEX IF NOT EXISTS erp_master_parent_v2 ON erp_basic_records_v2(parent_id)')
    db.execute('CREATE INDEX IF NOT EXISTS erp_master_department_v2 ON erp_basic_records_v2(department_id)')


def validate_fields(db, kind, values, current=None):
    """Only accept the fields of this family, without replacing omitted legacy data."""
    if kind == 'product':
        return product_fields.validate(db, values, current)
    current = dict(current or {})
    result = {}
    for key, label, field_type, limit in FIELDS.get(kind, []):
        raw = values.get(key, current.get(key, DEFAULTS.get(key, '') if kind == 'currency' else ''))
        if field_type == 'department':
            try:
                identifier = int(raw) if raw not in ('', None) else None
            except (ValueError, TypeError):
                raise ValueError(f'{label}无效，请重新选择') from None
            if identifier is not None:
                row = db.execute("SELECT * FROM erp_basic_records_v2 WHERE id=? AND kind='department'", (identifier,)).fetchone()
                if not row or (not row['active'] and identifier != current.get(key)):
                    raise ValueError(f'{label}不存在或已停用，请重新选择')
                if key == 'parent_id':
                    seen = {current['id']} if 'id' in current else set()
                    ancestor = row
                    while ancestor:
                        if ancestor['id'] in seen:
                            raise ValueError('上级部门不能是本部门或下级部门')
                        seen.add(ancestor['id'])
                        if not ancestor['parent_id']:
                            break
                        ancestor = db.execute("SELECT * FROM erp_basic_records_v2 WHERE id=? AND kind='department'", (ancestor['parent_id'],)).fetchone()
                        if ancestor is None:
                            raise ValueError('部门层级资料无效，请先维护上级部门')
            result[key] = identifier
        else:
            value = str(raw or '').strip()
            if len(value) > limit:
                raise ValueError(f'{label}不能超过{limit}字符')
            if field_type == 'email' and value and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
                raise ValueError('电子邮箱格式不正确')
            if kind == 'currency':
                value = validate_currency(key, value, label)
            result[key] = value
    return result


def field_text(item, key):
    if key == 'multi_unit':
        return '是' if item.get(key) == '1' else '否'
    if key == 'category':
        return product_fields.CATEGORIES.get(item.get(key), item.get(key, ''))
    if key.endswith('_id'):
        return item.get(key + '_label', '')
    return item.get(key, '') or ''


def decorate_record(db, item):
    item = dict(item)
    for key in ('parent_id', 'department_id'):
        if item.get(key):
            row = db.execute("SELECT code,name,active FROM erp_basic_records_v2 WHERE id=? AND kind='department'", (item[key],)).fetchone()
            item[key + '_label'] = (f"{row['code']} · {row['name']}" + ('（已停用）' if not row['active'] else '')) if row else f"资料不可用（{item[key]}）"
    return product_fields.decorate(db, item)
