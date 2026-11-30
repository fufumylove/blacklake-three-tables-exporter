"""Allowlisted, parameterized column filters shared by list rows and totals."""
from decimal import Decimal, InvalidOperation

from .amounts import gross_amount

HEADER_FIELDS = ('order_on', 'order_no', 'po_number', 'customer_code', 'customer_name', 'status', 'currency')
LINE_FIELDS = ('product_code', 'product_name', 'purchaser', 'unit', 'quantity', 'tax_price', 'tax_rate', 'delivery_on')
COLUMNS = {**{key: 'o.' + key for key in HEADER_FIELDS}, **{key: 'l.' + key for key in LINE_FIELDS},
           'gross_amount': 'erp_gross(l.quantity,l.tax_price)'}
NUMERIC = {'quantity', 'tax_price', 'tax_rate', 'gross_amount'}
OPERATORS = {'contains', 'not_contains', 'eq', 'ne', 'starts', 'ends', 'empty', 'not_empty'}


def column_filters_from(values):
    allowed = {'cf_' + key + suffix for key in COLUMNS for suffix in ('_op', '_value')}
    if any(str(key).startswith('cf_') and key not in allowed for key in values):
        raise ValueError('筛选列无效')
    result = {}
    for key in COLUMNS:
        op_key, value_key = 'cf_' + key + '_op', 'cf_' + key + '_value'
        op = str(values.get(op_key, '')).strip()
        value = str(values.get(value_key, '')).strip()
        if not op:
            if value:
                raise ValueError('请选择列筛选条件')
            continue
        if op not in OPERATORS:
            raise ValueError('列筛选条件无效')
        if len(value) > 160:
            raise ValueError('列筛选内容不能超过160个字符')
        if op in ('empty', 'not_empty'):
            value = ''
        elif not value:
            raise ValueError('请输入列筛选内容')
        if key in NUMERIC and op in ('eq', 'ne'):
            try:
                number = Decimal(value.replace(',', ''))
                if not number.is_finite() or abs(number) > Decimal('1e30') or number.as_tuple().exponent < -12:
                    raise InvalidOperation
            except InvalidOperation as exc:
                raise ValueError('数量、单价、税率和金额的等于条件须输入有效数字') from exc
            value = str(number)
        result[op_key], result[value_key] = op, value
    return result


def _matches(value, op, needle, numeric):
    text = '' if value is None else str(value).strip()
    if op == 'empty':
        return not text
    if op == 'not_empty':
        return bool(text)
    if numeric and op in ('eq', 'ne'):
        equal = bool(text) and Decimal(text) == Decimal(needle)
        return equal if op == 'eq' else not equal
    text, needle = text.casefold(), needle.casefold()
    if op == 'contains':
        return needle in text
    if op == 'not_contains':
        return needle not in text
    if op == 'eq':
        return text == needle
    if op == 'ne':
        return text != needle
    if op == 'starts':
        return text.startswith(needle)
    return text.endswith(needle)


def apply_column_filters(db, filters, clauses, args):
    active = [(key, filters.get('cf_' + key + '_op')) for key in COLUMNS if filters.get('cf_' + key + '_op')]
    if not active:
        return
    db.create_function('erp_column_matches', 4, _matches, deterministic=True)
    db.create_function('erp_gross', 2, lambda qty, price: str(gross_amount(qty, price)), deterministic=True)
    for key, op in active:
        clauses.append('erp_column_matches(' + COLUMNS[key] + ',?,?,?)=1')
        args.extend((op, filters.get('cf_' + key + '_value', ''), int(key in NUMERIC)))
