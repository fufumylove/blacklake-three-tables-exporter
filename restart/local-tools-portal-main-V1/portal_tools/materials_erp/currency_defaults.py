"""Currency master defaults; explicitly installed, never overwrite existing records."""
from decimal import Decimal, InvalidOperation

DEFAULTS = dict(amount_precision='2', price_precision='2', display_format='货币符号+数值',
                show_symbol='是', rate_type='浮动汇率', exchange_rate='1',
                conversion_method='原币 * 汇率 = 本位币')
CHOICES = dict(display_format=('货币符号+数值', '数值+货币符号'), show_symbol=('是', '否'),
               rate_type=('浮动汇率', '固定汇率'),
               conversion_method=('原币 * 汇率 = 本位币', '原币 / 汇率 = 本位币'))


def validate(key, value, label):
    if key in CHOICES and value not in CHOICES[key]:
        raise ValueError(f'{label}无效')
    if key in ('amount_precision', 'price_precision'):
        if value not in tuple(str(n) for n in range(9)):
            raise ValueError(f'{label}须为0至8的整数')
    if key == 'exchange_rate':
        try:
            rate = Decimal(value)
        except InvalidOperation:
            raise ValueError('汇率须为大于0的数字') from None
        if not rate.is_finite() or rate <= 0 or rate > Decimal('1000000000'):
            raise ValueError('汇率须大于0且不超过1000000000')
    return value


def install(path, *, actor_id=0):
    from .inventory_store import initialize, _log
    from .sales_store import connect
    from .master_fields import validate_fields
    initialize(path)
    added = []
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        for code, name, symbol, precision, price, rate, description in (
            ('CNY', '人民币', '¥', '3', '4', '1', '记账本位币'),
            ('USD', '美元', '$', '2', '2', '7', ''),
        ):
            if db.execute("SELECT 1 FROM erp_basic_records_v2 WHERE kind='currency' AND code=?", (code,)).fetchone():
                continue
            fields = validate_fields(db, 'currency', dict(DEFAULTS, symbol=symbol,
                amount_precision=precision, price_precision=price, exchange_rate=rate, description=description))
            keys = ['kind', 'code', 'name', *fields]
            identifier = db.execute(f"INSERT INTO erp_basic_records_v2({','.join(keys)}) VALUES({','.join('?' for _ in keys)})",
                                    ['currency', code, name, *fields.values()]).lastrowid
            _log(db, 'currency', identifier, '新增货币资料（截图参数）', actor_id)
            added.append(code)
    return added
