"""Minimal product categories, numbering and optional purchasing defaults."""
import re
from decimal import Decimal, InvalidOperation

CATEGORIES = dict(A='面料', B='棉', C='衬里', CP='成品', D='织带、绳子、松紧带、魔术贴',
                  DA='织带', DB='包边带', DC='松紧带', DD='魔术贴', DE='绳子及其他',
                  E='拉链、拉头', EA='拉链', EB='拉头', F='线', G='包材', H='纸板',
                  K='外箱', M='扣具', P='外协', PP='配件', S='其他支出', SPFL00001='原材料', X='洗标吊牌套卡彩卡', Y='生产工具')
PRICE_FIELDS = [('price', '采购价'), ('max_purchase_price', '最高采购价'), ('reference_cost', '参考成本'),
                ('delivery_price', '配送价'), ('wholesale_price', '批发价'), ('retail_price', '零售价'),
                ('min_sale_price', '最低销售价')]
UNIT_FIELDS = [('multi_unit', '启用多单位', 'text', 1)] + [
    field for i in range(1, 4) for field in [(f'alt_unit_{i}', f'辅助单位{i}', 'text', 160),
                                          (f'alt_ratio_{i}', f'换算比例{i}', 'text', 32)]] + [
    (key, label, 'text', 160) for key, label in [('purchase_unit', '采购单位'), ('sale_unit', '销售单位'), ('stock_unit', '库存单位')]]
FIELDS = [('category', '商品类别', 'product_category', 40), ('specification', '规格型号', 'text', 500)] + [
    (key, label, 'product_price', 32) for key, label in PRICE_FIELDS] + [
    ('default_warehouse_id', '默认仓库', 'product_relation', None),
    ('supplier_id', '默认供应商', 'product_relation', None), ('buyer_id', '采购员', 'product_relation', None),
    ('stock_days', '备货天数', 'text', 9)] + UNIT_FIELDS
RELATIONS = {'default_warehouse_id': ('erp_warehouses_v2', None),
             'buyer_id': ('erp_basic_records_v2', 'employee'), 'supplier_id': ('erp_basic_records_v2', 'supplier')}


def initialize_schema(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_products_v2'").fetchone():
        return
    db.execute('CREATE TABLE IF NOT EXISTS erp_product_images_v2 (product_id INTEGER PRIMARY KEY REFERENCES erp_products_v2(id), data BLOB NOT NULL)')
    columns = {r[1] for r in db.execute('PRAGMA table_info(erp_products_v2)')}
    for key, *_ in FIELDS:
        if key not in columns:
            declaration = 'INTEGER' if key in RELATIONS else "TEXT NOT NULL DEFAULT ''"
            db.execute(f'ALTER TABLE erp_products_v2 ADD COLUMN {key} {declaration}')


def next_code(db, category):
    if category not in CATEGORIES:
        raise ValueError('请选择商品类别')
    if category == 'CP':
        return ''
    numbers = []
    for row in db.execute('SELECT code FROM erp_products_v2'):
        match = re.fullmatch(re.escape(category) + r'([0-9]+)', row['code'], re.I)
        if match:
            numbers.append(match[1])
    width = max([len(n) for n in numbers], default=5)
    return category + str(max([0] + [int(n) for n in numbers]) + 1).zfill(width)


def choices(db, key):
    table, kind = RELATIONS[key]
    return [dict(r) for r in db.execute(f'SELECT id,code,name,active FROM {table}' + (' WHERE kind=?' if kind else '') + ' ORDER BY code', [kind] if kind else [])]


def validate(db, values, current=None):
    current = dict(current or {})
    result = {key: values.get(key, current.get(key, None if key in RELATIONS else '')) for key, *_ in FIELDS}
    category = str(result['category'] or '').strip()
    if category not in CATEGORIES and not (current and not category and not current.get('category')):
        raise ValueError('请选择商品类别')
    result['category'] = category
    for key, label in PRICE_FIELDS:
        value = str(result[key] or '').strip()
        if value:
            try:
                number = Decimal(value)
                if not number.is_finite() or number < 0 or len(value) > 32:
                    raise ValueError()
            except (InvalidOperation, ValueError):
                raise ValueError(f'{label}须为非负数字') from None
        result[key] = value
    result['specification'] = str(result['specification'] or '').strip()
    if len(result['specification']) > 500:
        raise ValueError('规格型号不能超过500字符')
    days = str(result['stock_days'] or '').strip()
    if days and (not re.fullmatch(r'[0-9]{1,9}', days)):
        raise ValueError('备货天数须为非负整数')
    result['stock_days'] = days
    enabled = str(result['multi_unit']) == '1'
    result['multi_unit'] = '1' if enabled else ''
    base = str(values.get('unit', current.get('unit', '')) or '').strip()
    unit_id = values.get('unit_id', current.get('unit_id'))
    if unit_id:
        from .product_unit import resolve_unit
        base = resolve_unit(db, unit_id, base, product=current or None)['unit']
    available = {base}
    for i in range(1, 4):
        key, ratio_key = f'alt_unit_{i}', f'alt_ratio_{i}'
        name, ratio = str(result[key] or '').strip(), str(result[ratio_key] or '').strip()
        if enabled and (name or ratio):
            if not name or len(name) > 160 or name in available:
                raise ValueError('辅助单位须填写且不能与基本单位或其他辅助单位重复')
            try:
                number = Decimal(ratio)
                if not number.is_finite() or number <= 0 or len(ratio) > 32:
                    raise ValueError()
            except (InvalidOperation, ValueError):
                raise ValueError('单位换算比例须为大于0的数字') from None
            available.add(name)
        result[key], result[ratio_key] = (name, ratio) if enabled else ('', '')
    if enabled and len(available) == 1:
        raise ValueError('启用多单位后请至少填写一个辅助单位及换算比例')
    for key in ('purchase_unit', 'sale_unit', 'stock_unit'):
        value = str(result[key] or '').strip() if enabled else ''
        if value and value not in available:
            raise ValueError('采购、销售和库存单位须从已设置的单位中选择')
        result[key] = value
    for key in RELATIONS:
        raw = result[key]
        try:
            identifier = int(raw) if raw not in (None, '') else None
        except (ValueError, TypeError):
            raise ValueError('请选择有效的仓库、采购员或供应商') from None
        if identifier is not None:
            row = next((r for r in choices(db, key) if r['id'] == identifier), None)
            if not row or (not row['active'] and identifier != current.get(key)):
                raise ValueError('所选仓库、采购员或供应商不存在或已停用')
        result[key] = identifier
    return result


def decorate(db, item):
    for key in RELATIONS:
        if item.get(key):
            row = next((r for r in choices(db, key) if r['id'] == item[key]), None)
            item[key + '_label'] = f"{row['code']} · {row['name']}" if row else '资料不可用'
    return item
