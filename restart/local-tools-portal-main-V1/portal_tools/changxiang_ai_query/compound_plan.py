"""Bounded intent decomposition; models never execute or calculate a subreport.

Original request fragments are the coverage ledger. A model must bind each
item to those fragments, preserve their scope and satisfy every requested
operation before the caller may start any source reads.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
import json
import re
import time

from .business_policy import (
    _explicit_rank_limits, default_report_metric, explicit_report_identifier_sets,
    report_customer_scope, comparison_order_controls,
    requested_report_dimensions, requested_report_metrics, requires_purchase_plan_report,
    validate_business_action, validate_supported_report_request,
)
from .business_reports import ACTIONS, REPORT_PROMPT, _validated, _pin_report_conditions, pin_report_dates, resolved_report_windows
from .service import ChangxiangAIQueryError, _stream_response_text

MAX_PARTS = 6
_RANK = re.compile(r'排名|排行|最高|最大|最多|最低|最小|最少|前\s*[一二两三四五六七八九十百\d]+\s*(?:名|位|个|款|的?产品|的?客户)')
_COMPARE = re.compile(r'同比|同期|环比|比较|对比|相比|相差|差(?:额|了?多少)|贡献|下降|增长|比.{0,20}(?:多|少|增|降)')
_DETAIL = re.compile(r'(?:列出|列明|明细|清单|列出来|列一下).*(?:po|key\s*code|产品|明细|清单)|(?:po|key\s*code).*(?:列出|列明|列出来)', re.I)
_SPLIT = re.compile(r'[，,；;。？！?！\n]+|(?:并且|同时|另外|然后|再|以及|并)(?=\s*(?:列|对比|比较|统计|汇总|和|按|销售|销量|客户|产品|最近))')
_UNSUPPORTED = re.compile(r'利润|毛利|回款|收款|库存|供应商|业务员|原因|为什么|预测|出运单|发票|提单|报关|销售合同|采购合同')
_METRIC_WORDS = re.compile(r'销量|销售量|销售数量|销售额|金额|产值|货值|出货|出了|发货|走货|次数|数量|件数|po\s*(?:数|数量)', re.I)
_OPEN_TIME = re.compile(r'历史累计|累计|历史|到现在|至今|未来|以后|后续|待交货')
_RELATIVE_COMPARISON = re.compile(r'去年同期|上年同期|去年同时期|同比|环比')
_KEYS = {'id', 'title', 'source_ids', 'question', 'payload'}
_METRIC_LABELS = {'quantity': '销量', 'amount': '销售额', 'batch_count': '客户 PO 次数'}
_DIMENSION_LABELS = {'customer': '客户', 'product': '产品', 'month': '月份', 'quarter': '季度', 'po': '客户 PO'}
_DATE_WORDS = re.compile(
    r'(?:(?:20\d{2}年?|今年|去年|前年|本年(?:度)?)\s*)?(?:第?\s*[一二三四1-4]季度|[Qq]\s*[1-4]|(?:本|这个|这|当前|上(?:一)?个?|下(?:一)?个?)季(?:度)?)|'
    r'(?:20\d{2}年)?[一二三四五六七八九十\d]{1,3}月(?:[一二三四五六七八九十\d]{1,3}日)?|'
    r'20\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?|'
    r'(?:最近|过去|近|未来)(?:的)?[一二两三四五六七八九十百\d]+个?(?:月|天|年)|'
    r'去年同期|上年同期|去年同时期|同比|环比|今年|去年|前年|本年度|本年|本月|这个月|上个月|上月|'
    r'本季度|上季度|20\d{2}年|历史累计|累计|历史|到现在|至今|未来')


def _fail(message, *, clarify=False):
    raise ChangxiangAIQueryError(message, code='query_clarification_needed' if clarify else 'agent_contract_mismatch')


def _has_time_scope(text, *, now):
    # The executor's parser owns supported relative periods. The lexical
    # fallback only prevents an explicit but unresolved scope being inherited.
    return bool(resolved_report_windows(text, now=now) or _OPEN_TIME.search(text)
                or _RELATIVE_COMPARISON.search(text) or _DATE_WORDS.search(text))


def _time_signature(text, *, now):
    return (tuple(resolved_report_windows(text, now=now)),
            bool(re.search(r'去年同期|上年同期|去年同时期|同比', text)), '环比' in text,
            tuple(resolved_report_windows(_RELATIVE_COMPARISON.sub('', text), now=now)))


def _canonical_time_words(text, *, now):
    """Keep original date words; shared parser labels fill relative aliases.

    No model dates are copied. A candidate must reproduce every source window
    and comparison operator before it can become a persisted independent query.
    """
    from .semantic_layer import resolve_time_windows
    # Match the report parser's exclusion of labelled identifier values.
    date_text = re.sub(r'((?:key\s*code|客户产品编号|产品编号|货号|\bpo)\s*(?:号|为|是|[:：=#])?\s*)[a-z0-9][a-z0-9._/-]*', r'\1', text, flags=re.I)
    original = [match[0] for match in _DATE_WORDS.finditer(date_text)]
    original.extend(match[0] for match in _OPEN_TIME.finditer(date_text))
    signature = _time_signature(text, now=now)
    candidates = [original]
    labels = [window.label.removeprefix('口语月份简称：')
              for window in resolve_time_windows(_RELATIVE_COMPARISON.sub('', date_text), now=now)]
    candidates.append(original + labels)
    candidates.append(labels + [match[0] for pattern in (_OPEN_TIME, _RELATIVE_COMPARISON)
                                for match in pattern.finditer(date_text)])
    for words in candidates:
        candidate = '与'.join(dict.fromkeys(words))
        try:
            if _time_signature(candidate, now=now) == signature:
                return candidate
        except ChangxiangAIQueryError:
            continue
    _fail('服务器未能完整保留原文的时间表达，请分别说明每项期间。', clarify=True)


def _fragments(question):
    # Commas inside an explicit Keycode collection are list separators, not
    # independent requests. Other punctuation still supplies coverage units.
    identifiers = explicit_report_identifier_sets(question).get('keycode', ())
    if len(identifiers) > 1:
        codes = '|'.join(re.escape(code) for code in sorted(identifiers, key=len, reverse=True))
        question = re.sub(rf'(?P<code>{codes})\s*[,，]\s*(?=(?:key\s*code\s*)?(?:{codes})(?![a-z0-9._/-]))', r'\g<code>、', question, flags=re.I)
    return [text.strip() for text in _SPLIT.split(question) if text.strip()]


def _kinds(text):
    kinds = set()
    if _COMPARE.search(text): kinds.add('comparison')
    # Contribution / decrease ranking is one comparison, not another ranking
    # of the current period's absolute figures.
    if _RANK.search(text) and 'comparison' not in kinds:
        kinds.add('ranking')
    listing = re.search(r'(?:列出|列明|列一下|给我列)(.*)', text)
    if re.search(r'明细|清单|逐笔', text) or (_DETAIL.search(text) and not _RANK.search(listing[1] if listing else text)):
        kinds.add('detail')
    if re.search(r'最近|下一个|下一次', text) and re.search(r'交期|交货|交付', text): kinds.add('delivery')
    if not kinds and (_METRIC_WORDS.search(text) or requires_purchase_plan_report(text)): kinds.add('summary')
    if re.search(r'出了多少货|出货多少|(?:销量|销售量|销售额)(?:一共|合计|总共|总计)?(?:是)?多少', text):
        kinds.add('summary')
    if re.search(r'汇总|合计|总销量|总销售额', text) and not {'ranking', 'comparison'} & kinds: kinds.add('summary')
    return kinds


def _attached_delivery_details(fragments):
    """The fixed delivery report already includes its PO/product detail.

    Only a field-list suffix inherits the nearest delivery. A new explicit
    period or a broader document request remains a separate requirement even
    if the model could produce a superficially compatible detail report.
    """
    delivery = [text for text in fragments if 'delivery' in _kinds(text)]
    if len(delivery) != 1 or fragments[0] != delivery[0]:
        return False
    first = delivery[0]
    details = list(fragments[1:])
    if 'detail' in _kinds(first):
        listing = re.search(r'(?:列出|列明|列一下|给我列|明细|清单).*', first)
        if not listing:
            return False
        details.insert(0, listing[0])
    try:
        customer = _customer(first)
        identifiers = explicit_report_identifier_sets(first)
        for text in details:
            if _kinds(text) != {'detail'} or requested_report_metrics(text) != ('quantity',):
                return False
            if (_has_time_scope(text, now=datetime.now()) or requested_report_dimensions(text)
                    or re.search(r'另外|其他|全量|所有(?:的)?(?:采购)?计划|全部(?:的)?(?:采购)?计划|所有订单|全部订单|整月|整季|全年', text)):
                return False
            local_customer = _customer(text)
            if local_customer and local_customer != customer:
                return False
            if customer and re.search(r'全部客户|所有客户|全公司|不限定客户', text):
                return False
            for key, values in explicit_report_identifier_sets(text).items():
                if set(values) != set(identifiers.get(key, ())):
                    return False
    except ChangxiangAIQueryError:
        return False
    return bool(details)


def needs_compound_plan(question):
    """Keep compatible single reports on their existing one-call fast path."""
    fragments = _fragments(question)
    kinds = set().union(*(_kinds(text) for text in fragments)) if fragments else set()
    if kinds == {'delivery', 'detail'} and _attached_delivery_details(fragments):
        return False
    if kinds == {'summary', 'detail'} and not re.search(r'汇总|合计|总销量|总销售额', question):
        return False  # Existing detail report already has totals, PO and Keycode.
    if len(kinds) > 1:
        return True
    if 'comparison' in kinds and len(requested_report_metrics(question)) > 1:
        return True
    if 'ranking' in kinds and (len(fragments) > 1 or len(_RANK.findall(question)) > 1 or re.search(r'客户\s*(?:和|与|、|及)\s*产品|产品\s*(?:和|与|、|及)\s*客户', question)):
        return True
    # Two independent scoped statistics need separate outputs; quantity +
    # amount on the same scope remains the combined single-report contract.
    try:
        scoped = [text for text in fragments if _kinds(text) and _has_time_scope(text, now=datetime.now())]
    except ChangxiangAIQueryError:
        return len(fragments) > 1  # Validation will reject the unresolved period.
    if len(fragments) > 1 and kinds == {'summary'}:
        try:
            if len({value for text in fragments if (value := _customer(text))}) > 1: return True
            if len({tuple(sorted(explicit_report_identifier_sets(text).items())) for text in fragments if explicit_report_identifier_sets(text)}) > 1:
                return True
        except ChangxiangAIQueryError:
            return True
    return len(scoped) > 1 or (len(fragments) > 1 and bool(_UNSUPPORTED.search(question)))


def _customer(text):
    return report_customer_scope(text)


def _rank_dimensions(text):
    if re.search(r'客户\s*(?:和|与|、|及)\s*产品|产品\s*(?:和|与|、|及)\s*客户', text):
        return ['customer', 'product']
    if re.search(r'产品|款|key\s*code', text, re.I): return ['product']
    if '客户' in text: return ['customer']
    return list(requested_report_dimensions(text)) or ['product']


def request_manifest(question, *, now):
    fragments = _fragments(question)
    base_metrics = requested_report_metrics(fragments[0]) if fragments else ('quantity',)
    result = []
    for index, text in enumerate(fragments):
        kinds = _kinds(text)
        metrics = requested_report_metrics(text) if _METRIC_WORDS.search(text) else base_metrics
        demands = []
        for kind in sorted(kinds):
            for metric in metrics:
                for dimension in (_rank_dimensions(text) if kind == 'ranking' else ['']):
                    demands.append([kind, metric, dimension])
        result.append({'id': f'source_{index + 1}', 'text': text, 'demands': demands})
    return result


def _payload_demands(payload, kinds):
    action = payload['action']
    metrics = payload.get('metrics', [payload.get('metric', default_report_metric(payload))])
    dimensions = payload.get('dimensions', [] if payload.get('group_by', 'detail') == 'detail' else [payload['group_by']])
    if action in {'plan_product_ranking', 'plan_business_ranking'}:
        kind, dimension = 'ranking', 'product' if action == 'plan_product_ranking' else dimensions[0]
    elif action == 'plan_sales_comparison': kind, dimension = 'comparison', ''
    elif action == 'next_delivery_products': kind, dimension, metrics = 'delivery', '', ['quantity']
    else:
        detail_shape = (action in {'plan_fulfillment_history', 'next_delivery_products'} or
                (action == 'plan_sales_detail' and 'metrics' not in payload and 'dimensions' not in payload and payload.get('group_by', 'detail') == 'detail'))
        kind, dimension = ('detail' if 'detail' in kinds and detail_shape else 'summary'), ''
        if kind == 'detail' and not (action in {'plan_fulfillment_history', 'next_delivery_products'} or
                (action == 'plan_sales_detail' and 'metrics' not in payload and 'dimensions' not in payload and payload.get('group_by', 'detail') == 'detail')):
            _fail('原问题要求完整明细，不能以汇总或排名代替明细。')
    return {(kind, metric, dimension) for metric in metrics}


def _verify_original_controls(text, payload, demands):
    """Original words, not a self-consistent model rewrite, own direction."""
    kinds = {item[0] for item in demands}
    limits = _explicit_rank_limits(text)
    if 'ranking' in kinds:
        low = bool(re.search(r'最低|最小|最少|倒数|从低到高|升序', text))
        high = bool(re.search(r'最高|最大|最多|从高到低|降序', text))
        rank_part = re.search(r'按([^，。]{0,12}?)(?:排名|排行|排序)', text)
        metrics = {item[1] for item in demands}
        if len(metrics) > 1 and (not rank_part or len(requested_report_metrics(rank_part[1])) != 1):
            _fail('多指标排名必须明确按哪个指标排序，不能由模型选择。', clarify=True)
        if rank_part and payload.get('rank_metric', payload.get('metric', default_report_metric(payload))) != requested_report_metrics(rank_part[1])[0]:
            _fail('子报表改变了原问题明确指定的排名指标。')
        if low and high or len(limits) > 1:
            _fail('同一片段中多个排名方向或名次数量无法可靠归属，请分别表述每项排名。', clarify=True)
        if payload.get('direction', 'desc') != ('asc' if low else 'desc'):
            _fail('子报表改变了原问题指定的排名方向。')
        if limits and payload.get('limit') not in limits:
            _fail('子报表必须保留原问题的前几名要求。')
        if not limits and (low or high) and payload.get('limit') != 1:
            _fail('原问题只问最高或最低，应取第一名并保留并列。')
    if 'comparison' in kinds:
        decrease = bool(re.search(r'下降|减少|降低|下滑', text))
        increase = bool(re.search(r'增加|增长|上升|提升', text))
        entity = bool(payload.get('dimensions'))
        entity_requested = bool(re.search(r'贡献|(?:下降|减少|增长|增加).{0,6}(?:客户|产品)|(?:客户|产品).{0,8}(?:下降|减少|增长|增加)|(?:哪些|哪个|各个?|每个)(?:客户|产品)', text))
        if entity_requested:
            dimension = 'customer' if '客户' in text else 'product' if '产品' in text else None
            if dimension and payload.get('dimensions') != [dimension]:
                _fail('子比较遗漏原问题要求的客户或产品差额维度。')
        expected_filter = ('decrease' if decrease else 'increase') if entity and decrease != increase else 'all'
        if payload.get('change_filter', 'all') != expected_filter:
            _fail('子报表改变了原问题的增长/下降筛选条件。')
        controls = comparison_order_controls(text)
        if entity:
            for key in ('direction', 'limit'):
                if key in controls and payload.get(key, 'desc' if key == 'direction' else None) != controls[key]:
                    _fail('子比较遗漏或更改了原文的差额方向与名次数量。')
            if 'limit' not in controls and 'limit' in payload: _fail('原文未限制比较结果数量，不能自行截断。')


def _canonical_question(payload, date_question, actual, *, now):
    """Persist no dates, numbers or prose supplied by a model's rewrite."""
    dates = _canonical_time_words(date_question, now=now)
    scope = ' '.join(filter(None, [dates, payload.get('customer', ''),
                     *(f'{key} {payload[key]}' for key in ('keycode','po') if payload.get(key)),
                     ('keycode ' + '、'.join(payload['keycodes'])) if payload.get('keycodes') else '']))
    metrics = payload.get('metrics', [payload.get('metric', default_report_metric(payload))])
    metric_text = '和'.join(_METRIC_LABELS[m] for m in metrics)
    kinds = {d[0] for d in actual}
    dimensions = payload.get('dimensions', [] if payload.get('group_by', 'detail') == 'detail' else [payload['group_by']])
    grouping = '按' + '和'.join(_DIMENSION_LABELS[d] for d in dimensions) if dimensions else ''
    if 'ranking' in kinds:
        dimension = next(d[2] for d in actual)
        direction = '从低到高' if payload.get('direction') == 'asc' else '从高到低'
        rank_metric = payload.get('rank_metric', metrics[0])
        requirement = f'按{_METRIC_LABELS[rank_metric]}排名，{direction}取前{payload.get("limit",10)}名{_DIMENSION_LABELS[dimension]}，列出{metric_text}'
    elif 'comparison' in kinds:
        change = {'decrease':'下降','increase':'增长','all':''}[payload.get('change_filter','all')]
        limit = f'前{payload["limit"]}名' if 'limit' in payload else ''
        direction = ((change + ('最多' if (change == '下降') == (payload.get('direction', 'desc') == 'asc') else '最少')) if change and limit
                     else ('差额从低到高' if payload.get('direction') == 'asc' else '差额从高到低') if limit else change)
        requirement = f'{grouping}{metric_text}比较差多少' + (f'，列出{direction}{limit}的' + '和'.join(_DIMENSION_LABELS[d] for d in dimensions) if change or limit else '')
    elif 'delivery' in kinds:
        requirement = '最近的交期有哪些产品和客户，列出 PO 和 Keycode'
    elif 'detail' in kinds: requirement = metric_text + '明细，列出 PO 和 Keycode'
    else: requirement = grouping + metric_text + '汇总'
    return f'{scope} {requirement}'.strip()


def _check_supported(question):
    if _UNSUPPORTED.search(question):
        _fail('复合报表目前覆盖采购计划汇总、排名、明细与期间比较；还包含其他来源或原因分析，请将该部分单独提出，不能遗漏后声称完成。', clarify=True)
    validate_supported_report_request(question)


def validate_compound_plan(question, plan, *, now):
    """Return only four-field executor items, after whole-plan validation."""
    if not isinstance(plan, dict) or set(plan) != {'action', 'items'} or plan['action'] != 'report_bundle':
        _fail('复合计划必须仅包含 action=report_bundle 与 items。')
    items = plan['items']
    if not isinstance(items, list) or not 2 <= len(items) <= MAX_PARTS:
        _fail('复合问题须拆为 2 至 6 个独立报表；更多请求请分批提出。')
    _check_supported(question)
    manifest = request_manifest(question, now=now)
    sources = {source['id']: source for source in manifest}
    if not all(source['demands'] for source in manifest):
        _fail('问题中仍有无法明确归入已支持报表的要求，请说明每项要查询的内容。', clarify=True)
    first = manifest[0]['text']
    global_customer = _customer(first)
    global_identifiers = explicit_report_identifier_sets(first)
    coverage = defaultdict(set)
    result = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or set(item) != _KEYS or item['id'] != f'part_{index + 1}':
            _fail('每项必须包含顺序编号 part_N、title、source_ids、question、payload。')
        for field, limit in (('title', 80), ('question', 500)):
            if not isinstance(item[field], str) or not 1 <= len(item[field].strip()) <= limit or any(ord(c) < 32 for c in item[field]):
                _fail('子问题及标题必须是有长度上限的独立纯文本。')
        ids = item['source_ids']
        if not isinstance(ids, list) or not ids or any(not isinstance(s, str) or s not in sources for s in ids) or len(set(ids)) != len(ids):
            _fail('每个子问题必须绑定原问题中真实存在且不重复的 source_ids。')
        selected = [sources[s] for s in ids]
        wanted = {tuple(d) for source in selected for d in source['demands']}
        local = '，'.join(source['text'] for source in selected)
        local_customer = _customer(local)
        expected_customer = '' if re.search(r'全部客户|所有客户|全公司|不限定客户', local) else local_customer or global_customer
        payload = item['payload']
        if not isinstance(payload, dict): _fail('子报表 payload 必须是对象。')
        payload = dict(payload)
        if payload.get('action') in ACTIONS:
            # Customer inheritance is already resolved from original fragments;
            # ordering comes from this item's original fragment, not a rewrite.
            payload.setdefault('customer', expected_customer)
            payload = _pin_report_conditions(payload, local)
        if str(payload.get('customer', '')).strip().casefold() != expected_customer:
            _fail('子报表遗漏或更改了原问题中的客户范围，后续子项必须继承全局客户。')
        expected_ids = {**global_identifiers, **explicit_report_identifier_sets(local)}
        for key in ('keycode', 'po'):
            actual_ids = payload.get('keycodes') if key == 'keycode' and 'keycodes' in payload else ([payload[key]] if payload.get(key) else [])
            if (not isinstance(actual_ids, list) or any(not isinstance(value, str) for value in actual_ids)
                    or {value.strip().casefold() for value in actual_ids} != set(expected_ids.get(key, ()))):
                _fail('子报表遗漏、更改或凭空增加了全局 Keycode / PO 条件。')
        date_question = local if _has_time_scope(local, now=now) else first
        if payload.get('action') == 'plan_sales_comparison' and _RELATIVE_COMPARISON.search(local):
            # "Next month YoY" supplies its own current period; bare "YoY"
            # inherits the first period. Never prepend an unrelated first year.
            reference = _RELATIVE_COMPARISON.sub('', local)
            if not resolved_report_windows(reference, now=now) and local != first:
                date_question = first + '，' + local
        elif payload.get('action') == 'plan_sales_comparison' and len(resolved_report_windows(local, now=now)) == 1 and local != first:
            date_question = first + '，' + local
        if payload.get('action') == 'next_delivery_products':
            payload = pin_report_dates(payload, date_question, now=now)
        else:
            original_windows = resolved_report_windows(date_question, now=now)
            original_scope = ('period' if original_windows else 'future' if re.search(r'未来|以后|后续|待交货', date_question)
                              else 'history' if re.search(r'累计|历史|到现在|至今', date_question) else None)
            if payload.get('action') == 'plan_sales_comparison' and original_scope != 'period':
                _fail('期间比较必须明确两期范围，不能把无起点的历史累计或全部未来改成任意期间。', clarify=True)
            if original_scope is not None and payload.get('scope', 'history' if payload.get('action') == 'plan_fulfillment_history' else 'period') != original_scope:
                _fail('子报表改变了原问题的历史累计、未来或指定期间范围。')
            expected = pin_report_dates({'action': payload.get('action'), 'customer': expected_customer,
                                         'metric': payload.get('metrics', [payload.get('metric', default_report_metric(payload))])[0],
                                         'scope': original_scope or 'period'}, date_question, now=now)
            if original_scope is not None: payload['scope'] = original_scope
            date_fields = ('start_date', 'end_date_exclusive', 'compare_start_date', 'compare_end_date_exclusive')
            if not expected.get('start_date') and not _OPEN_TIME.search(date_question):
                _fail('子报表缺少可确定的日期范围，请指定时间，不能由模型补造。', clarify=True)
            for key in date_fields:
                if key in expected: payload[key] = expected[key]
                else: payload.pop(key,None)
        _validated(payload)
        actual = _payload_demands(payload, {d[0] for d in wanted})
        if not actual or not actual <= wanted:
            _fail('子报表动作、指标或排名对象与原问题片段不一致，不能更换或凭空增加要求。')
        _verify_original_controls(local, payload, actual)
        groups = requested_report_dimensions(local)
        dimensions = payload.get('dimensions', [] if payload.get('group_by', 'detail') == 'detail' else [payload['group_by']])
        if groups and not set(groups) <= set(dimensions): _fail('子报表遗漏原问题明确的分组要求。')
        for source in selected:
            contributed = actual & {tuple(d) for d in source['demands']}
            if not contributed or contributed & coverage[source['id']]:
                _fail('原问题的同一要求不能被重复执行或用无关子报表占位。')
            coverage[source['id']].update(contributed)
        canonical = _canonical_question(payload, date_question, actual, now=now)
        validate_business_action(canonical, payload)
        repinned = pin_report_dates(payload, canonical, now=now)
        original_pinned = pin_report_dates(payload, date_question, now=now)
        if repinned != original_pinned or original_pinned != payload:
            _fail('服务器未能形成与原文期间一致的独立子问题，请明确日期表达。', clarify=True)
        kinds = {d[0] for d in actual}
        label = '、'.join(_METRIC_LABELS[m] for m in ('quantity', 'amount', 'batch_count') if any(d[1] == m for d in actual))
        title = ('最近交期明细' if 'delivery' in kinds else '销售明细' if 'detail' in kinds else
                 label + ('期间比较' if 'comparison' in kinds else '排名' if 'ranking' in kinds else '汇总'))
        if 'ranking' in kinds:
            dimension = next(d[2] for d in actual)
            title = _DIMENSION_LABELS[dimension] + title
        result.append({'id': item['id'], 'title': title, 'question': canonical, 'payload': payload})
    if any(coverage[source['id']] != {tuple(d) for d in source['demands']} for source in manifest):
        _fail('复合计划遗漏了原问题的汇总、排名、明细或比较要求，请完整拆分后再查询。')
    return result


COMPOUND_PROMPT = REPORT_PROMPT + '''
本次是复合问题。禁止只回答其中一部分。只规划，不回答数字。
返回 {"action":"report_bundle","items":[{"id":"part_1","title":"销量汇总","source_ids":["source_1"],"question":"包含继承客户、日期及指标的独立完整问题","payload":{已开放的单报表动作}}]}。
items 必须 2..6 项，编号依次 part_1..part_N；每项只能有 id/title/source_ids/question/payload。source_ids 来自服务器原文片段清单，所有 demands 必须完整覆盖且只执行一次；同一片段要求两个排名或两个指标比较时可拆两项。不要修改片段编号，不增加用户没要求的报表。
第一段的客户/时间/Keycode/PO是后续未明确更换条件的全局范围；“前三的产品”必须 limit=3。明细须使用旧 plan_sales_detail metric + group_by:detail，不用聚合替代。
销量汇总可使用 plan_sales_detail metrics:["quantity"] dimensions:[]；销量期间比较支持 plan_sales_comparison metric:"quantity"，可无分组比较总量，或 dimensions:["customer"]/["product"] 分解差额与贡献，按单位独立计算。去年同期沿用本期范围平移一年；环比保留原始时间表达，由服务器固定两个期间，不能自己选基期。
每个 question 必须重新写明客户、时间、指标，不准用“它/上述/同期”代替必要的本期范围；“最近一个月…再和去年同期比较”应写“最近一个月同一客户的销量与去年同期比较”。保留原始时间表达，不附加换算日期；服务器会按原文固定期间并生成独立问题。
不能确定作用域、要求未支持内容或需要超过6项时，只返回 {"action":"clarify","question":"说明缺少什么或哪些部分暂不支持"}，不要伪装完成。
'''


def answer_compound_report(agent, question, reader, *, now):
    from .compound_reports import business_report_bundle
    _check_supported(question)
    started = time.monotonic()
    client = agent._client()
    manifest = request_manifest(question, now=now)
    messages = [{'role': 'system', 'content': COMPOUND_PROMPT},
                {'role': 'user', 'content': f'服务器日期：{now.date().isoformat()}\n原问题：{question}\n原文片段：' + json.dumps(manifest, ensure_ascii=False)}]
    try:
        for attempt, model in enumerate((agent.flash_model, agent.pro_model)):
            try:
                remaining = 55 - (time.monotonic() - started)
                if remaining <= 0: raise TimeoutError()
                kwargs = dict(model=model, messages=messages, stream=True, response_format={'type': 'json_object'},
                              timeout=min(25, remaining), max_tokens=6000, extra_body={'thinking': {'type': 'disabled'}}, temperature=0)
                if attempt:
                    kwargs.pop('temperature')
                    kwargs.update(reasoning_effort='low', extra_body={'thinking': {'type': 'enabled'}})
                raw, first_ms = _stream_response_text(client.chat.completions.create(**kwargs), started_at=started, max_seconds=55)
                plan = json.loads(raw)
                if isinstance(plan, dict) and plan.get('action') == 'clarify' and set(plan) == {'action', 'question'}:
                    if not isinstance(plan['question'], str) or not 1 <= len(plan['question']) <= 300: raise ValueError()
                    if attempt: _fail(plan['question'], clarify=True)
                    messages.append({'role': 'user', 'content': '请核对完整片段清单；仅确实不支持或有歧义时澄清，否则完整返回全部子报表。'})
                    continue
                items = validate_compound_plan(question, plan, now=now)
            except ChangxiangAIQueryError as exc:
                if exc.code != 'agent_contract_mismatch' or attempt: raise
                messages.append({'role': 'user', 'content': f'整个计划未执行。校验失败：{exc}。请重新返回完整计划。'})
                continue
            except Exception as exc:
                if attempt: raise ChangxiangAIQueryError('暂未能完整理解复合问题，请分项明确客户及期间。', code='ai_request_failed') from exc
                messages.append({'role': 'user', 'content': '计划 JSON 无效或规划超时；请严格返回完整契约，所有子项需保留原始要求。'})
                continue
            # No data is read until all items pass. Source failures never retry
            # planning, change sources, or send partial figures back to a model.
            answer = business_report_bundle(reader, items, now=now)
            return replace(answer, model_route=f'{"Flash → Pro" if attempt else "Flash"} → 完整复合业务报表',
                           first_token_ms=first_ms, total_duration_ms=int((time.monotonic() - started) * 1000))
        _fail('无法形成完整复合计划，请将问题分成独立要求。', clarify=True)
    finally:
        close = getattr(client, 'close', None)
        if callable(close):
            try: close()
            except Exception: pass
