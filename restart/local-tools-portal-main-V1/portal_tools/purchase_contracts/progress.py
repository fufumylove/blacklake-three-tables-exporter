"""Read-only timeline of a purchase contract, using recorded business events."""
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .payment_plan import KINDS
from .service import LABELS


def display_time(value):
    if not value:
        return ''
    raw = str(value)
    if len(raw) == 10:
        return raw
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return raw
    if stamp.tzinfo:
        stamp = stamp.astimezone(ZoneInfo('Asia/Shanghai'))
    return stamp.strftime('%Y-%m-%d %H:%M:%S')


def step(title, status, at='', note='', tone=''):
    return dict(title=title, status=status, at=display_time(at), note=note, tone=tone)


def completed(title, at='', note=''):
    return step(title, '已完成', at, note or ('' if at else '完成时间未记录'), 'done')


REVIEW_STEPS = ('采购确认并送审', '许恒亮初审', '严正或张颖春终审', '合同盖章', '发送合同邮件',
                '供应商回传签章件', '采购确认有效回签')
PAY_STEPS = ('采购提交付款申请', '严正或张颖春审批付款', '李珊珊确认付款')


def imported_steps(c):
    order = c['original']['order']
    source = c['body'].get('source_status') or '未记录'
    rows = [completed('畅想合同建档', order.get('ctime')),
            step('畅想合同状态', source, note='原系统未提供状态变更时间')]
    for title in REVIEW_STEPS:
        rows.append(step(title, '无历史记录'))
    if str(order.get('Signed')) in ('1', 'True'):
        rows.append(step('畅想签署登记', '已签署', str(order.get('SignDate') or '')[:10],
                         '' if order.get('SignDate') else '签署日期未记录', 'done'))
    rows.append(step('合同履行', '无历史记录'))
    links = c['linked_shipments']
    shipped = [r for r in links if r['shipped'] == 'yes']
    rows.append(step('关联出运明细', f'已标记出运 {len(shipped)} / {len(links)} 条' if links else '暂无关联明细',
                     note='最近标记出运时间 ' + display_time(max(r['updated'] for r in shipped))
                     if shipped and any(r['updated'] for r in shipped) else ''))
    shipped_lines = sum(Decimal(str(line.get('ShippingQty') or 0)) > 0 for line in c['original']['lines'])
    rows.append(step('整份合同出货确认', '无历史记录',
                     note=f'畅想有 {shipped_lines} 行产品记录了出运数量' if shipped_lines else ''))
    for title, field in zip(PAY_STEPS, ('AppliedForPayment', None, 'AmountPaid')):
        amount = Decimal(str(order.get(field) or 0))
        rows.append(step(title, '有金额记录' if amount else '无历史记录',
                         note=f'畅想记录 {amount:f} {order.get("PurchaseCurrency") or ""}，办理时间未记录' if amount else ''))
    rows.append(step('财务确认全部结清', '无历史记录'))
    return rows


def payment_steps(c, fallback):
    rows = []
    for index, payment in enumerate(reversed(c['payments']), 1):
        b = payment['body']
        label = KINDS[b['kind']] + ' · ' + b['amount']
        rows.append(completed(f'第 {index} 笔 · 采购提交付款申请', b.get('submitted_at'), label))
        decision = {'review': '待审批', 'approved': '已通过', 'paid': '已通过', 'rejected': '已退回'}[payment['state']]
        decision_at = b.get('decided_at')
        if payment['state'] == 'rejected' and b.get('decision_note') == '合同变更已核实，请重新核对付款资料后提交。':
            decision_at = ''  # This reset preserves the previous decision timestamp.
        rows.append(step(PAY_STEPS[1], decision, decision_at, b.get('decision_note', ''),
                         'done' if decision == '已通过' else 'current'))
        if payment['state'] == 'paid':
            rows.append(completed(PAY_STEPS[2], b.get('paid_at')))
        else:
            rows.append(step(PAY_STEPS[2], '待付款' if payment['state'] == 'approved' else '未到此步'))
    if not rows:
        rows = [step(title, fallback) for title in PAY_STEPS]
        if c['state'] == 'fulfillment':
            rows[0] = step(PAY_STEPS[0], '尚无申请')
    return rows


def timeline(c):
    b, state = c['body'], c['state']
    if b.get('q8_id'):
        return dict(steps=imported_steps(c), history=[], current=b.get('source_status') or '畅想历史合同',
                    summary='畅想历史合同。原单和关联出运明细中可查的记录列在下方。')
    version = 1
    history = []
    current_events = {}
    first_return_confirmation = None
    for event in reversed(c['events']):
        data, kind = event['body'], event['kind']
        if kind == '合同重新生成':
            version = data.get('version', version + 1)
        event_version = data.get('version', version)
        label = kind
        if kind == '审批通过':
            label = {'review2': '许恒亮初审通过', 'stamp_pending': '终审通过'}.get(data.get('state'), kind)
        history.append(dict(title=label, version=event_version, at=display_time(event['created']), note=data.get('note')))
        if event_version == b['version']:
            current_events[label] = event['created']
            if label == '回传确认完成' and first_return_confirmation is None:
                first_return_confirmation = event['created']

    fallback = '流程已终止' if state == 'cancelled' else ('本轮已退回' if state == 'rejected' else '未到此步')
    active = {'review': (0, '待采购确认'), 'review1': (1, '待审批'), 'review2': (2, '待审批'),
              'stamp_pending': (3, '待盖章'), 'mail_pending': (4, '待发送'), 'sending': (4, '发送中'),
              'mail_unknown': (4, '发送结果待核查'), 'mail_failed': (4, '发送失败'),
              'waiting_return': (5, '待回传'), 'return_review': (6, '待采购确认')}.get(state)
    confirmed = bool(b.get('confirmed_return') or b.get('legacy_return_completed') or state == 'complete')
    returns = [r for r in c['returns'] if r['version'] == b['version'] and r['status'] != 'rejected']
    receipt = next((r for r in returns if r['id'] == b.get('confirmed_return')), returns[0] if returns else {})
    manual_mail = current_events.get('已人工核实邮件发送完成')
    stamps = [current_events.get(key) for key in ('采购已确认送审', '许恒亮初审通过', '终审通过', '盖章完成，待发送', '合同邮件已发送')]
    stamps += [receipt.get('body', {}).get('received'), current_events.get('回传确认完成')]
    flags = [b.get('confirmed'), False, False, b.get('stamped_file_id'), manual_mail, receipt, confirmed]
    rows = [completed('生成合同', b.get('created'))]
    for i, title in enumerate(REVIEW_STEPS):
        if i == 1 and b.get('first_review_skipped'):
            rows.append(step(title, '无需初审', note='许恒亮本人采购，确认送审后直接终审'))
        elif active and active[0] == i:
            rows.append(step(title, active[1], tone='current'))
        elif i == 4 and manual_mail and not stamps[i]:
            rows.append(step(title, '已核实发送', manual_mail, '人工核实时间', 'done'))
        elif stamps[i] or flags[i]:
            note = '采购手动上传' if i == 5 and receipt.get('body', {}).get('source_kind') == 'manual' else ''
            rows.append(completed(title, stamps[i], note))
        elif state == 'rejected' and i == (2 if stamps[1] or b.get('first_review_skipped') else 1) and '审批退回' in current_events:
            rows.append(step(title, '已退回', current_events['审批退回'], tone='current'))
        else:
            rows.append(step(title, fallback))
    if confirmed:
        rows.append(step('合同履行', '已结清' if state == 'settled' else '履行中',
                         b.get('settled_at') if state == 'settled' else first_return_confirmation,
                         '结清时间' if state == 'settled' else '有效回签后进入履行'))
    else:
        rows.append(step('合同履行', fallback))
    if b.get('plan_changed'):
        rows.append(step('关联计划变更', '待核实' if b.get('change_pending') else '待采购核对',
                         current_events.get('关联计划发生变更'), tone='current'))
    for change in reversed(c['changes']):
        rows.append(completed('采购提交变更依据', change['body'].get('submitted_at')))
        rows.append(step('领导核实变更', {'review':'待核实', 'approved':'已核实', 'rejected':'已退回',
                                     'superseded':'已被新提交替代'}.get(change['state'], change['state']),
                         change['body'].get('decided_at'), change['body'].get('decision_note', '')))
    rows.append(completed('整份合同出货确认', b['shipped_at']) if b.get('shipped_at') else
                step('整份合同出货确认', '待确认出货' if state == 'fulfillment' else fallback))
    if state in ('fulfillment', 'settled'):
        rows.append(step('付款进度', c['payment_plan']['status']))
    rows.extend(payment_steps(c, fallback))
    rows.append(completed('财务确认全部结清', b['settled_at']) if b.get('settled_at') else
                step('财务确认全部结清', '待结清' if state == 'fulfillment' else fallback))
    current = '已删除' if b.get('deleted_at') else LABELS.get(state, state)
    return dict(steps=rows, history=history, current=current, summary=f'当前版本 V{b["version"]}。各笔付款单独列示。')
