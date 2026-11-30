"""Display-only column sizing and unit-aware summaries for business documents."""
from collections import OrderedDict
from decimal import Decimal


NUMERIC = {'数量', '含税单价', '税率 %', '含税金额', '账面数量', '实盘数量', '差异', '需求数量', '已领数量', '未领数量', '每件用量'}
SUMMABLE = {'数量', '账面数量', '实盘数量', '差异', '需求数量', '已领数量', '未领数量'}


def document_context(kind, headers, inventory_kind=''):
    """Continuation identity and blank hand-signature fields, not approval evidence."""
    labels = {
        'sales': ('业务确认', '审核', '客户确认'),
        'bom': ('编制', '复核', '批准'),
        'task': ('生产负责人', '领料负责人', '审核'),
        'stocktake': ('盘点人', '复核人', '仓管确认'),
        'inventory': {
            '采购入库': ('交货人', '收货人', '审核'),
            '销售出库': ('发货人', '客户签收', '审核'),
            '生产领料': ('发料人', '领料人', '审核'),
            '完工入库': ('交货人', '入库验收', '审核'),
            '其他入库': ('交货人', '收货人', '审核'),
            '其他出库': ('发货人', '领用人', '审核'),
        }.get(inventory_kind, ()),
    }.get(kind, ())
    identity = {'状态', '币别'}
    if kind == 'sales':
        identity.update({'客户', 'PO Number'})
    return dict(repeat_headers=[(label, value) for label, value in headers if label in identity and value],
                signature_labels=labels)


def layout(columns, rows):
    weights = [6]
    for label in columns:
        weights.append(24 if label in {'商品名称', '物料名称', '名称', '备注', '业务资料'}
                       else 18 if label == '源单单号'
                       else 13 if label in {'商品编码', '物料编码', '编码', '交货日期'}
                       else 5 if label == '单位' else 10)
    widths = [100 * weight / sum(weights) for weight in weights]
    totals = OrderedDict()
    if '单位' in columns:
        unit_index = columns.index('单位')
        for row in rows:
            unit = row[unit_index] or '未设置单位'
            sums = totals.setdefault(unit, OrderedDict())
            for index, label in enumerate(columns):
                if label in SUMMABLE:
                    sums[label] = sums.get(label, Decimal(0)) + Decimal(str(row[index]))
    return dict(column_widths=widths, numeric_columns=NUMERIC, summable_columns=SUMMABLE,
                quantity_totals=[(unit, values) for unit, values in totals.items() if values])
