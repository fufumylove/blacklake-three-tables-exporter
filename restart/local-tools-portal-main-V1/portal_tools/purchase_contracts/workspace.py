"""Read-only presentation of permission-filtered contracts; no workflow transitions."""
from decimal import Decimal, InvalidOperation
from math import ceil

from .service import LABELS

STAGES = (
    ('review', '待审批', 'file-check'), ('return', '待回签', 'file-signature'),
    ('fulfillment', '履行中', 'truck'), ('payment', '待付款', 'wallet'),
    ('settled', '已结清', 'circle-check'), ('attention', '需处理', 'triangle-alert'),
    ('history', '历史合同', 'archive'),
)


def document_files(c):
    """Current-version attachments, preferring the purchaser-confirmed return."""
    b = c['body']
    docs = []
    if not b.get('q8_id') and b.get('file_id'):
        docs.append(dict(id=b['file_id'], label='合同全文'))
    for field, label in [('shipment_file_id', '出运明细'), ('stamped_file_id', '我方盖章合同')]:
        if b.get(field): docs.append(dict(id=b[field], label=label))
    returns = [r for r in c.get('returns', []) if r['version'] == b['version'] and r['status'] != 'rejected']
    returns.sort(key=lambda r: (r['id'] != b.get('confirmed_return'), r['status'] != 'confirmed'))
    selected = None
    for r in returns:
        for f in r['body'].get('files', []):
            status = '已确认' if r['status'] == 'confirmed' else '待确认'
            docs.append(dict(id=f['id'], label=f'回签合同（{status}）', name=f['name']))
            if selected is None: selected = f['id']
    for d in docs: d['active'] = d['id'] == (selected or (docs[0]['id'] if docs else None))
    return docs


def contract_card(c):
    b, state = c['body'], c['state']
    owner = b.get('buyer') or '采购员待关联'
    stage, handler, action = 'attention', owner, '查看合同并核对'
    if b.get('q8_id'):
        stage, handler, action = 'history', owner, '查看原合同与出运记录'
    elif b.get('amendment_pending'):
        stage, handler, action = 'attention', '合同变更处理中', '查看变更并完成审批回签（付款暂停）'
    elif b.get('plan_changed') or state in ('rejected', 'cancelled', 'mail_failed', 'mail_unknown'):
        action = {'cancelled': '查看作废记录', 'rejected': '修改后重新送审',
                  'mail_unknown': '核查实际发送结果', 'mail_failed': '核查发送失败原因'}.get(state, '核对计划变更')
    elif state in ('review', 'review1', 'review2', 'stamp_pending', 'mail_pending', 'sending'):
        stage = 'review'
        handler, action = {'review': (owner, '确认合同并送审'), 'review1': ('许恒亮', '审核合同'),
            'review2': ('严正 / 张颖春', '完成终审'), 'stamp_pending': ('盖章处理', '生成盖章文件'),
            'mail_pending': ('邮件处理', '发送合同邮件'), 'sending': ('邮件处理', '等待发送结果')}[state]
    elif state in ('waiting_return', 'return_review'):
        stage, action = 'return', '确认供应商有效回签' if state == 'return_review' else '跟进供应商回传'
    elif state == 'settled':
        stage, handler, action = 'settled', '财务', '查看结清记录'
    elif state in ('fulfillment', 'complete'):
        stage, action = 'fulfillment', '跟进出货及付款'
        payment_states = set(c.get('payment_states', [])) | {p['state'] for p in c.get('payments', [])}
        if payment_states & {'review', 'approved', 'rejected'}:
            stage = 'payment'
            handlers = []
            if 'review' in payment_states: handlers.append('严正 / 张颖春审批')
            if 'approved' in payment_states: handlers.append('李珊珊付款')
            if 'rejected' in payment_states: handlers.append(owner + '修改申请')
            handler, action = '；'.join(handlers), '查看付款申请进度'
    totals = {}
    for row in b.get('rows', []):
        currency = str(row.get('采购币种') or b.get('currency') or 'CNY').upper()
        try:
            value = Decimal(str(row.get('采购总价') or 0).replace(',', ''))
            if value.is_finite():
                totals[currency] = totals.get(currency, Decimal(0)) + value
        except InvalidOperation:
            continue
    amounts = ' / '.join(f'{currency} {value:,.2f}' for currency, value in totals.items()) or '金额见合同'
    return c | dict(ui_stage=stage, ui_handler=handler, ui_action=action, ui_amount=amounts,
        ui_supplier=b.get('contact', {}).get('full') or c['supplier'],
        ui_status='已删除' if b.get('deleted_at') else b.get('source_status') or LABELS.get(state, state))


def stage_board(contracts, selected, page):
    counts = {key: sum(c['ui_stage'] == key for c in contracts) for key, _, _ in STAGES}
    if selected not in counts:
        selected = next((key for key, _, _ in STAGES if counts[key]), 'review')
    rows = [c for c in contracts if c['ui_stage'] == selected]
    limit = 24
    pages = max(1, ceil(len(rows) / limit))
    page = min(max(1, page), pages)
    return dict(selected=selected, title=dict((k, title) for k, title, _ in STAGES)[selected],
        stages=[dict(key=k, title=t, icon=i, count=counts[k]) for k, t, i in STAGES],
        rows=rows[(page-1)*limit:page*limit], total=len(rows), page=page, pages=pages, limit=limit)
