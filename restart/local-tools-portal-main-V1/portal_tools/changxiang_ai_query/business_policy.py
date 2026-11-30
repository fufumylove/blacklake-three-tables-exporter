"""Company metric definitions shared by every Changxiang question entry point.

This is a query policy, not a claim that Q8 shipping documents represent the
company's fulfilment workflow. The executor, rather than the model, owns metrics.
"""
from __future__ import annotations

import re
from collections.abc import Mapping

PURCHASE_PLAN_POLICY_VERSION = "purchase-plan-po-20260914-v2"
GENERAL_SOURCE_BINDING_VERSION = "source-fields-20260930-v1"
PURCHASE_PLAN_POLICY_PROMPT = """公司已确认的统一业务口径：
默认出货、发货、走货、销量和交期使用采购计划主表 PurchasePlans.ShippingDate（交货日期）与完整产品资料 PurchasePlansLine.OrderQty。
出货次数按客户身份 + 客户 PO 去重，同一客户同一 PO 只算一次；不是采购计划数、产品行数、交货日期数、出运单数或物理运输次数。多 PO 不能对应到产品时应说明无法确定，不能拆分猜配。
销售额、营业额、货值、产值用计划数量乘准确关联的销售单价，按销售币种分开；产值只表示此口径的销售金额。不能换成合同总额、采购成本、回款或 Shipments。
Keycode 与内部产品编号可能不同，必须使用经过源字段确认的客户产品标识，不得默认 ItemNo 就是用户 Keycode。
只有明确问出运单、提单、报关、发票等单据时，才查对应单证；其记录不能证明全公司实际出货情况。明确问销售合同金额、采购合同交期、库存或收付款时保留该来源口径。
历史累计/到现在按服务器今天为上限，排除未来交货；相对日期不以镜像发布时间代替今天。镜像截止只表示覆盖。
无记录、缺详情、缺价格、缺日期、身份歧义或快照切换不是业务零，也不能降级换表或抽样。
默认出货/销售统计必须调用完整采购计划报表动作，禁止改成通用 query/aggregate/detail 自行计算。
"""

_DOCUMENT = re.compile(r"出运单|出运明细|出运计划|提单|报关|结汇|商检|发票|送货单|发货单|出库单|装箱单|运输单|\binvoice\b|\bb/?l\b", re.I)
_SHIPMENT = re.compile(r"出货|发货|走货|出运|(?:出|走|发|装)(?:了|过).{0,12}(?:货|次|批|票|柜)|(?:出|走|发)(?:了|过).{0,8}(?:多少|几)|出柜|装柜")
_SALES = re.compile(r"销量|销售量|销售数量|销售件数|销售额|销售金额|累计销售|营业额|成交额|销售业绩|客户业绩|产值|货值|卖了多少|卖出|售出|卖过|卖得|畅销|滞销|销售.{0,6}(?:最多|最高|最低|累计|合计)")
_CONTRACT_AMOUNT = re.compile(r"下单|订单金额|订单销售|合同额|合同金额|合同总额|按.{0,6}(?:订单日期|合同日期)")
_COUNT = re.compile(r"次数|多少次|几次|几票|多少票|几批|多少批|几柜|多少柜|按\s*(?:客户\s*)?po\s*(?:去重|计次)", re.I)
_AMOUNT = re.compile(r"销售额|销售金额|营业额|成交额|业绩|产值|货值|金额|多少钱")


def normalize_policy_text(question: object) -> str:
    text = str(question or "").strip().casefold()
    for source, target in (("出获", "出货"), ("出贷", "出货"), ("岀货", "出货"), ("釆购", "采购"), ("客戸", "客户")):
        text = text.replace(source, target)
    return text


def is_explicit_document_query(question: object) -> bool:
    return bool(_DOCUMENT.search(normalize_policy_text(question)))


def mixed_report_document_request(question: object) -> bool:
    text = normalize_policy_text(question)
    return bool(is_explicit_document_query(text) and re.search(r"出货|发货|走货|销量", _DOCUMENT.sub("", text))
                and re.search(r"以及|并且|同时|对应|和|分别", text))


def requires_purchase_plan_report(question: object) -> bool:
    text = normalize_policy_text(question)
    if is_explicit_document_query(text):
        return mixed_report_document_request(text)
    if re.search(r"销售合同|销售订单|采购合同|采购订单", text) and re.search(r"金额|货值|数量|交期|交货|状态|未出|已出", text) and "采购计划" not in text:
        return False
    # Explicit operational status questions retain their own source; adding an
    # independent shipping/sales metric does not turn that metric into a status.
    if _SHIPMENT.search(text):
        return True
    if re.search(r'(?:客户\s*)?po\s*(?:次数|去重计次)', text, re.I):
        return True
    if _SALES.search(text) and not _CONTRACT_AMOUNT.search(text):
        return True
    if re.search(r"交期|交货日期|交付|要交货", text):
        return not bool(re.search(r"采购合同|采购订单|销售合同|供应商|工厂|厂里", text))
    return False


def requested_report_metric(question: object) -> str:
    text = normalize_policy_text(question)
    if _COUNT.search(text):
        return "batch_count"
    return "amount" if _AMOUNT.search(text) else "quantity"


def default_report_metric(payload: Mapping[str, object]) -> str:
    """A ranking's explicit metric also defines its single displayed metric."""
    action = payload.get('action')
    if action == 'plan_sales_comparison':
        return 'amount'
    if action == 'plan_fulfillment_history':
        return 'batch_count'
    rank_metric = payload.get('rank_metric')
    if action == 'plan_business_ranking' and isinstance(rank_metric, str) and rank_metric in {'quantity', 'amount', 'batch_count'}:
        return rank_metric
    return 'quantity'


def requested_report_metrics(question: object) -> tuple[str, ...]:
    text = normalize_policy_text(question)
    count = bool(_COUNT.search(text) or re.search(r'(?:客户\s*)?po\s*(?:数|数量)', text))
    quantity_text = re.sub(r'(?:客户\s*)?po\s*(?:数|数量)', '', text)
    metrics = []
    if re.search(r'销量|销售量|销售数量|销售件数|出货量|发货量|走货量|数量|卖了多少|卖出|售出', quantity_text):
        metrics.append('quantity')
    if _AMOUNT.search(text):
        metrics.append('amount')
    if count:
        metrics.append('batch_count')
    return tuple(metrics or [requested_report_metric(text)])


def requested_report_dimensions(question: object) -> tuple[str, ...]:
    text = normalize_policy_text(question)
    groups = {
        'month': r'每个?月|按月|逐月|三个月分别|月份分别',
        'quarter': r'(?:按|每个?|各个?|逐个?|分)(?:自然)?季(?:度)?(?!节)|按(?:四|4)个季度|(?:四|4)个季度(?:分别|各自)|季度分别|季度各自|quarterly|by\s+quarter',
        'customer': r'(?:按客户|每个客户|各(?:个)?客户|分别按客户)(?!\s*po)',
        'product': r'按产品|每个产品|各(?:个)?产品|按\s*key\s*code|每个\s*key\s*code',
        'po': r'按\s*(?:客户\s*)?po(?!\s*(?:去重|计次))|每(?:个|张)\s*(?:客户\s*)?po',
    }
    found = {group for group, pattern in groups.items() if re.search(pattern, text)}
    # Recognize an explicit coordinated grouping clause, not every mention of a
    # customer/product in an otherwise complete question.
    for clause in re.findall(r'按([^，。？！?！]{1,40}?)(?:汇总|统计|分组|拆分|分别|列出)', text):
        clause = re.sub(r'客户\s*po', 'po', clause)
        if re.search(r'月份|月度|每月', clause): found.add('month')
        if re.search(r'季度|按季|自然季|quarter', clause): found.add('quarter')
        if '客户' in clause: found.add('customer')
        if re.search(r'产品|key\s*code', clause): found.add('product')
        if re.search(r'\bpo\b', clause): found.add('po')
    if 'amount' in requested_report_metrics(text) and re.search(r'最近.{0,2}(?:三|3)个月', text):
        found.add('month')
    return tuple(group for group in groups if group in found)


MAX_REPORT_KEYCODES = 10
_IDENTIFIER_LABELS = {"keycode": r"key\s*code|客户货号|客户产品编号|(?<![a-z0-9])kc", "po": r"客户\s*po|\bpo\b|客户合同号"}
_IDENTIFIER_TOKEN = r"[a-z0-9][a-z0-9._/-]*"


def explicit_report_identifier_sets(question: object) -> dict[str, tuple[str, ...]]:
    """Read every labelled identifier and an adjacent, explicit identifier list.

    A slash remains part of a raw identifier: it is not proof of two products.
    Stop lists at prose or another label; never collect unrelated dates/numbers.
    """
    text = normalize_policy_text(question)
    result = {}
    for key, label in _IDENTIFIER_LABELS.items():
        values = []
        pattern = rf"(?:{label})\s*(?:号|为|是|[:：=#])?\s*({_IDENTIFIER_TOKEN})"
        for match in re.finditer(pattern, text, re.I):
            if not any(c.isdigit() for c in match[1]):
                continue
            values.append(match[1])
            tail = text[match.end():]
            while (following := re.match(rf"\s*(?:[,，、]|和|与|及|以及|或|\band\b)\s*({_IDENTIFIER_TOKEN})", tail, re.I)):
                value = following[1]
                if not any(c.isdigit() for c in value) or re.match(r'年|月|日|季度', tail[following.end():]):
                    break
                values.append(value)
                tail = tail[following.end():]
        for match in re.finditer(rf"({_IDENTIFIER_TOKEN})\s*(?:这个|这张|的)?\s*(?:{label})(?![a-z])", text, re.I):
            if any(c.isdigit() for c in match[1]): values.append(match[1])
        if values:
            result[key] = tuple(dict.fromkeys(values))
    return result


def explicit_report_identifiers(question: object) -> dict[str, str]:
    """Legacy singular view; report validation separately checks complete sets."""
    return {key: values[0] for key, values in explicit_report_identifier_sets(question).items()}


def report_customer_scope(question: object) -> str:
    """Conservative original-text customer binding, shared by both planners.

    This is a mention, not a customer identity/alias registry. The executor must
    still resolve it uniquely against the authorized catalog before computing.
    """
    from .service import ChangxiangAIQueryError
    text = normalize_policy_text(question)
    identifier_sets = explicit_report_identifier_sets(text)
    identifiers = {value for values in identifier_sets.values() for value in values}
    for key, values in identifier_sets.items():
        for value in values:
            text = re.sub(rf'(?:{_IDENTIFIER_LABELS[key]})\s*(?:号|为|是|[:：=#])?\s*' + re.escape(value) + r'(?![a-z0-9._/-])', ' ', text, flags=re.I)
    for value in sorted(identifiers, key=len, reverse=True):
        text = re.sub(r'(?<![a-z0-9])' + re.escape(value) + r'(?![a-z0-9])', ' ', text, flags=re.I)
    text = re.sub(r'key\s*code|客户货号|客户产品编号|\bkc\b|\bpo\b', '', text, flags=re.I)
    text = re.sub(r'(?<![a-z0-9])q[1-4](?![a-z0-9])', ' ', text, flags=re.I)
    explicit = re.search(r'客户(?:名称|编号)?\s*(?:为|是|[:：])\s*[“"「]?([^，。？?；;”"」]{1,60}?)(?:[”"」]|的|销售|销量|出货|$)', text)
    # These complete English phrases describe an operation. Explicitly
    # labelled names still come from the unmodified text above.
    ascii_text = re.sub(r'(?<![a-z0-9])(?:separately|respectively|individually|(?:group\s+)?by\s+product)(?![a-z0-9])', ' ', text, flags=re.I)
    ascii_names = [m[0].strip() for m in re.finditer(r"[A-Za-z][A-Za-z0-9]*(?:[ '-][A-Za-z][A-Za-z0-9]*)*", ascii_text)]
    names = [n for n in ascii_names if not re.fullmatch(r'po|key\s*code|kc|q[1-4]|usd|cny|rmb|eur|pcs|sets?|and|vs|quarterly|by quarter|asc|desc', n, re.I)]
    if explicit:
        names.append(explicit[1].strip())
    else:
        metric = r'(?:销量|销售额|销售量|出货)'
        period = r'(?:今年|去年|前年|本年(?:度)?|本月|这个月|上个月|下个月|20\d{2}年(?:\d{1,2}月)?)'
        # Do not leave a dangling 年/月 in front of a genuine Chinese name.
        chinese_text = re.sub(r'(?<![a-z0-9])20\d{2}年(?:\d{1,2}月(?:\d{1,2}日)?)?', ' ', text, flags=re.I)
        candidates = [m[1] for m in re.finditer(r'([\u4e00-\u9fff]{2,24})\s*的' + metric, chinese_text)]
        candidates.extend(m[1] for m in re.finditer(r'(?<![a-z0-9\u4e00-\u9fff])([\u4e00-\u9fff]{2,24}?)\s*' + period + r'\s*的?' + metric, text))
        candidates.extend(m[1] for m in re.finditer(period + r'\s*([\u4e00-\u9fff]{2,24}?)\s*的?' + metric, text))
        for candidate in candidates:
            value = re.sub(r'(?:和|与)(?:今年|去年|前年|本年|上年|上个月|本月)(?:同期|相比|比较|对比)?.*$', '', candidate)
            value = re.sub(r'^(?:请|统计|查询|查看|客户|今年|去年|前年|本月|这个月|最近[一二三\d]+个?月)+', '', value)
            # Match an entire reporting phrase, never a substring of a
            # genuine customer name; explicit customer labels take precedence.
            report_syntax = re.fullmatch(
                r'(?:(?:分别|各自|逐一|单独|合计|总计|汇总|累计|一共|总共|统计|列出|列明|列示|展示|比较|对比|相比|同比|环比|改成|改为|换成|所有|全部|这些|那些|上述|以上|以下|哪个|哪些|自然|这|那|各|每|个|按|逐|分|和|与|比)'
                r'|' + period +
                r'|第?[一二三四1-4]季度|[一二两三四五六七八九十百\d]+(?:款|个|种|项|者)'
                r'|款|产品|商品|货号|货品|客户|月份|年份|年度|季度|季)+', value)
            if value and not report_syntax and not re.fullmatch(r'(?:每|各|按).*(?:月|年|季度|产品|客户)|(?:本|上|下)?(?:半年|年|月|季度)|最近.*(?:月|天)|历史|累计|至今|以来', value) and value not in {'所有客户', '全部客户', '每个客户', '各客户', '客户', '产品', '公司', '全公司', '全部', '所有', '各产品'}:
                names.append(value)
    unique = list(dict.fromkeys(n.casefold() for n in names if n not in {'谁','哪个','哪些','什么','何人','哪个客户','哪些客户','多少'}))
    if len(unique) > 1:
        raise ChangxiangAIQueryError('包含多个无法唯一归属的客户名称，请分别指定每项客户；不能合并或猜测别名。', code='query_clarification_needed')
    return unique[0] if unique else ''


def _explicit_rank_limits(text: str) -> set[int]:
    """Read only a bounded, explicitly requested number of ranked entities."""
    digits = dict(zip('零〇一二两三四五六七八九', (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
    limits = set()
    for token in re.findall(r'(?:前|倒数|后)\s*([0-9零〇一二两三四五六七八九十百]+)\s*(?:名|位|个|款|张|的?(?:客户|产品))', text):
        if token.isdigit():
            limits.add(int(token))
        elif token in {'百', '一百'}:
            limits.add(100)
        elif token.count('十') == 1:
            left, right = token.split('十')
            if (not left or left in digits) and (not right or right in digits):
                limits.add(digits.get(left, 1) * 10 + digits.get(right, 0))
        elif token in digits:
            limits.add(digits[token])
    return limits


def comparison_order_controls(question: object) -> dict[str, object]:
    """Original comparison order expressed as signed current-minus-prior delta."""
    from .service import ChangxiangAIQueryError
    text = normalize_policy_text(question)
    controls = {}
    decrease = bool(re.search(r'下降|减少|降低|下滑', text))
    increase = bool(re.search(r'增加|增长|上升|提升', text))
    if decrease or increase:
        controls['change_filter'] = 'all' if decrease == increase else 'decrease' if decrease else 'increase'
    limits = _explicit_rank_limits(text)
    if len(limits) > 1 or any(not 1 <= n <= 100 for n in limits):
        raise ChangxiangAIQueryError('比较排名需指定一个 1 至 100 的名次数量。', code='query_clarification_needed')
    most = bool(re.search(r'最多|最大|最高', text))
    least = bool(re.search(r'最少|最小|最低|倒数|末位|后\s*[0-9一二两三四五六七八九十百]+\s*(?:名|位|个|款|张)', text))
    asc = bool(re.search(r'从低到高|从小到大|升序', text))
    desc = bool(re.search(r'从高到低|从大到小|降序', text))
    if most and least or asc and desc:
        raise ChangxiangAIQueryError('同一比较包含多个排序方向，请分别表述。', code='query_clarification_needed')
    direction = None
    if most or least or limits:
        direction = ('asc' if most or not least else 'desc') if decrease and not increase else ('asc' if least else 'desc')
    if asc or desc:
        explicit = 'asc' if asc else 'desc'
        if direction and (most or least) and direction != explicit:
            raise ChangxiangAIQueryError('比较的增减幅度与差额排序方向互相矛盾，请明确。', code='query_clarification_needed')
        direction = explicit
    if direction: controls['direction'] = direction
    if limits: controls['limit'] = next(iter(limits))
    elif most or least: controls['limit'] = 1
    return controls


def validate_supported_report_request(question: object) -> None:
    """Unsupported requirements cannot disappear during intent decomposition."""
    from .service import ChangxiangAIQueryError
    text = normalize_policy_text(question)
    # No report payload supports these conditions. Check original questions
    # before a planner can silently remove a filter from its rewritten text.
    if re.search(r'(?<![a-z])(?:usd|cny|rmb|eur|gbp|jpy|aud|cad|hkd)(?![a-z])|美元|人民币|欧元|英镑|日元|澳元|加元|港币', text):
        raise ChangxiangAIQueryError('当前报表会按原币种分别统计，尚不支持仅筛选指定币种或换汇；请去掉该条件，不能忽略后继续统计。', code='query_clarification_needed')
    if re.search(r'状态|已?取消|作废|已?关闭|审核|待审|审批|已完成|未完成|已交货|未交货|国家|地区|材质|颜色|品类|类别', text):
        raise ChangxiangAIQueryError('当前报表沿用固定的有效采购计划口径，仅支持客户、日期、Keycode 和 PO 筛选；其他状态或属性条件暂不支持，不能省略。', code='query_clarification_needed')
    comparator = r'(?:大于|小于|超过|不足|至少|至多|高于|低于|不低于|不高于|等于|[<>≤≥＝=])'
    number = r'\s*[￥$¥]?\s*[零〇一二两三四五六七八九十百千万\d]'
    threshold = r'[零〇一二两三四五六七八九十百千万\d]+\s*(?:万|亿|元|件|个|pcs)?\s*(?:以上|以下)'
    # Equality signs are legitimate in exact supported identifier filters.
    without_ids = re.sub(r'(?:key\s*code|客户货号|客户产品编号|\bkc\b|客户\s*po|\bpo\b|客户合同号)\s*(?:号|为|是|[:：=#])?\s*[a-z0-9][a-z0-9._/-]*', '', text)
    if re.search(comparator + number, without_ids) or re.search(threshold, without_ids):
        raise ChangxiangAIQueryError('当前报表尚不支持按金额、数量或单价阈值筛选；可以先返回完整汇总或排名，不能忽略数值条件。', code='query_clarification_needed')
    if re.search(r'利润|毛利|回款|收款|库存|供应商|业务员|原因|为什么|预测', text):
        raise ChangxiangAIQueryError('当前采购计划报表可以计算销量、销售额、PO 次数及差额贡献；本问题还要求其他指标、维度或原因证据，请拆成独立查询，不能只回答其中一部分。', code='query_clarification_needed')
    if re.search(r'(?:增幅|降幅|增长率|下降率).{0,6}(?:最大|最高|最多|排名|排行)', text):
        raise ChangxiangAIQueryError('当前按销量或销售金额差额排序，尚不按百分比增减幅排名；可以先按客户或产品列出两期数值、差额和变化比例。', code='query_clarification_needed')
    if re.search(r'(?:按|每个?|各个?|逐)(?:周|星期|天|日|季节|国家|地区|品类|类别|材质|颜色|产品名称|品名)|财年|财务季度|会计季度|财政季度', text):
        raise ChangxiangAIQueryError('当前汇总维度支持自然季度、月份、客户、产品 Keycode 和客户 PO；问题要求的其他分组暂不支持，请选择已支持的维度，不能省略该条件。', code='query_clarification_needed')
    if re.search(r'(?:产品名称|品名|中文品名|英文品名).{0,6}(?:为|是|包含|等于|叫)|(?<!客户)(?:名为|叫做|名称为).{1,30}(?:产品|销量|销售额)', text):
        raise ChangxiangAIQueryError('采购计划统计目前支持精确 Keycode 筛选，尚不能直接按产品名称或名称包含条件统计。请先确认产品 Keycode，不能忽略品名条件。', code='query_clarification_needed')


def validate_business_action(question: object, payload: Mapping[str, object]) -> None:
    """Reject a valid JSON action that changes the owner's metric or filters."""
    from .service import ChangxiangAIQueryError

    action = str(payload.get("action") or "")
    policy_required = requires_purchase_plan_report(question)
    if mixed_report_document_request(question):
        raise ChangxiangAIQueryError("这个问题同时包含采购计划出货统计和单证查询，请先明确要统计客户 PO 出货，还是核对指定的出运单/发票。", code="query_clarification_needed")
    if action in {"plan", "query", "aggregate", "detail"}:
        if policy_required:
            raise ChangxiangAIQueryError("此问题必须按采购计划交货日期、数量及客户 PO 口径调用完整业务报表，不能改表或抽样。", code="business_route_required")
        targets = payload.get("target_modules", []) if action == "plan" else [payload]
        if any(isinstance(item, Mapping) and item.get("table") == "Shipments" for item in targets) and not is_explicit_document_query(question):
            raise ChangxiangAIQueryError("Shipments 仅用于明确的出运单或单证查询，不能代替公司的出货口径。", code="business_route_required")
        return
    if not action.startswith("plan_") and action != "next_delivery_products":
        return
    if not policy_required:
        text = normalize_policy_text(question)
        if is_explicit_document_query(text) or re.search(r"销售合同|销售订单|采购合同|采购订单|库存|回款|收汇|付款|采购成本", text):
            raise ChangxiangAIQueryError("问题明确指定了其他单据或业务字段，不能替换成采购计划出货统计。", code="agent_contract_mismatch")
        return
    text = normalize_policy_text(question)
    nearest = bool(re.search(r"最近|下一个|下一次", text) and re.search(r"交期|交货|交付", text))
    rank_limits = _explicit_rank_limits(text)
    ranking = bool(rank_limits or re.search(r"排名|排行|排序|最高|最大|最多|最少|最小|最低|最畅销|卖得最好|前.{0,8}名", text))
    comparison = bool(re.search(r"差了多少|差多少|差异|比较|对比|同比|环比|相比|贡献|比.{0,20}(?:多|少|增|降)", text))
    comparison = comparison or (len(set(re.findall(r'20\d{2}年', text))) == 2 and bool(re.search(r'增|降|少|多|差', text)))
    validate_supported_report_request(question)
    if len(rank_limits) > 1 or any(not 1 <= n <= 100 for n in rank_limits):
        raise ChangxiangAIQueryError('一次排名需指定一个 1 至 100 的名次数量；不同排名请拆成独立问题。', code='query_clarification_needed')
    if ranking and re.search(r'客户\s*(?:和|与|、|及)\s*产品|产品\s*(?:和|与|、|及)\s*客户', text):
        raise ChangxiangAIQueryError('客户排名与产品排名是两个独立结果，请拆成两次查询，不能只回答其中一种排名。', code='query_clarification_needed')
    if rank_limits and (type(payload.get('limit')) is not int or payload.get('limit') not in rank_limits):
        raise ChangxiangAIQueryError('报表必须保留问题明确要求的前几名或倒数几名，不能更改排名数量。', code='agent_contract_mismatch')
    requested = requested_report_metrics(text)
    dimensions = payload.get('dimensions', [] if payload.get('group_by', 'detail') == 'detail' else [payload['group_by']])
    if not isinstance(dimensions, list) or any(not isinstance(d, str) for d in dimensions):
        raise ChangxiangAIQueryError('报表分组字段无效。', code='agent_contract_mismatch')
    explicit_groups = requested_report_dimensions(text)
    if len(explicit_groups) > 3 or (comparison and (len(explicit_groups) > 1 or any(d not in {'customer', 'product'} for d in explicit_groups))):
        raise ChangxiangAIQueryError('当前可做最多三个维度的单期汇总，期间差额仅支持客户或产品一个维度。请将更复杂的比较拆问。', code='query_clarification_needed')
    rank_dimension = 'product'
    if not re.search(r'产品|款|货号|key\s*code', text):
        rank_dimension = 'customer' if '客户' in text else 'po' if re.search(r'\bpo\b', text) else 'quarter' if re.search(r'季度|哪个季|哪一季', text) else 'month' if '月' in text else 'product'
    elif re.search(r'(?:哪个|哪些)客户|(?:最高|最大|最多|最少|最低)的?客户|客户.{0,4}(?:排名|排行)', text):
        rank_dimension = 'customer'
    if nearest and (ranking or comparison):
        raise ChangxiangAIQueryError('最近交期和排名/期间比较属于不同报表，请拆成两次查询，不能只回答其中一项。', code='query_clarification_needed')
    if ranking and not comparison:
        if set(explicit_groups) - {rank_dimension}:
            raise ChangxiangAIQueryError('当前排名支持一个维度；逐月/季度再按客户或产品排名请先按组合维度汇总，或限定一个期间查询排名。', code='query_clarification_needed')
        rank_part = re.search(r'按([^，。]{0,12}?)(?:排名|排行|排序)', text)
        if len(requested) > 1 and (not rank_part or len(requested_report_metrics(rank_part[1])) != 1):
            raise ChangxiangAIQueryError('可以同时列出多个指标，请明确按销量、销售额还是 PO 次数排名。', code='query_clarification_needed')
        if action not in {'plan_product_ranking', 'plan_business_ranking'} or (action == 'plan_product_ranking' and rank_dimension != 'product') or (action == 'plan_business_ranking' and dimensions != [rank_dimension]):
            raise ChangxiangAIQueryError('排名动作必须保留问题要求的客户、产品、月份、季度或 PO 维度。', code='agent_contract_mismatch')
        controls = comparison_order_controls(text)
        expected_direction = controls.get('direction', 'asc' if re.search(r'倒数|末位|后\s*[0-9一二两三四五六七八九十百]+\s*(?:名|位|个|款|张)', text) else 'desc')
        if payload.get('direction', 'desc') != expected_direction or ('limit' in controls and 'limit' in payload and payload['limit'] != controls['limit']):
            raise ChangxiangAIQueryError('排名方向或名次数量与问题不一致。', code='agent_contract_mismatch')
        if len(requested) > 1:
            if payload.get('rank_metric') != requested_report_metrics(rank_part[1])[0]:
                raise ChangxiangAIQueryError('排名指标与指定指标不一致。', code='agent_contract_mismatch')
    if action == "next_delivery_products" and not nearest:
        raise ChangxiangAIQueryError("问题没有要求下一个交期，不能把所问的销售期间改为最近交期。", code="agent_contract_mismatch")
    if nearest and requested != ('quantity',):
        raise ChangxiangAIQueryError('最近交期支持客户、产品和数量明细；其他指标请先确定交期，再按该日期另行查询，不能遗漏问题中的指标。', code='query_clarification_needed')
    if nearest and action != 'next_delivery_products':
        raise ChangxiangAIQueryError('最近交期必须使用 next_delivery_products，只取范围内最早有效交期，不能用整段期间汇总代替。', code='agent_contract_mismatch')
    if action == 'next_delivery_products' and payload.get('group_by', 'detail') != 'detail':
        raise ChangxiangAIQueryError('最近交期固定保留交期、客户、产品和 PO 明细；group_by 只能为 detail 或省略。', code='agent_contract_mismatch')
    if comparison and requested not in {('amount',), ('quantity',)}:
        raise ChangxiangAIQueryError('每项期间比较支持一个销量或销售金额指标；多个指标请分别比较，客户 PO 次数暂不支持期间比较。', code='query_clarification_needed')
    if comparison and action != "plan_sales_comparison":
        raise ChangxiangAIQueryError("问题要求期间比较，不能遗漏对比期。", code="agent_contract_mismatch")
    actual = payload.get('metrics', [payload.get('metric', default_report_metric(payload))])
    legacy_plan_detail = (action in {'plan_sales_detail', 'plan_fulfillment_history'}
                          and 'metrics' not in payload and 'dimensions' not in payload
                          and payload.get('group_by', 'detail') == 'detail')
    # This fixed action already returns both the independently deduplicated PO
    # count and complete quantity rows. Grouped counts do not retain those rows.
    fulfillment_quantity_detail = (action == 'plan_fulfillment_history' and legacy_plan_detail
                                   and actual == ['batch_count']
                                   and set(requested) == {'quantity', 'batch_count'})
    if action != "next_delivery_products" and (not isinstance(actual, list) or any(not isinstance(m, str) for m in actual) or (set(actual) != set(requested) and not fulfillment_quantity_detail)):
        raise ChangxiangAIQueryError("报表指标与问题不一致，必须保留数量、金额或按客户 PO 去重次数的要求。", code="agent_contract_mismatch")
    expected_customer = report_customer_scope(question)
    if normalize_policy_text(payload.get('customer')) != expected_customer:
        raise ChangxiangAIQueryError('报表遗漏或更改了原问题中的客户范围；请保留原文客户名称或编号。', code='agent_contract_mismatch')
    identifiers = explicit_report_identifier_sets(question)
    for key, values in identifiers.items():
        actual_values = payload.get('keycodes') if key == 'keycode' and 'keycodes' in payload else [payload.get(key, '')]
        if (not isinstance(actual_values, list) or any(not isinstance(value, str) for value in actual_values)
                or {normalize_policy_text(value) for value in actual_values} != set(values)):
            raise ChangxiangAIQueryError('报表必须完整保留所有明确的 Keycode/客户 PO 条件，不能遗漏、更改或增加编号。', code='agent_contract_mismatch')
    if identifiers and re.search(r'不含|排除|除了|除.+以外|(?:key\s*code|客户货号|客户产品编号|\bpo\b)\s*' + _IDENTIFIER_TOKEN + r'\s*(?:到|至)\s*' + _IDENTIFIER_TOKEN, text):
        raise ChangxiangAIQueryError('编号集合支持明确列出的包含条件；排除或编号区间请改为要查询的具体编号列表，不能换成包含查询。', code='query_clarification_needed')
    if len(identifiers.get('keycode', ())) > 1 and re.search(r'同时.{0,12}\bpo\b|同一.{0,8}\bpo\b|\bpo\b.{0,12}同时', text):
        raise ChangxiangAIQueryError('多 Keycode 集合按包含任一产品计算；同一 PO 同时包含多个产品需要额外关联判断，请分开查询，不能用并集替代。', code='query_clarification_needed')
    if len(identifiers.get('po', ())) > 1:
        raise ChangxiangAIQueryError('多个客户 PO 请分别查询，不能将未分配的产品数量猜分到各 PO。', code='query_clarification_needed')
    if len(identifiers.get('keycode', ())) > MAX_REPORT_KEYCODES:
        raise ChangxiangAIQueryError(f'一次可查询最多 {MAX_REPORT_KEYCODES} 个 Keycode，请分批查询。', code='query_clarification_needed')
    if len(identifiers.get('keycode', ())) > 1 and re.search(r'分别|各自|逐个|(?<![a-z0-9])(?:separately|respectively|individually|(?:group\s+)?by\s+product)(?![a-z0-9])', text):
        if 'product' not in dimensions:
            raise ChangxiangAIQueryError('多个 Keycode 分别查询必须按产品分组，不能用全部产品合计或 PO 总次数替代。', code='agent_contract_mismatch')
    if explicit_groups and action not in {'plan_product_ranking', 'next_delivery_products'} and not set(explicit_groups) <= set(dimensions):
        raise ChangxiangAIQueryError("报表遗漏了问题明确要求的分组，请保留按客户、产品或客户 PO 汇总的要求。", code="agent_contract_mismatch")
    # Legacy detail rows already contain both identifiers. Every aggregated
    # contract, including metric/group_by, must retain requested identifiers.
    has_full_detail = action == 'next_delivery_products' or legacy_plan_detail
    if not has_full_detail:
        listings = re.findall(r'(?:列出来|列出|列明|列一下|展示|给我列|请列)([^。？?!]{0,70})', text)
        listings += re.findall(r'把([^。？?!]{0,70})(?:列出来|列出|列明)', text)
        listings += re.findall(r'((?:逐笔|逐张|逐个)\s*(?:列出|列明|列一下|展示)[^。？?!]{0,70})', text)
        for listing in listings:
            # A listed plan/plan number is a record identity. Merely explaining
            # the purchase-plan basis or its delivery-date grouping is not.
            if re.search(r'采购计划(?:的)?(?:单号|编号|号|明细|清单|列表|详情)|'
                         r'采购计划(?=\s*(?:[，,、；;]|和|与|及|以及|等|$))|'
                         r'(?:逐笔|逐张|逐个|每笔|每张|每个|各笔|各张|各个|各)\s*(?:列出|列明|列一下|展示)?\s*采购计划', listing):
                raise ChangxiangAIQueryError('要求列出采购计划时必须保留完整计划明细，不能用分组或合计替代。', code='agent_contract_mismatch')
            effective_dimensions = ['product'] if action == 'plan_product_ranking' else dimensions
            for word, dimension in ((r'(?<![a-z])po(?![a-z])', 'po'), (r'key\s*code', 'product')):
                if re.search(word, listing) and dimension not in effective_dimensions:
                    raise ChangxiangAIQueryError('要求列出 PO 或 Keycode 时必须保留相应明细维度，不能只返回汇总数。', code='agent_contract_mismatch')
    if comparison:
        decrease = bool(re.search(r'下降|减少|降低|下滑', text))
        increase = bool(re.search(r'增加|增长|上升|提升', text))
        entity_change = bool((decrease or increase) and (
            set(explicit_groups) & {'customer', 'product'}
            or re.search(r'(?:下降|减少|降低|下滑|增加|增长|上升|提升).{0,6}(?:客户|产品|款|key\s*code)|(?:哪些|哪个|各个?|每个)(?:客户|产品)|(?:客户|产品).{0,20}(?:有哪些|有谁)', text)
            or (ranking and re.search(r'客户|产品|款|key\s*code', text))))
        if ranking or '贡献' in text or entity_change:
            expected_dimension = 'customer' if '客户' in text else 'product' if re.search(r'产品|款|key\s*code', text) else None
            if expected_dimension and dimensions != [expected_dimension]:
                raise ChangxiangAIQueryError('期间差额贡献不能遗漏客户或产品维度。', code='agent_contract_mismatch')
        if entity_change and re.search(r'不(?:下降|减少|降低|增长|增加|上升)|未(?:下降|减少|增长|增加)', text):
            raise ChangxiangAIQueryError('当前增减筛选支持明确的增加或下降；“未增加/不下降”等含持平的范围请明确后查询。', code='query_clarification_needed')
        expected_filter = ('decrease' if decrease else 'increase') if entity_change and decrease != increase else 'all'
        if payload.get('change_filter', 'all') != expected_filter:
            raise ChangxiangAIQueryError('报表必须保留所问的增减范围，不能混入其他方向或自行排除部分实体。', code='agent_contract_mismatch')
        if entity_change and not rank_limits and not ranking and 'limit' in payload:
            raise ChangxiangAIQueryError('问题要求列出符合增减条件的实体，未指定只取前几名，不能截断为部分排名。', code='agent_contract_mismatch')
        if dimensions:
            controls = comparison_order_controls(text)
            for key in ('direction', 'limit'):
                if key in controls and payload.get(key, 'desc' if key == 'direction' else None) != controls[key]:
                    raise ChangxiangAIQueryError('期间比较必须保留原文增减排序方向及名次数量，不能将最少改成最多。', code='agent_contract_mismatch')
            if 'limit' not in controls and 'limit' in payload:
                raise ChangxiangAIQueryError('原文未限定比较结果数量，不能自行截断。', code='agent_contract_mismatch')


def source_failure_must_stop(code: str) -> bool:
    return code.startswith("source_") or code in {"query_scope_too_large", "query_timeout"}
