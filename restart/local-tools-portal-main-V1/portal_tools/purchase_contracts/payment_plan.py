"""Payment stages derived from the contract and its recorded applications."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .workbooks import decimal, contract_value

CENT = Decimal('0.01')
KINDS = {'deposit': '定金', 'balance': '尾款', 'full': '全款', 'other': '其他货款（历史）'}
STAGES = {'review': '待审批', 'approved': '待财务付款', 'rejected': '已退回', 'paid': '已付'}


def summarize(contract, payments):
    total = sum((contract_value(row, '采购总价') for row in contract['body']['rows']), Decimal(0)).quantize(CENT)
    paid = sum((Decimal(p['body']['amount']) for p in payments if p['state'] == 'paid'), Decimal('0.00'))
    balance = total - paid
    pending = next((p for p in payments if p['state'] in ('approved', 'review')), None)
    rejected = next((p for p in payments if p['state'] == 'rejected'), None)
    shipped = bool(contract['body'].get('shipped_at'))
    choices = []
    paid_kinds = [p['body']['kind'] for p in payments if p['state'] == 'paid']
    completion = '全款已付' if 'full' in paid_kinds else ('尾款已付' if 'balance' in paid_kinds else '货款已付清')
    if contract['state'] == 'settled':
        status = completion + '，财务已确认结清' if balance <= 0 else '财务已确认结清'
    elif pending:
        status = KINDS[pending['body']['kind']] + STAGES[pending['state']]
    elif paid and balance <= 0:
        status = completion + '，待财务确认结清'
    elif paid:
        prefix = '定金已付' if 'deposit' in paid_kinds else '已部分付款'
        status = prefix + ('，待申请尾款' if shipped else '，待出货后申请尾款')
        if shipped:
            choices = ['balance']
    elif total > 0:
        choices = ['deposit', 'full']
        status = '待申请定金或全款' if shipped else '可申请定金，或待出货后申请全款'
    else:
        status = '合同金额为零'
    if rejected and choices and not pending:
        status += ' · 有退回申请待修改'
    return dict(total=total, paid=paid, balance=balance, status=status, choices=choices,
                resubmit_only=bool(rejected), shipped=shipped)


def request_amount(payload, plan):
    kind = payload.get('kind')
    if kind not in plan['choices']:
        raise ValueError('该合同当前不能提交这类付款申请，请刷新查看付款进度。')
    if kind != 'deposit' and not plan['shipped']:
        raise ValueError('须先确认整份合同已出货。')
    try:
        amount = Decimal(str(payload.get('amount', '')))
        if not amount.is_finite() or not 0 < amount <= Decimal('999999999999.99') or amount != amount.quantize(CENT):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError('付款金额须大于零，最多两位小数。') from None
    if kind == 'deposit':
        if amount >= plan['total']:
            raise ValueError('定金须小于合同金额，余款在出货后申请。')
        if payload.get('basis') == 'percent':
            try:
                rate = Decimal(str(payload.get('percent', '')))
                if not rate.is_finite() or not 0 < rate < 100 or rate != rate.quantize(Decimal('.0001')):
                    raise ValueError
                if (plan['total'] * rate / 100).quantize(CENT, rounding=ROUND_HALF_UP) != amount:
                    raise ValueError
            except (ValueError, InvalidOperation):
                raise ValueError('请核对定金比例和金额，比例最多四位小数。') from None
        else:
            rate = (amount * 100 / plan['total']).quantize(Decimal('.0001'), rounding=ROUND_HALF_UP)
        return {'amount': str(amount.quantize(CENT)), 'percent': format(rate, 'f')}
    if amount != plan['balance']:
        raise ValueError('全款或尾款必须等于合同剩余应付金额。')
    return {'amount': str(amount.quantize(CENT))}
