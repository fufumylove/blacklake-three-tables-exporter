"""Complete, Decimal-based reports using the owner's purchase-plan definition."""
from __future__ import annotations

import json
import calendar
import re
import time
import threading
import sys
from collections import OrderedDict
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from .service import (
    ChangxiangAIQueryError, ChangxiangAIQueryService, QueryAnswer, _active_header,
    _business_date, _clean_text, _cutoff_label, _decimal, _detail_rows,
    _format_decimal, _format_quantities, _identifier_key, _rid, _unit,
)
from .business_policy import PURCHASE_PLAN_POLICY_VERSION, PURCHASE_PLAN_POLICY_PROMPT, default_report_metric, requires_purchase_plan_report, MAX_REPORT_KEYCODES, comparison_order_controls, report_customer_scope
from .product_identity import matches_keycode, primary_keycode
from .source_integrity import ValidatedRows, SourceIntegrityError
from .plan_versions import resolve_plan_versions

ACTIONS = frozenset({'plan_sales_detail', 'plan_product_ranking', 'plan_business_ranking', 'plan_sales_comparison', 'next_delivery_products', 'plan_fulfillment_history'})
METRIC_LABELS = {'quantity': '销量（计划数量）', 'amount': '销售金额', 'batch_count': '客户 PO 次数'}
DIMENSION_COLUMNS = {'month': (('month', '月份'),), 'quarter': (('quarter', '自然季度'),), 'customer': (('customer_id', '客户编号'), ('customer', '客户')),
                     'product': (('keycode', 'Keycode'), ('product', '产品')),
                     'po': (('customer_id', '客户编号'), ('customer', '客户'), ('po', '客户 PO'))}
MAX_REPORT_ROWS = 1000
MAX_PLAN_HEADERS = 25000
_REPORT_CACHE = OrderedDict()
_REPORT_CACHE_LOCK = threading.Lock()
REPORT_CACHE_SECONDS = 180.0
_PLAN_LINE_CACHE = OrderedDict()
_PLAN_LINE_CACHE_BYTES = 0
_PLAN_LINE_CACHE_LOCK = threading.Lock()
MAX_PLAN_LINE_CACHE_BYTES = 64 * 1024 * 1024
_PLAN_LINE_FIELDS = ('ItemNo', 'CustomerItemNo', 'OrderQty', 'Unit', 'ShippingUnit',
                     'SOL_RecordID', 'DeliveryDate', 'Status', 'CHNItemName', 'ENGItemName')

REPORT_PROMPT = PURCHASE_PLAN_POLICY_PROMPT + '''\n只返回顶层JSON，禁parameters包装/SQL；scope是字段名，period只是其值，禁period字段。服务器计算。
action可选：plan_sales_detail明细/分组、plan_product_ranking产品排名、plan_business_ranking客户/产品/月/季度/PO排名、plan_sales_comparison两期销量/金额比较及差额贡献、next_delivery_products最近交期、plan_fulfillment_history按客户PO计次。
共同字段customer（客户名/编号，全部传空），可选keycode或keycodes（1至10个不同编号的精确并集，与keycode互斥）、po（精确筛选）、metric（quantity数量/amount销售额/batch_count客户PO次数）、group_by（detail/month/quarter/customer/product/po）、scope（period/history/future）。
scope为period必须start_date和end_date_exclusive（YYYY-MM-DD，每期最多366天）；history省略日期，统计到今天，future今天起。未指定时间的累计出货次数用history。next_delivery_products只用group_by:detail（或省略），返回客户/产品/PO明细；指定期间保留start_date和end_date_exclusive并找其中最早交期；无期间从今天起找。
plan_product_ranking另需limit整数1至100，最高传1，保留并列；metric按问题选。plan_sales_comparison另需compare_start_date和compare_end_date_exclusive，metric为amount或quantity单指标，本期减对比期；数量各单位独立，金额各币种独立，不把整个单位/币种单期无记录当零。
plan_sales_detail可用metrics选quantity/amount/batch_count，dimensions选month/quarter/customer/product/po（最多3维，[]为合计），替代metric/group_by。quarter为自然季度1—3、4—6、7—9、10—12月，跨年分开；季度销量和销售额用metrics:["quantity","amount"],dimensions:["quarter"]；组合维度不得遗漏，分单位/币种计算。
metrics/dimensions勿同时传不同的metric/group_by。旧plan_product_ranking/plan_fulfillment_history/next_delivery_products不接受metrics/dimensions数组，仍可传keycodes。
plan_business_ranking需dimensions单维数组、rank_metric、limit，metrics只选用户所问指标；未传metric/metrics则取rank_metric单指标。direction只允许desc/asc（默认desc）；数量分单位、金额分币种独立排名、保留并列；范围只含期间内有有效采购计划的实体。
plan_sales_comparison可选dimensions:["customer"]或["product"]，返回逐实体两期数量或金额、差额、变化比例和净差额贡献；quantity按单位、amount按币种独立，无dimensions为总量/总额比较。direction:asc/desc按差额排序，limit严格按所问前N名保留并列，问全部不传；只问增长/下降最多传limit:1；只看下降用change_filter:decrease，只看增长用increase，均看用all；下降最多用asc、下降最少用desc，增长最多用desc、增长最少用asc；最高/最低/最多/最少无前N时limit:1。比较不使用排名动作或rank_metric。缺价格不能补0，各单位/币种两期均有核验记录时才解释实体新增/消失。净差额贡献只说明计划数量/金额差额分布，不代表原因。增幅/降幅百分比排名暂不支持。
利润/回款/供应商/业务员/原因暂不支持，不能漏答；独立动作交复合规划。
最近一个月=含今天30天；上个月=上一自然月；今年=年初至今天，排除未来；近三月销售额按月列示。相对日期以服务器今天为准。
客户必须照传原文名称/编号，未指定客户才传空，不自行替换别名。多个Keycode必须全部放keycodes；合计用dimensions:[]，“K1和K2分别销量”用keycodes:["K1","K2"],dimensions:["product"]，同一产品的多个精确别名不会重复计数。
明细含采购计划号/PO/Keycode，无需澄清。国家、状态等额外过滤不支持时返回{"action":"clarify","question":"需要补充的一句问题"}，不能漏条件。具体出运单等单证另查。'''


def needs_business_report(question: str) -> bool:
    return requires_purchase_plan_report(question)


def _calendar_quarter_window(year, quarter):
    start = date(year, (quarter - 1) * 3 + 1, 1)
    end = date(year + 1, 1, 1) if quarter == 4 else date(year, quarter * 3 + 1, 1)
    return start, end


def _quarter_report_windows(question: str, *, now: datetime):
    """Resolve explicit calendar quarters before generic year/month hints.

    Preserve mention order (the first period is the comparison's current side),
    and carry a stated year across Q1/Q2 references in the same question.
    A bare grouping request such as 今年按季度 is not a quarter date filter.
    """
    text = str(question or '')
    years = {'今年': now.year, '本年': now.year, '本年度': now.year,
             '去年': now.year - 1, '前年': now.year - 2}
    year_words = '|'.join(sorted(years, key=len, reverse=True))
    pattern = re.compile(
        rf'(?<![a-z0-9])(?:(?P<year>20\d{{2}})\s*年?\s*|(?P<year_word>{year_words})\s*)?'
        r'(?:(?P<relative>本|这个|这|当前|上(?:一)?个?|下(?:一)?个?)季(?:度)?|'
        r'第?\s*(?P<number>[一二三四五六七八九十\d]+)\s*季(?:度)?|[qQ]\s*(?P<q>\d+)(?!\d))', re.I)
    mentions = []
    for match in pattern.finditer(text):
        prefix = text[max(0, match.start() - 30):match.start()]
        if re.search(r'(?:key\s*code|货号|客户产品编号|产品编号|\bpo)\s*(?:为|是|[:：=#])?\s*$', prefix, re.I):
            continue
        mentions.append(match)
    if not mentions:
        return None
    windows = []
    year_mentions = [int(m[0]) if m[0] else years[m[1]] for m in re.findall(rf'(20\d{{2}})年|({year_words})', text)]
    inherited_year = year_mentions[0] if len(set(year_mentions)) == 1 else now.year
    for match in mentions:
        year = int(match['year']) if match['year'] else years.get(match['year_word'], inherited_year)
        if match['relative']:
            year = int(match['year']) if match['year'] else years.get(match['year_word'], now.year)
            quarter = (now.month - 1) // 3 + 1
            offset = -1 if match['relative'].startswith('上') else 1 if match['relative'].startswith('下') else 0
            year, index = divmod(year * 4 + quarter - 1 + offset, 4)
            quarter = index + 1
        else:
            raw = match['number'] or match['q']
            quarter = {'一': 1, '二': 2, '三': 3, '四': 4}.get(raw)
            quarter = int(raw) if raw.isdigit() else quarter
            if quarter not in {1, 2, 3, 4}:
                _fail('自然季度只能是第一至第四季度；多个季度请分别写明，不能猜测范围。', 'query_clarification_needed')
        windows.append(_calendar_quarter_window(year, quarter))
        if not match['relative']:
            inherited_year = year
    remainder = text
    for match in reversed(mentions):
        remainder = remainder[:match.start()] + ' ' * (match.end() - match.start()) + remainder[match.end():]
    if re.search(r'\d\s*(?:月|[./-]\d)|最近.{0,4}(?:天|月)|过去.{0,4}(?:天|月)', remainder):
        _fail('季度与更细的日期条件同时出现，请明确最终日期范围，不能省略其中一个条件。', 'query_clarification_needed')
    if len(set(year_mentions)) > 1 and re.search(rf'20\d{{2}}年|{year_words}', remainder):
        _fail('请为每个比较年份写明季度，不能把未指定的年份替换为整年。', 'query_clarification_needed')
    if len(windows) == 1 and ('同比' in text or '环比' in text):
        if '同比' in text and '环比' in text:
            _fail('季度同比和环比是两个比较，请拆成两次查询。', 'query_clarification_needed')
        start = windows[0][0]
        if '同比' in text:
            previous = _calendar_quarter_window(start.year - 1, (start.month - 1) // 3 + 1)
        else:
            previous_day = start - timedelta(days=1)
            previous = _calendar_quarter_window(previous_day.year, (previous_day.month - 1) // 3 + 1)
        windows.append(previous)
    return windows


def resolved_report_windows(question: str, *, now: datetime):
    quarters = _quarter_report_windows(question, now=now)
    if quarters is not None:
        return quarters
    # A rolling month here is an explicit company convention: 30 days including today.
    if re.search(r'(?:最近|近|过去)(?:的)?(?:一|1)个月', question):
        end = now.date() + timedelta(days=1)
        return [(end - timedelta(days=30), end)]
    from .semantic_layer import resolve_time_windows
    # Identifier values such as Keycode Q1 are not quarter date filters.
    date_text = re.sub(r'((?:key\s*code|客户产品编号|产品编号|货号|\bpo)\s*(?:号|为|是|[:：=#])?\s*)[a-z0-9][a-z0-9._/-]*', r'\1', question, flags=re.I)
    windows = [(w.start.date(), w.end_exclusive.date()) for w in resolve_time_windows(date_text, now=now)]
    years = list(dict.fromkeys(re.findall(r'(?<!\d)(20\d{2})年', date_text)))
    if len(years) == 2:
        return [(date(int(y), 1, 1), date(int(y) + 1, 1, 1)) for y in years]
    if len(years) == 1 and not windows:
        windows = [(date(int(years[0]), 1, 1), date(int(years[0]) + 1, 1, 1))]
    if re.search(r'今年|本年|本年度', question) and not re.search(r'未来|全年计划|预计全年', question):
        windows = [(s, min(e, now.date() + timedelta(days=1))) if s.year == now.year else (s, e) for s, e in windows]
    return windows


def _pin_report_conditions(payload, question: str):
    """Fill only omitted controls grounded uniquely in the original question.

    Explicit values, including empty/invalid values, remain for the ordinary
    contract checks to reject. Identifiers, metrics and dimensions are never
    inferred here, and unsupported/nested fields are never removed.
    """
    payload = dict(payload)
    action = payload.get('action')
    if action not in ACTIONS:
        return payload
    if 'customer' not in payload:
        payload['customer'] = report_customer_scope(question)
    allowed = {'direction', 'limit'} if action in {'plan_product_ranking', 'plan_business_ranking'} else set()
    dimensions = payload.get('dimensions', [payload.get('group_by')])
    if action == 'plan_sales_comparison' and dimensions in (['customer'], ['product']):
        allowed = {'direction', 'limit', 'change_filter'}
    if allowed:
        controls = comparison_order_controls(question)
        for key in allowed & controls.keys():
            payload.setdefault(key, controls[key])
    return payload


def pin_report_dates(payload, question: str, *, now: datetime):
    payload = _pin_report_conditions(payload, question)
    windows = resolved_report_windows(question, now=now)
    comparison = payload.get('action') == 'plan_sales_comparison'
    same_period = bool(re.search(r'去年同期|上年同期|去年同时期|同比', question))
    sequential = '环比' in question
    if comparison and same_period and sequential:
        _fail('同比和环比需要两个独立比较，请分别提出或明确每项期间。', 'query_clarification_needed')
    if comparison and same_period:
        reference = re.sub(r'去年同期|上年同期|去年同时期|同比', '', question)
        current = resolved_report_windows(reference, now=now)
        if len(current) != 1:
            _fail('同期比较需要一个明确的本期范围，例如今年至今或最近一个月。', 'query_clarification_needed')
        def previous_year(day):
            return day.replace(year=day.year - 1, day=min(day.day, calendar.monthrange(day.year - 1, day.month)[1]))
        start, end = current[0]
        windows = [(start, end), (previous_year(start), previous_year(end - timedelta(days=1)) + timedelta(days=1))]
    if comparison and sequential and len(windows) == 1:
        start, end = windows[0]
        if re.search(r'(?:最近|近|过去)(?:的)?(?:一|1)个月', question):
            windows.append((start - (end - start), start))
        elif start.day == 1 and end == (date(start.year + 1, 1, 1) if start.month == 12 else date(start.year, start.month + 1, 1)):
            previous_end = start
            previous_day = start - timedelta(days=1)
            windows.append((previous_day.replace(day=1), previous_end))
        else:
            _fail('这项环比的基期尚不明确；请指定两个期间，或查询上个月、完整自然月或季度环比。', 'query_clarification_needed')
    expected = 2 if payload.get('action') == 'plan_sales_comparison' else 1
    if payload.get('action') == 'next_delivery_products':
        if len(windows) > 1:
            _fail('最近交期需指定一个明确期间，不能省略多个期间中的条件。', 'query_clarification_needed')
        if windows:
            payload['scope'] = 'period'
            payload['start_date'], payload['end_date_exclusive'] = (value.isoformat() for value in windows[0])
        else:
            payload.pop('start_date', None); payload.pop('end_date_exclusive', None)
            payload.pop('scope', None)
        return payload
    if _quarter_report_windows(question, now=now) is not None and len(windows) != expected:
        _fail('请为单期汇总指定一个季度，或为金额比较指定两个季度；不能遗漏问题中的期间。', 'query_clarification_needed')
    if comparison and len(windows) != 2:
        _fail('请明确本期和对比期，或指定同比、环比；不能由模型自行选择比较基期。', 'query_clarification_needed')
    if payload.get('scope') in {'history', 'future'} and not windows:
        payload.pop('start_date', None); payload.pop('end_date_exclusive', None)
        return payload
    if len(windows) == expected:
        payload['scope'] = 'period'
        for prefix, (start, end) in zip(('', 'compare_'), windows):
            payload[prefix + 'start_date'] = start.isoformat()
            payload[prefix + 'end_date_exclusive'] = end.isoformat()
    return payload


def _fail(message, code='agent_contract_mismatch'):
    raise ChangxiangAIQueryError(message, code=code)


def _period(payload, prefix=''):
    try:
        start, end = (date.fromisoformat(str(payload[prefix + key]))
                      for key in ('start_date', 'end_date_exclusive'))
    except (KeyError, ValueError, TypeError):
        _fail('请用完整年月日指定统计期间。')
    if not 0 < (end - start).days <= 366:
        _fail('每个统计期间应在一年以内。')
    return start, end


def _columns(*pairs):
    return tuple({'key': key, 'label': label} for key, label in pairs)


def _report_shape(payload):
    """Normalize additive contracts without silently dropping legacy fields."""
    action = payload.get('action')
    metrics = payload.get('metrics', [payload.get('metric', default_report_metric(payload))])
    if (not isinstance(metrics, list) or not 1 <= len(metrics) <= 3
            or any(not isinstance(m, str) or m not in METRIC_LABELS for m in metrics)
            or len(set(metrics)) != len(metrics)):
        _fail('指标应为不重复的 quantity、amount、batch_count 数组。')
    if 'metrics' in payload and 'metric' in payload and metrics != [payload['metric']]:
        _fail('metric 与 metrics 不能表达不同指标。')
    group = payload.get('group_by', 'detail')
    if not isinstance(group, str) or group not in {'detail', *DIMENSION_COLUMNS}:
        _fail('业务报表分组不受支持。')
    dimensions = payload.get('dimensions', [] if group == 'detail' else [group])
    if (not isinstance(dimensions, list) or len(dimensions) > 3
            or any(not isinstance(d, str) or d not in DIMENSION_COLUMNS for d in dimensions)
            or len(set(dimensions)) != len(dimensions)):
        _fail('分组应为最多三个不重复的 month、quarter、customer、product、po。')
    if 'dimensions' in payload and 'group_by' in payload and dimensions != ([] if group == 'detail' else [group]):
        _fail('group_by 与 dimensions 不能表达不同分组。')
    if action in {'next_delivery_products', 'plan_fulfillment_history', 'plan_product_ranking'} and ('metrics' in payload or 'dimensions' in payload):
        _fail('旧固定动作保留单指标契约；多指标或组合分组请使用 plan_sales_detail / plan_business_ranking。')
    if action == 'plan_sales_comparison':
        if metrics not in (['amount'], ['quantity']):
            _fail('期间比较每次支持销售金额或数量一个指标；PO 次数比较暂不支持。')
        if dimensions not in ([], ['customer'], ['product']):
            _fail('数量或销售金额期间比较支持总量，或按客户、产品一个维度比较。')
    if action == 'plan_business_ranking':
        if len(dimensions) != 1 or payload.get('rank_metric') not in metrics:
            _fail('排名需一个分组维度，rank_metric 必须属于所选 metrics。')
    direction = payload.get('direction', 'desc')
    if not isinstance(direction, str) or direction not in {'asc', 'desc'}:
        _fail('排序方向只支持 asc 或 desc。')
    if not isinstance(payload.get('change_filter', 'all'), str) or payload.get('change_filter', 'all') not in {'all', 'increase', 'decrease'}:
        _fail('差额筛选只支持 all、increase、decrease。')
    return tuple(metrics), tuple(dimensions)


def _validated(payload):
    action = payload.get('action')
    keys = {'action', 'customer', 'keycode', 'keycodes', 'po', 'scope', 'metric', 'group_by'}
    if action in {'plan_sales_detail', 'plan_business_ranking', 'plan_sales_comparison'}:
        keys |= {'metrics', 'dimensions'}
    scope = payload.get('scope', 'history' if action == 'plan_fulfillment_history' else 'period')
    if scope == 'period' or action == 'next_delivery_products':
        keys |= {'start_date', 'end_date_exclusive'}
    if action in {'plan_product_ranking', 'plan_business_ranking'}:
        keys |= {'metric', 'limit', 'direction'}
    if action == 'plan_business_ranking':
        keys.add('rank_metric')
    if action == 'plan_sales_comparison':
        keys |= {'compare_start_date', 'compare_end_date_exclusive', 'direction', 'limit', 'change_filter'}
    unsupported = set(payload) - keys
    if unsupported:
        _fail('业务报表包含不支持的字段：' + '、'.join(str(key)[:40] for key in sorted(unsupported, key=str)[:10]) + '；请仅使用该动作开放的字段。')
    if action not in ACTIONS or not {'action', 'customer'} <= set(payload):
        _fail('业务报表参数与开放查询契约不一致。')
    customer = payload.get('customer')
    if not isinstance(customer, str) or len(customer) > 120 or any(ord(c) < 32 for c in customer):
        _fail('客户条件格式不正确。')
    metrics, dimensions = _report_shape(payload)
    metric = metrics[0]
    limit = payload.get('limit', 10)
    if not isinstance(scope, str) or scope not in {'history', 'future', 'period'}:
        _fail('业务报表指标或时间范围不受支持。')
    if action == 'plan_sales_comparison' and (scope != 'period' or metric not in {'amount', 'quantity'}):
        _fail('期间比较必须保留两个明确期间和金额或数量单指标。')
    if action == 'plan_fulfillment_history' and metric != 'batch_count':
        _fail('出货次数必须按客户 PO 计次。')
    if action == 'next_delivery_products' and metric != 'quantity':
        _fail('最近交期报表展示产品数量，其他指标请指定日期范围。')
    if action == 'next_delivery_products' and payload.get('group_by', 'detail') != 'detail':
        _fail('最近交期固定保留交期、客户、产品和 PO 明细；group_by 只能为 detail 或省略。')
    if (action in {'plan_product_ranking', 'plan_business_ranking'} or 'limit' in payload) and (type(limit) is not int or not 1 <= limit <= 100):
        _fail('排名支持每组前 1 至 100 名。')
    if action == 'plan_sales_comparison' and not dimensions and any(k in payload for k in ('direction', 'limit', 'change_filter')):
        _fail('总额比较不做实体排序或筛选，请指定 customer 或 product 维度。')
    for key in ('keycode', 'po'):
        value = payload.get(key, '')
        if not isinstance(value, str) or len(value) > 160 or any(ord(c) < 32 for c in value):
            _fail('产品或客户 PO 条件格式不正确。')
    if 'keycodes' in payload:
        values = payload['keycodes']
        if ('keycode' in payload or not isinstance(values, list) or not 1 <= len(values) <= MAX_REPORT_KEYCODES
                or any(not isinstance(value, str) or not value.strip() or len(value) > 160 or any(ord(c) < 32 for c in value) for value in values)
                or len({value.strip().casefold() for value in values}) != len(values)):
            _fail(f'keycodes 应为 1 至 {MAX_REPORT_KEYCODES} 个不同精确编号，且不能同时传 keycode。')
    if action == 'next_delivery_products':
        if 'scope' in payload and scope != 'period':
            _fail('最近交期有期间时使用 period；无期间时从今天起查询。')
        periods = [_period(payload)] if 'start_date' in payload or 'end_date_exclusive' in payload else []
    else:
        periods = [] if scope != 'period' else [_period(payload)]
    if action == 'plan_sales_comparison':
        periods.append(_period(payload, 'compare_'))
    return action, customer.strip(), metric, limit, periods


def _valid_business_row(row, status_field='Status'):
    # Archiving is a storage/workflow property, not cancellation of historical sales.
    from .service import CANCELLED_STATUSES
    return _clean_text(row.get(status_field)) not in CANCELLED_STATUSES


def _headers(reader, module, label):
    cached = getattr(reader, 'validated_report_headers', None)
    if callable(cached):
        return cached(module, label)
    return ChangxiangAIQueryService._rows(reader, module, label)


def _report_detail_rows(reader, module, rid, child_table):
    cached = getattr(reader, 'validated_report_details', None)
    return cached(module, rid, child_table) if callable(cached) else _detail_rows(reader, module, rid, child_table)


def _po_parts(raw):
    # Splitting is used only to detect ambiguity or locate a supplied PO. It never
    # assigns a product's quantity to one member of a multi-PO header.
    return tuple(dict.fromkeys(p.strip().casefold() for p in re.split(r'[,，;；/、\n]+', raw) if p.strip()))


def _customer_key(row):
    return (_clean_text(row.get('CustomerNo')) or _clean_text(row.get('CustomerShortName'))).casefold()


def _plan_lines(reader, module, rid):
    """Reuse verified immutable-generation projections, bounded per worker.

    The source reader still validates publication before/after every report.
    Account permissions and generation are part of the key; no old-generation
    or administrator projection can satisfy a different reader's request.
    """
    global _PLAN_LINE_CACHE_BYTES
    # Compound reports share only data validated within their one request and
    # snapshot. Never satisfy that boundary from the cross-request worker cache.
    cached = getattr(reader, 'validated_report_details', None)
    if callable(cached):
        return cached(module, rid, 'PurchasePlansLine')
    state_dir = getattr(reader, 'state_dir', None)
    if state_dir is None:
        return _detail_rows(reader, module, rid, 'PurchasePlansLine')
    key = (str(state_dir.resolve()), getattr(reader, 'policy_fingerprint', ''),
           PURCHASE_PLAN_POLICY_VERSION, module.generation_id, rid)
    with _PLAN_LINE_CACHE_LOCK:
        cached = _PLAN_LINE_CACHE.get(key)
        if cached:
            _PLAN_LINE_CACHE.move_to_end(key)
            return cached[0]
    source = _detail_rows(reader, module, rid, 'PurchasePlansLine')
    rows = ValidatedRows(
        [dict({field: row.get(field) for field in _PLAN_LINE_FIELDS}, rid=_rid(row)) for row in source],
        source_warnings=getattr(source, 'source_warnings', ()),
        missing_identity_count=getattr(source, 'missing_identity_count', 0),
        unverified_parent_count=getattr(source, 'unverified_parent_count', 0),
    )
    size = sys.getsizeof(rows) + 512 + sum(sys.getsizeof(row) + sum(sys.getsizeof(v) for v in row.values()) for row in rows)
    with _PLAN_LINE_CACHE_LOCK:
        if key not in _PLAN_LINE_CACHE and size <= MAX_PLAN_LINE_CACHE_BYTES:
            _PLAN_LINE_CACHE[key] = (rows, size)
            _PLAN_LINE_CACHE_BYTES += size
            while _PLAN_LINE_CACHE_BYTES > MAX_PLAN_LINE_CACHE_BYTES:
                _, (_, removed) = _PLAN_LINE_CACHE.popitem(last=False)
                _PLAN_LINE_CACHE_BYTES -= removed
    return rows


def _customer_identities(headers, customer):
    """Prefer exact account names/codes; never silently combine fuzzy accounts."""
    if not customer:
        return None
    target = customer.casefold()
    exact = [h for h in headers if target in (_clean_text(h.get('CustomerNo')).casefold(), _clean_text(h.get('CustomerShortName')).casefold())]
    found = exact or [h for h in headers if any(target in _clean_text(h.get(k)).casefold() for k in ('CustomerNo', 'CustomerShortName'))]
    identities = {(_clean_text(h.get('CustomerNo')) or _clean_text(h.get('CustomerShortName'))).casefold() for h in found}
    if len(identities) > 1:
        names = sorted({_clean_text(h.get('CustomerShortName')) for h in found})
        _fail('匹配到多个客户：' + '、'.join(names[:8]) + '。请指定客户名称或编号。', 'source_ambiguous')
    return identities


def business_report(reader, payload, *, now: datetime) -> QueryAnswer:
    snapshot = getattr(reader, "detail_snapshot", None)
    if callable(snapshot):
        _validated(payload)
        generations = tuple(sorted((m.module_key, m.generation_id, m.row_count)
                            for m in reader.catalog() if m.table_name in {"PurchasePlans", "SalesOrders"}))
        key = (str(reader.state_dir.resolve()), getattr(reader, 'policy_fingerprint', ''), PURCHASE_PLAN_POLICY_VERSION,
               generations, now.date().isoformat(),
               json.dumps(payload, sort_keys=True, ensure_ascii=False))
        with _REPORT_CACHE_LOCK:
            cached = _REPORT_CACHE.get(key)
            if cached and time.monotonic() - cached[0] < REPORT_CACHE_SECONDS:
                _REPORT_CACHE.move_to_end(key)
                return cached[1]
        with snapshot() as snapshot_reader:
            result = _business_report(snapshot_reader, payload, now=now)
        with _REPORT_CACHE_LOCK:
            _REPORT_CACHE[key] = (time.monotonic(), result)
            _REPORT_CACHE.move_to_end(key)
            while len(_REPORT_CACHE) > 16:
                _REPORT_CACHE.popitem(last=False)
        return result
    return _business_report(reader, payload, now=now)


def _business_report(reader, payload, *, now: datetime) -> QueryAnswer:
    action, customer, metric, limit, periods = _validated(payload)
    metrics, dimensions = _report_shape(payload)
    scope = payload.get('scope', 'history' if action == 'plan_fulfillment_history' else 'period')
    keycode, po = payload.get('keycode', '').strip(), payload.get('po', '').strip()
    keycodes = tuple(value.strip() for value in payload.get('keycodes', ([keycode] if keycode else [])))
    group_by = payload.get('group_by', 'detail')
    started = time.monotonic()
    def check():
        request_budget = getattr(reader, 'check_report_budget', None)
        if callable(request_budget):
            request_budget()
        if time.monotonic() - started > 120:
            _fail('完整明细读取耗时较长，请缩短期间或限定客户后重试。', 'query_timeout')

    module = ChangxiangAIQueryService._module(reader, 'PurchasePlans')
    headers = _headers(reader, module, '采购计划')
    headers = resolve_plan_versions(headers, load_lines=lambda header: _plan_lines(reader, module, _rid(header)), enabled=True)
    identities = _customer_identities(headers, customer)
    selected, undated = [], 0
    po_hint = any(keycode and keycode.casefold() in _po_parts(_clean_text(h.get('CustomerContractNo'))) for h in headers)
    for h in headers:
        identity = _customer_key(h)
        if not _valid_business_row(h) or (identities is not None and identity not in identities):
            continue
        try:
            headers.assert_resolved(h)
        except SourceIntegrityError as exc:
            _fail(str(exc), exc.code)
        if po and po.casefold() not in _po_parts(_clean_text(h.get('CustomerContractNo'))):
            continue
        day = _business_date(h.get('ShippingDate'))  # Q8 label: 交货日期 (not PurchShippingDate).
        if day is None:
            undated += 1
        elif ((action == 'next_delivery_products' and (any(start <= day < end for start, end in periods) if periods else day >= now.date()))
              or (action != 'next_delivery_products' and ((scope == 'history' and day <= now.date())
                  or (scope == 'future' and day >= now.date())
                  or any(start <= day < end for start, end in periods)))):
            selected.append((day, h))
    if len(selected) > MAX_PLAN_HEADERS:
        _fail(f'符合条件的采购计划超过 {MAX_PLAN_HEADERS} 张，请缩小期间或指定客户。', 'query_scope_too_large')
    if undated:
        _fail(f'{undated} 张采购计划缺少交货日期，无法确认期间归属或最近交期；请补齐后统计。', 'source_incomplete')
    selected.sort(key=lambda pair: (pair[0], _rid(pair[1])))
    sales_module = ChangxiangAIQueryService._module(reader, 'SalesOrders')
    sales_headers = _headers(reader, sales_module, '销售合同')
    sales_index = defaultdict(list)
    for h in sales_headers:
        sales_index[_clean_text(h.get('SalesOrderNo')).casefold()].append(h)
    details_cache = {}
    warnings = ['口径：采购计划主表交货日期及产品明细数量；按公司约定回答出货，不能证明物理运输已经完成。',
                '保留历史归档计划；排除明确取消的计划及能准确关联到的已取消销售合同。',
                '仅使用已发布的畅想镜像源数据；镜像页面的本地编辑覆盖不参与本次计算。']
    warnings.extend(getattr(headers, 'source_warnings', ()))
    warnings.extend(getattr(sales_headers, 'source_warnings', ()))
    need_amount = 'amount' in metrics
    if need_amount:
        warnings.append('销售金额/产值按采购计划数量 × 关联销售单价计算，分销售币种；不代表生产成本、已出运收入或回款。')
    all_rows, nearest = [], None
    missing_price, unknown_sales, date_differences = 0, 0, 0
    used_line_ids, matched_primary = set(), defaultdict(set)
    used_plan_numbers = {}
    incomplete_identity = False
    for day, header in selected:
        check()
        if nearest is not None and action == 'next_delivery_products' and day > nearest:
            break
        lines = _plan_lines(reader, module, _rid(header))
        if keycodes and not any(matches_keycode(line, code) for line in lines for code in keycodes):
            continue
        order_key = _clean_text(header.get('SalesOrderNo')).casefold()
        matches = sales_index.get(order_key, []) if order_key else []
        if len(matches) > 1:
            _fail('采购计划关联的销售合同号不唯一，无法安全统计。', 'source_ambiguous')
        sales_header = matches[0] if matches else None
        if sales_header and header.get('CustomerNo') and sales_header.get('CustomerNo') and (
                _clean_text(header['CustomerNo']).casefold() != _clean_text(sales_header['CustomerNo']).casefold()):
            _fail('采购计划与关联销售合同的客户编号互相矛盾，不能使用其他客户的状态或价格统计。', 'source_integrity_failed')
        if sales_header is not None and not _valid_business_row(sales_header, 'SalesOrderStatus'):
            continue
        warnings.extend(getattr(lines, 'source_warnings', ()))
        incomplete_identity |= bool(getattr(lines, 'missing_identity_count', 0) or getattr(lines, 'unverified_parent_count', 0))
        relevant_header = False
        for line in lines:
            check()
            matching_codes = [code for code in keycodes if matches_keycode(line, code)]
            if not _valid_business_row(line) or (keycodes and not matching_codes):
                continue
            qty = _decimal(line.get('OrderQty'), field_name='OrderQty')
            if qty < 0:
                _fail('采购计划明细存在负数量，请先确认冲销口径。', 'source_invalid')
            if qty == 0:
                continue
            item, unit = _clean_text(line.get('ItemNo')), _unit(line)
            primary = primary_keycode(line)
            if not item:
                _fail('采购计划明细缺少 Keycode，无法完整统计产品。', 'source_incomplete')
            row_id = _rid(line)
            if row_id:
                unique = (_rid(header), row_id.casefold())
                if unique in used_line_ids:
                    _fail('采购计划明细出现重复行标识，无法安全去重。', 'source_integrity_failed')
                used_line_ids.add(unique)
            else:
                incomplete_identity = True
            for code in matching_codes:
                matched_primary[code].add(primary.casefold())
                if len(matched_primary[code]) > 1:
                    _fail('此客户产品编号对应多个不同的主 Keycode，请指定完整产品编号。', 'source_ambiguous')
            if po and len(_po_parts(_clean_text(header.get('CustomerContractNo')))) > 1:
                _fail('该 PO 所在计划包含多个客户 PO，产品数量未分配到单个 PO，无法准确筛选。', 'source_ambiguous')
            plan_no = _clean_text(header.get('PurchasePlanNo'))
            plan_key = (_customer_key(header), plan_no.casefold())
            if plan_no and plan_key in used_plan_numbers and used_plan_numbers[plan_key] != _rid(header):
                _fail('同一采购计划号存在多个源记录，无法确认是否重复或拆分，已停止汇总以免重复计算。', 'source_ambiguous')
            if plan_no:
                used_plan_numbers[plan_key] = _rid(header)
            relevant_header = True
            line_day = _business_date(line.get('DeliveryDate'))
            date_differences += int(line_day is not None and line_day != day)
            currency, amount = '', None
            if need_amount:
                if sales_header:
                    so_rid = _rid(sales_header)
                    if so_rid not in details_cache:
                        sale_lines = _report_detail_rows(reader, sales_module, so_rid, 'SalesOrdersline')
                        warnings.extend(getattr(sale_lines, 'source_warnings', ()))
                        incomplete_identity |= bool(getattr(sale_lines, 'missing_identity_count', 0) or getattr(sale_lines, 'unverified_parent_count', 0))
                        details_cache[so_rid] = sale_lines
                    linked_id = _clean_text(line.get('SOL_RecordID')).casefold()
                    sale_lines = details_cache[so_rid]
                    candidates = [s for s in sale_lines if linked_id and _rid(s).casefold() == linked_id]
                    # Older records may lack SOL_RecordID. Exact order + product + unit
                    # is safe only when it identifies exactly one line.
                    if not linked_id:
                        candidates = [s for s in sale_lines if _clean_text(s.get('ItemNo')).casefold() == item.casefold() and _unit(s) == unit]
                    if len(candidates) == 1:
                        sale = candidates[0]
                        customer_ok = (not header.get('CustomerNo') or not sales_header.get('CustomerNo')
                                       or _clean_text(header.get('CustomerNo')).casefold() == _clean_text(sales_header.get('CustomerNo')).casefold())
                        if (_clean_text(sale.get('ItemNo')).casefold() == item.casefold() and _unit(sale) == unit
                                and _valid_business_row(sale) and customer_ok):
                            currency = _clean_text(sales_header.get('Currency')).upper()
                            if currency and sale.get('SalesPrice') not in (None, ''):
                                price = _decimal(sale.get('SalesPrice'), field_name='SalesPrice')
                                if price >= 0:
                                    amount = qty * price
                if amount is None:
                    missing_price += 1
            nearest = day if nearest is None else nearest
            all_rows.append({'delivery': day.isoformat(), 'day': day,
                             'customer': _clean_text(header.get('CustomerShortName')) or '未填写',
                             'customer_id': _customer_key(header),
                             'po': _clean_text(header.get('CustomerContractNo')) or '未填写',
                             'plan_no': _clean_text(header.get('PurchasePlanNo')) or _rid(header),
                             'keycode': primary, 'item_no': item, 'product': _clean_text(line.get('CHNItemName')) or _clean_text(line.get('ENGItemName')) or '—',
                             'unit': unit, 'qty': qty, 'currency': currency, 'amount': amount})
        if relevant_header and action == 'plan_sales_comparison' and dimensions == ('customer',) and not _clean_text(header.get('CustomerNo')):
            _fail('采购计划缺少客户编号，不能仅凭客户名称合并期间差额。', 'source_incomplete')
        if relevant_header and sales_header is None:
            unknown_sales += 1
    if unknown_sales:
        warnings.append(f'{unknown_sales} 张计划未找到关联销售合同，无法进一步核对销售合同取消状态。')
    if date_differences:
        warnings.append(f'{date_differences} 行产品交期与主表不同；本次统一按采购计划主表交货日期归属期间。')
    if any(r['day'] > now.date() for r in all_rows):
        warnings.append('所选期间包含未来交货的计划；数量和金额属于计划口径。')
    if any(r['po'] == '未填写' for r in all_rows):
        warnings.append('部分计划未填写客户 PO，明细保留标记，不猜配号码。')
    if any(re.search(r'[,，;；/、\n]', r['po']) for r in all_rows):
        warnings.append('多 PO 计划保留整组 PO 原文；现有计划未提供逐产品分配关系，不拆分猜配。')
    if any(r['unit'] == '未标单位' for r in all_rows):
        warnings.append('未标单位的数量单列，不与其他单位合并。')
    if 'batch_count' in metrics:
        warnings.append('出货次数按客户身份 + 客户 PO 去重，同一个 PO 跨计划、日期和产品行只算一次；这不是运输车次。')
    if any(r['item_no'] != r['keycode'] for r in all_rows):
        warnings.append('Keycode 按源数据的明确双编号格式识别，产品归入主编号；完整原始编号保留在明细中。')
    cutoff = min(module.activated_at, sales_module.activated_at)
    common = dict(cutoff_label=_cutoff_label(cutoff), source_generation=module.generation_id + ',' + sales_module.generation_id,
                  query_filters=tuple(f'采购计划交货日期 >= {start}，< {end}' for start, end in periods)
                  + ((f'采购计划交货日期 {"<=" if scope == "history" else ">="} {now.date()}',) if not periods else ()) + (f'客户：{customer or "全部"}',)
                  + ((f'Keycode 精确别名：{"、".join(keycodes)}',) if keycodes else ()) + ((f'客户 PO：{po}',) if po else ()),
                  evidence=('PurchasePlans.ShippingDate（交货日期）及完整 PurchasePlansLine.OrderQty；不采用 PurchShippingDate（采购交期）。',),
                  query_plan=('按已确认口径筛选采购计划，读取完整产品明细，服务器按单位/币种精确计算。',),
                  business_policy_version=PURCHASE_PLAN_POLICY_VERSION,
                  verification_status='partial' if unknown_sales or incomplete_identity else 'verified')
    if need_amount:
        common['evidence'] += ('按完整销售合同号及 SOL_RecordID 关联销售明细；缺少行关联标识时仅允许合同内唯一 Keycode + 单位匹配。',)
    # Detect a publication switch even if the last detail belonged to the other module.
    latest = {m.table_name: m.generation_id for m in reader.catalog() if m.table_name in {'PurchasePlans', 'SalesOrders'}}
    if latest.get('PurchasePlans') != module.generation_id or latest.get('SalesOrders') != sales_module.generation_id:
        _fail('查询期间镜像批次已更新，请重试以获得同一批次的结果。', 'source_changed')
    if datetime.fromtimestamp(cutoff, tz=now.tzinfo).date() < now.date():
        warnings.append('镜像更新早于今天，统计仅覆盖所显示的更新时点。')
    unmatched_codes = [code for code in keycodes if not matched_primary[code]]
    if unmatched_codes and all_rows:
        common['verification_status'] = 'insufficient'
        warnings.append('以下所问 Keycode 在选定范围内没有可核验的正数量记录：' + '、'.join(unmatched_codes) + '；不能解释为销量为零，其余产品保留已核验明细。')
    if missing_price:
        common['verification_status'] = 'insufficient'
        return _answer(action, f'无法确认完整销售金额：{len(all_rows)} 行采购计划产品中，有 {missing_price} 行无法唯一关联销售价格或币种。请补齐后再比较金额或判断最高产品。', [], (), warnings, common,
                       facts=({'label': '待核对价格的产品行', 'value': str(missing_price)},))
    if not all_rows:
        common['verification_status'] = 'insufficient'
        title = '当前镜像未找到符合条件、数量大于零的有效采购计划产品；不能据此认定历史出货次数或销量为零。'
        if keycode and po_hint:
            title += f' {keycode} 出现在客户 PO 字段中，可能是 PO 而不是 Keycode；请按客户 PO 查询或提供产品 Keycode。'
        return _answer(action, title, [], (), warnings, common)
    ambiguous_po = sum(not r['customer_id'] or r['po'] == '未填写' or len(_po_parts(r['po'])) != 1 for r in all_rows)
    if ('batch_count' in metrics or 'po' in dimensions) and ambiguous_po:
        common['verification_status'] = 'insufficient'
        return _answer(action, f'已找到采购计划产品，但 {ambiguous_po} 行缺少客户身份/PO，或属于多个 PO 未分配的计划，无法确定完整出货次数；未把它们猜算为一次或零次。', [], (), warnings, common)
    if action == 'plan_sales_comparison' and dimensions:
        return _comparison_by_dimension(action, all_rows, dimensions, periods, payload, warnings, common, metric=metric)
    if action == 'plan_sales_comparison' and metric == 'quantity':
        return _quantity_comparison(action, all_rows, periods, warnings, common)
    if action == 'plan_sales_comparison':
        sums = [defaultdict(Decimal), defaultdict(Decimal)]
        for row in all_rows:
            for i, (start, end) in enumerate(periods):
                if start <= row['day'] < end:
                    sums[i][row['currency']] += row['amount']
        records = []
        for currency in sorted(set(sums[0]) | set(sums[1])):
            current, previous = sums[0].get(currency), sums[1].get(currency)
            difference = current - previous if current is not None and previous is not None else None
            rate = difference / previous * 100 if difference is not None and previous is not None and previous > 0 else None
            records.append({'currency': currency, 'current': _format_decimal(current) if current is not None else '无记录',
                            'previous': _format_decimal(previous) if previous is not None else '无记录',
                            'difference': _format_decimal(difference) if difference is not None else '无法确定',
                            'rate': f'{rate.quantize(Decimal("0.01"))}%' if rate is not None else '无法计算（基期缺失或非正数）'})
        title = f'按采购计划交期计算销售金额：{periods[0][0]} 至 {periods[0][1] - timedelta(days=1)}，对比 {periods[1][0]} 至 {periods[1][1] - timedelta(days=1)}。差额为本期减对比期，分币种列示。'
        if any(currency not in sums[0] or currency not in sums[1] for currency in set(sums[0]) | set(sums[1])):
            title = '至少一个币种在某期间没有可核验记录，无法确认完整销售额差异；未将缺失记录当作零。' + title
            common['verification_status'] = 'insufficient'
        return _answer(action, title, records, _columns(('currency','币种'),('current','本期销售额'),('previous','对比期销售额'),('difference','差额'),('rate','变化比例')), warnings, common)
    if 'metrics' in payload or 'dimensions' in payload or action == 'plan_business_ranking' or 'quarter' in dimensions:
        return _combined_report(action, all_rows, metrics, dimensions, payload, warnings, common)
    groups, labels, totals = defaultdict(Decimal), {}, defaultdict(Decimal)
    quantities = defaultdict(Decimal)
    po_groups = defaultdict(set)
    all_pos = set()
    products = {r['keycode'].casefold() for r in all_rows}
    customers = {r['customer_id'] for r in all_rows}
    for row in all_rows:
        quantities[row['unit']] += row['qty']
        po_key = (row['customer_id'], row['po'].casefold())
        if row['customer_id'] and row['po'] != '未填写' and len(_po_parts(row['po'])) == 1:
            all_pos.add(po_key)
        value = row['amount'] if metric == 'amount' else row['qty']
        unit = row['currency'] if metric == 'amount' else row['unit']
        if action == 'plan_product_ranking' or group_by == 'product':
            key = (unit if metric != 'batch_count' else '次', row['keycode'].casefold())
        elif group_by == 'month':
            key = (row['delivery'][:7], unit if metric != 'batch_count' else '次')
        elif group_by == 'customer':
            key = (row['customer_id'], unit if metric != 'batch_count' else '次')
        elif group_by == 'po':
            key = (po_key, unit if metric != 'batch_count' else '次')
        else:
            key = (row['delivery'], row['customer_id'], row['plan_no'], row['po'], row['keycode'].casefold(), unit)
        if key not in labels:
            labels[key] = {k: row[k] for k in ('delivery', 'customer', 'po', 'plan_no', 'keycode', 'item_no', 'product')}
            labels[key]['month'] = row['delivery'][:7]
        elif group_by == 'detail' and action != 'plan_product_ranking':
            originals = set(labels[key]['item_no'].split('；')) | {row['item_no']}
            labels[key]['item_no'] = '；'.join(sorted(originals))
        labels[key]['unit'] = unit
        groups[key] += value
        totals[unit] += value
        po_groups[key].add(po_key)
    # Detail rows keep quantities for auditing a PO-count answer. Grouped counts
    # are independent set cardinalities; monthly counts are not additive.
    if metric == 'batch_count' and (group_by != 'detail' or action == 'plan_product_ranking'):
        for key in groups:
            groups[key] = Decimal(len(po_groups[key])); labels[key]['unit'] = '次'
        if group_by == 'month':
            warnings.append('逐月 PO 次数分别去重，同一个 PO 可出现在多个月；总次数单独去重，不能直接相加。')
    records = [{**labels[k], 'value': _format_decimal(v)} for k, v in groups.items()]
    if action == 'plan_product_ranking':
        direction = payload.get('direction', 'desc')
        records.sort(key=lambda r: (r['unit'], Decimal(r['value']) * (1 if direction == 'asc' else -1), r['keycode']))
        ranked, previous, positions, ranks = [], {}, defaultdict(int), {}
        for row in records:
            unit, value = row['unit'], row['value']; positions[unit] += 1
            if previous.get(unit) != value:
                ranks[unit] = positions[unit]; previous[unit] = value
            if ranks[unit] <= limit:
                ranked.append({**row, 'rank': str(ranks[unit])})
        records = ranked
        metric_label = {'amount':'销售金额', 'quantity':'计划数量', 'batch_count':'客户 PO 次数'}[metric]
        title = f'按采购计划口径统计 {len(products)} 个有有效记录的 Keycode，按{metric_label}{"从低到高" if direction == "asc" else "从高到低"}分别列出各{"币种" if metric == "amount" else "单位"}前 {limit} 名，保留并列；不含没有有效采购计划的产品。'
        columns = _columns(('rank','排名'),('keycode','Keycode'),('product','产品'),('value',metric_label),('unit','币种' if metric == 'amount' else '单位'))
        visible = {column['key'] for column in columns}
        records = [{key:value for key,value in row.items() if key in visible} for row in records]
    else:
        records.sort(key=lambda r: (r['delivery'], r['customer'], r['po'], r['keycode']))
        prefix = f'最近交货日期为 {nearest}，' if action == 'next_delivery_products' and nearest else ''
        summary = f'销售金额 {_format_quantities(totals)}' if metric == 'amount' else f'数量 {_format_quantities(quantities)}'
        if metric == 'batch_count':
            summary = f'出货次数为 {len(all_pos)} 次（按客户 PO 去重），' + summary
        title = prefix + f'按采购计划交货日期及数量口径，{summary}，涉及 {len(products)} 个不同 Keycode、{len(customers)} 个客户。'
        metric_label = '销售金额' if metric == 'amount' else '客户 PO 次数' if metric == 'batch_count' and group_by != 'detail' else '计划数量'
        value_columns = (('value',metric_label),('unit','币种' if metric == 'amount' else '单位'))
        if group_by == 'detail':
            title += f' 以下为全部 {len(records)} 行计划 / PO / 产品明细。'
            columns = _columns(('delivery','交货日期'),('customer','客户'),('po','客户 PO（计划原文）'),('plan_no','采购计划'),('keycode','Keycode'),('item_no','完整原始产品编号'),('product','产品'),*value_columns)
        else:
            dimensions = {'month':(('month','月份'),), 'customer':(('customer','客户'),),
                          'product':(('keycode','Keycode'),('product','产品')),
                          'po':(('customer','客户'),('po','客户 PO（计划原文）'))}[group_by]
            columns = _columns(*dimensions, *value_columns)
            # Grouped rows must not falsely attribute an aggregate to the first
            # document, product or date that happened to contribute to it.
            visible = {c['key'] for c in columns}
            records = [{k:v for k,v in row.items() if k in visible} for row in records]
    facts = ({'label':'不同产品（Keycode 去重）','value':str(len(products))},
             {'label':'客户数','value':str(len(customers))},
             {'label':'数量/金额合计（分单位或币种）','value':_format_quantities(totals if metric == 'amount' else quantities)})
    if metric == 'batch_count':
        facts = ({'label':'出货次数（客户 PO 去重）','value':f'{len(all_pos)} 次'},) + facts
    return _answer(action, title, records, columns, warnings, common,
                   facts=facts)


def _dimension_key(row, dimensions):
    values = {'month': row['delivery'][:7], 'quarter': _quarter_label(row['day']), 'customer': row['customer_id'],
              'product': row['keycode'].casefold(), 'po': (row['customer_id'], row['po'].casefold())}
    return tuple(values[d] for d in dimensions)


def _dimension_labels(row, dimensions):
    available = {**row, 'month': row['delivery'][:7], 'quarter': _quarter_label(row['day'])}
    return {key: available[key] for dim in dimensions for key, _ in DIMENSION_COLUMNS[dim]}


def _dimension_columns(dimensions):
    return _columns(*dict(pair for dim in dimensions for pair in DIMENSION_COLUMNS[dim]).items())


def _quarter_label(day):
    # A year-qualified key is chronologically sortable and never merges Q1 of
    # different years, including history queries spanning more than one year.
    return f'{day.year:04d}-Q{(day.month - 1) // 3 + 1}'


def _metric_values(rows, metric):
    if metric == 'batch_count':
        return {'次': Decimal(len({(r['customer_id'], r['po'].casefold()) for r in rows}))}
    result = defaultdict(Decimal)
    for row in rows:
        result[row['currency'] if metric == 'amount' else row['unit']] += row['amount'] if metric == 'amount' else row['qty']
    return result


def _ranked(items, *, direction, limit):
    """Rank complete groups separately by unit/currency, retaining cutoff ties."""
    ordered = sorted(items, key=lambda item: (item['ranking_unit'],
                      item['_score'] * (1 if direction == 'asc' else -1), str(item['_identity'])))
    positions, previous, ranks = defaultdict(int), {}, {}
    for item in ordered:
        unit, value = item['ranking_unit'], item['_score']
        positions[unit] += 1
        if unit not in previous or previous[unit] != value:
            ranks[unit] = positions[unit]
            previous[unit] = value
        if limit is None or ranks[unit] <= limit:
            yield {**item, 'rank': str(ranks[unit])}


def _combined_report(action, rows, metrics, dimensions, payload, warnings, common):
    if any(d in dimensions for d in ('customer', 'po')) and any(not r['customer_id'] for r in rows):
        _fail('客户身份缺失，无法可靠按客户或客户 PO 分组。', 'source_incomplete')
    grouped = defaultdict(list)
    labels = {}
    for row in rows:
        key = _dimension_key(row, dimensions)
        grouped[key].append(row)
        labels.setdefault(key, _dimension_labels(row, dimensions))
    records = []
    ranking = action == 'plan_business_ranking'
    if ranking:
        rank_metric = payload['rank_metric']
        scores = [{'_identity': key, '_score': value, 'ranking_unit': unit}
                  for key, group in grouped.items() for unit, value in _metric_values(group, rank_metric).items()]
        for winner in _ranked(scores, direction=payload.get('direction', 'desc'), limit=payload.get('limit', 10)):
            key, unit = winner['_identity'], winner['ranking_unit']
            # Supplementary indicators refer to exactly the rows represented by
            # the ranking partition, never a different currency/unit universe.
            group = [r for r in grouped[key] if rank_metric == 'batch_count'
                     or (r['currency'] if rank_metric == 'amount' else r['unit']) == unit]
            for measure in metrics:
                for metric_unit, value in sorted(_metric_values(group, measure).items()):
                    records.append({**labels[key], 'rank': winner['rank'], 'ranking_unit': unit,
                                    'metric': METRIC_LABELS[measure], 'value': _format_decimal(value), 'unit': metric_unit})
        title = (f'按采购计划口径及{METRIC_LABELS[rank_metric]}，对期间内有有效记录的实体'
                 f'{"从低到高" if payload.get("direction") == "asc" else "从高到低"}排名，分单位或币种取前 {payload.get("limit", 10)} 名并保留并列。'
                 '其他指标仅统计该排名单位/币种所对应的同一批产品行；不含没有有效采购计划的实体。')
    else:
        for key in sorted(grouped, key=str):
            for measure in metrics:
                for unit, value in sorted(_metric_values(grouped[key], measure).items()):
                    records.append({**labels[key], 'metric': METRIC_LABELS[measure], 'value': _format_decimal(value), 'unit': unit})
        title = '按采购计划交货日期及数量口径，' + ('按' + ' × '.join({'month':'月份','quarter':'自然季度','customer':'客户','product':'产品','po':'客户 PO'}[d] for d in dimensions) + '汇总' if dimensions else '统计全部所选范围') + '；各项指标按单位或币种分别列示。'
    if 'quarter' in dimensions:
        warnings.append('自然季度为 1—3 月、4—6 月、7—9 月、10—12 月，年份分别统计；只计查询期间内的计划，未完整覆盖的季度不推算全季，未找到记录的季度不补零。')
    if 'batch_count' in metrics:
        warnings.append('每个分组独立按客户身份 + PO 去重；同一 PO 可跨月份、季度、产品或排名分区出现，分组次数不能相加当总次数。')
    columns = (_columns(('rank', '排名'), ('ranking_unit', '排名单位/币种')) if ranking else ()) + _dimension_columns(dimensions) + _columns(('metric', '指标'), ('value', '数值'), ('unit', '单位/币种'))
    facts = tuple({'label': '全部所选范围 · ' + METRIC_LABELS[m], 'value': _format_quantities(_metric_values(rows, m))} for m in metrics)
    return _answer(action, title, records, columns, warnings, common, facts=facts)


def _comparison_by_dimension(action, rows, dimensions, periods, payload, warnings, common, *, metric='amount'):
    if dimensions == ('customer',) and any(not r['customer_id'] for r in rows):
        _fail('客户身份缺失，无法可靠分解期间差额。', 'source_incomplete')
    grouped, labels = {}, {}
    totals = [defaultdict(Decimal), defaultdict(Decimal)]
    quantity = metric == 'quantity'
    partition_field, value_field = ('unit', 'qty') if quantity else ('currency', 'amount')
    partition_label, measure_label = ('单位', '数量') if quantity else ('币种', '销售额')
    for row in rows:
        identity = _dimension_key(row, dimensions)
        partition = row[partition_field]
        key = (identity, partition)
        labels.setdefault(identity, _dimension_labels(row, dimensions))
        values = grouped.setdefault(key, [None, None])
        for index, (start, end) in enumerate(periods):
            if start <= row['day'] < end:
                values[index] = (values[index] or Decimal(0)) + row[value_field]
                totals[index][partition] += row[value_field]
    records = []
    for (identity, partition), values in grouped.items():
        current, previous = values
        complete_partition = (partition in totals[0] and partition in totals[1]
                              and not (quantity and partition == '未标单位'))
        difference = ((current if current is not None else Decimal(0)) -
                      (previous if previous is not None else Decimal(0))) if complete_partition else None
        net = totals[0][partition] - totals[1][partition] if complete_partition else None
        rate = difference / previous * 100 if difference is not None and previous is not None and previous > 0 else None
        contribution = difference / net * 100 if difference is not None and net != 0 and net is not None else None
        unknown_unit = quantity and partition == '未标单位'
        records.append({**labels[identity], partition_field: partition,
                        'current': _format_decimal(current) if current is not None else '无记录',
                        'previous': _format_decimal(previous) if previous is not None else '无记录',
                        'difference': _format_decimal(difference) if difference is not None else '无法确定',
                        'rate': f'{rate.quantize(Decimal("0.01"))}%' if rate is not None else '无法计算（单位不明确）' if unknown_unit else '无法计算（基期无记录或非正数）',
                        'contribution': f'{contribution.quantize(Decimal("0.01"))}%' if contribution is not None else '无法计算（单位不明确）' if unknown_unit else '无法计算（净差额为零或期间缺失）',
                        'change_status': '本期新增记录' if previous is None else '本期无记录' if current is None else '两期都有记录',
                        '_identity': identity, '_score': difference, 'ranking_unit': partition})
    unverified = [r for r in records if r['_score'] is None]
    verified = [r for r in records if r['_score'] is not None]
    change_filter = payload.get('change_filter', 'all')
    filtered = [r for r in verified if change_filter == 'all' or (r['_score'] > 0 if change_filter == 'increase' else r['_score'] < 0)]
    selected = list(_ranked(filtered, direction=payload.get('direction', 'desc'), limit=payload.get('limit')))
    # Unknown partitions remain visible even when selecting the largest changes.
    # They cannot compete with known differences or disappear behind a top-N.
    selected.extend(unverified)
    columns = _dimension_columns(dimensions) + _columns((partition_field, partition_label),('current','本期' + measure_label),('previous','对比期' + measure_label),('difference','数量差额' if quantity else '差额'),('rate','变化比例'),('contribution','净差额贡献率'),('change_status','记录变化'))
    visible = {c['key'] for c in columns}
    title = (f'按采购计划口径比较 {periods[0][0]} 至 {periods[0][1] - timedelta(days=1)} 与 '
             f'{periods[1][0]} 至 {periods[1][1] - timedelta(days=1)}，按{"客户" if dimensions == ("customer",) else "产品"}和{partition_label}分解{measure_label}差额；本期减对比期。')
    if unverified:
        common = {**common, 'verification_status': 'insufficient'}
        title += f'部分{partition_label}缺少期间记录或未明确单位，其差额和贡献不能确定；这些行单独保留，不参与增减排名。'
    if change_filter != 'all':
        title += (' 仅列' + ('增加' if change_filter == 'increase' else '下降') + '的实体；')
        if not filtered and not unverified:
            title += '所选完整范围内没有符合该增减方向的实体。'
    if 'limit' in payload:
        title += f' 每个{partition_label}按差额{"从低到高" if payload.get("direction") == "asc" else "从高到低"}取前 {payload["limit"]} 名，保留并列。'
    warnings.extend((f'两期该{partition_label}均有完整记录时，实体单期无记录表示该期没有该实体的计划{measure_label}贡献；不等于其全部经营事实为零。',
                     f'净差额贡献率=实体差额÷所选完整范围该{partition_label}净差额；筛选/取前N不改变分母，可能为负或超过100%，不代表因果原因。'))
    if quantity:
        warnings.append('数量比较不换算或合并不同单位，不根据销售价格推算数量；零数量计划行不计入有效出货记录。')
    facts = tuple({'label': f'{partition} 全部所选范围净差额', 'value': _format_decimal(totals[0][partition] - totals[1][partition])}
                  for partition in sorted(set(totals[0]) & set(totals[1])) if not (quantity and partition == '未标单位'))
    return _answer(action, title, [{k:v for k,v in r.items() if k in visible} for r in selected], columns, warnings, common, facts=facts)


def _quantity_comparison(action, rows, periods, warnings, common):
    totals = [defaultdict(Decimal), defaultdict(Decimal)]
    for row in rows:
        for index, (start, end) in enumerate(periods):
            if start <= row['day'] < end:
                totals[index][row['unit']] += row['qty']
    records = []
    missing = False
    for unit in sorted(set(totals[0]) | set(totals[1])):
        current, previous = totals[0].get(unit), totals[1].get(unit)
        complete = current is not None and previous is not None and unit != '未标单位'
        missing |= not complete
        difference = current - previous if complete else None
        rate = difference / previous * 100 if complete and previous > 0 else None
        records.append({'unit': unit, 'current': _format_decimal(current) if current is not None else '无记录',
                        'previous': _format_decimal(previous) if previous is not None else '无记录',
                        'difference': _format_decimal(difference) if difference is not None else '无法确定',
                        'rate': f'{rate.quantize(Decimal("0.01"))}%' if rate is not None else
                                '无法计算（单位不明确）' if unit == '未标单位' else
                                '无法计算（期间缺失）' if not complete else '无法计算（基期为零或负数）'})
    title = (f'按采购计划交货日期和计划数量，比较 {periods[0][0]} 至 {periods[0][1] - timedelta(days=1)} 与 '
             f'{periods[1][0]} 至 {periods[1][1] - timedelta(days=1)}；本期减对比期，各单位分别计算。')
    if missing:
        common = {**common, 'verification_status': 'insufficient'}
        title += '部分单位在某期间无可核验记录或未明确单位，未将缺失记录当作零；这些单位的差额与变化比例无法确定。'
    warnings.append('数量比较不换算或合并不同单位，不根据销售价格推算数量；零数量计划行不计入有效出货记录。')
    return _answer(action, title, records,
                   _columns(('unit', '单位'), ('current', '本期数量'), ('previous', '对比期数量'),
                            ('difference', '数量差额'), ('rate', '变化比例')), warnings, common)


def _answer(action, title, records, columns, warnings, common, *, facts=()):
    if len(records) > MAX_REPORT_ROWS:
        _fail('完整 PO / 产品明细超过 1000 行，请缩小日期或客户范围；本次未展示截断清单。', 'query_scope_too_large')
    result = QueryAnswer(intent=action, category_label='采购计划交期口径分析', answer=title,
                         facts=tuple(facts), records=tuple(records), record_count=len(records),
                         record_columns=columns, warnings=tuple(dict.fromkeys(warnings)), **common)
    if len(json.dumps(result.as_view(), ensure_ascii=False).encode()) > 480 * 1024:
        _fail('完整结果过大，请缩小查询范围；本次未保存截断结果。', 'query_scope_too_large')
    return result
