"""Display-only Chinese uppercase for RMB totals, rounded like document money."""
from decimal import Decimal, ROUND_HALF_UP

_DIGITS = '零壹贰叁肆伍陆柒捌玖'


def _group(number):
    text, pending_zero = '', False
    for power, unit in ((3, '仟'), (2, '佰'), (1, '拾'), (0, '')):
        digit, number = divmod(number, 10 ** power)
        if digit:
            if pending_zero:
                text += '零'
            text += _DIGITS[digit] + unit
            pending_zero = False
        elif text:
            pending_zero = True
    return text


def rmb_uppercase(amount, currency):
    """Never label a foreign or unknown currency as yuan. Large totals fall back."""
    if str(currency).strip().upper() not in {'CNY', 'RMB', '人民币'}:
        return ''
    value = Decimal(str(amount))
    if not value.is_finite() or value < 0 or value >= Decimal('10000000000000000'):
        return ''
    cents = int(value.quantize(Decimal('.01'), rounding=ROUND_HALF_UP) * 100)
    integer, fraction = divmod(cents, 100)
    if integer >= 10 ** 16:
        return ''
    groups = []
    while integer:
        integer, group = divmod(integer, 10000)
        groups.append(group)
    whole, gap = '', False
    for index in range(len(groups) - 1, -1, -1):
        group = groups[index]
        if not group:
            gap = bool(whole)
            continue
        if whole and (gap or group < 1000):
            whole += '零'
        whole += _group(group) + ('', '万', '亿', '万亿')[index]
        gap = False
    text = (whole or '零') + '元'
    jiao, fen = divmod(fraction, 10)
    if not fraction:
        return text + '整'
    if jiao:
        text += _DIGITS[jiao] + '角'
    elif whole:
        text += '零'
    if fen:
        text += _DIGITS[fen] + '分'
    return text
