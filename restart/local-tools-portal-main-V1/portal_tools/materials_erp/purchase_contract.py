"""Purchase-contract snapshots, editable draft fields, and print projection."""
import json
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .amounts import gross_amount
from .print_amounts import rmb_uppercase

PARTY_FIELDS = {
    'buyer_name': '需方名称', 'buyer_contact': '需方联系人', 'buyer_phone': '需方电话',
    'buyer_address': '需方地址', 'supplier_contact': '供方联系人',
    'supplier_phone': '供方电话', 'supplier_address': '供方地址',
    'signed_at': '签订地点', 'shipping_address': '收货地址',
    'delivery_location': '交货地点', 'delivery_method': '交货方式',
    'document_notes': '单据备注',
}
TERM_FIELDS = {
    'delivery_terms': '交货地点、方式及包装', 'quality_terms': '质量要求与验收',
    'payment_terms': '结算方式及期限', 'risk_terms': '运输费用及风险承担',
    'liability_terms': '违约责任与争议处理', 'other_terms': '合同生效及其他约定',
}
LINE_FIELDS = {'specification': '规格型号', 'details': '颜色 / 详细描述', 'delivery_on': '交货日期', 'notes': '备注', 'warehouse': '仓库'}


def initialize_schema(db):
    for table, column in [('erp_purchase_orders_v2', 'contract_json'), ('erp_purchase_lines_v2', 'snapshot_json')]:
        if column not in {r[1] for r in db.execute(f'PRAGMA table_info({table})')}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT '{{}}'")


def _text(value, label, limit=300):
    value = str(value or '').strip()
    if len(value) > limit:
        raise ValueError(f'{label}不能超过 {limit} 字')
    return value


def _date(value, label):
    value = _text(value, label, 10)
    if value:
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError()
        except ValueError:
            raise ValueError(f'{label}请填写有效日期 YYYY-MM-DD') from None
    return value


def defaults(db, order_on=None):
    from .print_settings import read_print_settings
    settings = read_print_settings(db)
    return dict(order_on=order_on or datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat(),
                shipping_address=settings['company_address'],
                buyer_name=settings['company_name'], buyer_address=settings['company_address'], buyer_phone=settings['company_phone'])


def contract_values(values=None, base=None):
    result = dict(base or {})
    result.update(values or {})
    return dict(order_on=_date(result.get('order_on'), '合同日期'),
                **{key:_text(result.get(key), label, 1600 if key in TERM_FIELDS else 300) for key,label in {**PARTY_FIELDS, **TERM_FIELDS}.items()})


def line_snapshot(product, values, base=None):
    result = dict(base or {})
    result.update({key:values[key] for key in LINE_FIELDS if key in values})
    result.update(code=product['code'], name=product['name'], unit=product['unit'])
    return {**{key:result[key] for key in ('code','name','unit')},
            **{key:(_date(result.get(key), label) if key == 'delivery_on' else _text(result.get(key), label, 300)) for key,label in LINE_FIELDS.items()}}


def encode(values):
    return json.dumps(values, ensure_ascii=False)


def decode(value):
    result = json.loads(value or '{}')
    if not isinstance(result, dict):
        raise ValueError('合同资料格式异常')
    return result


def purchase_document(db, identifier):
    from .document_people import people_labels
    from flask import abort
    order = db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (identifier,)).fetchone()
    if not order or order['status'] == '已删除':
        abort(404)
    contract = contract_values(decode(order['contract_json']))
    if not contract['order_on']:
        contract['order_on'] = order['created_at'][:10]
    lines = []
    for item in db.execute('SELECT l.*,p.code,p.name,p.unit FROM erp_purchase_lines_v2 l JOIN erp_products_v2 p ON p.id=l.product_id WHERE l.order_id=? ORDER BY l.id', (identifier,)):
        snapshot = decode(item['snapshot_json'])
        line = dict(item)
        line.update({key:snapshot.get(key, line.get(key, '')) for key in ('code','name','unit',*LINE_FIELDS)})
        line['gross_amount'] = gross_amount(line['quantity'], line['tax_price'])
        lines.append(line)
    total = sum((line['gross_amount'] for line in lines), Decimal(0))
    return dict(title='采购合同', people_labels=people_labels(order), order=order, contract=contract, currency_snapshot=decode(order['currency_json']), lines=lines, total=total,
                total_text=f'{total:.2f} {order["currency"]}', total_uppercase=rmb_uppercase(total, order['currency']),
                terms=TERM_FIELDS, created_by=order['created_by'])
