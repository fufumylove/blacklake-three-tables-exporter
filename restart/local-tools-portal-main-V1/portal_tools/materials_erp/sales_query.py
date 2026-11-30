"""Validated sales-list filters and exact decimal summaries for the v2 ledger."""
from collections import defaultdict, OrderedDict
from datetime import date
from decimal import Decimal

from .amounts import gross_amount
from .sales_column_filters import column_filters_from, apply_column_filters


def fulfillment_for_order(db, order_id, lines):
    """Decorate sales details using exact approved shipment and planned quantities."""
    shipped, planned = defaultdict(Decimal), defaultdict(Decimal)
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'erp_inventory_lines_v2' in tables:
        current = 'AND i.retired=0' if any(r[1] == 'retired' for r in db.execute('PRAGMA table_info(erp_inventory_lines_v2)')) else ''
        for row in db.execute(f"SELECT i.sales_line_id,i.quantity FROM erp_inventory_lines_v2 i JOIN erp_inventory_docs_v2 d ON d.id=i.doc_id JOIN sales_order_lines_v2 l ON l.id=i.sales_line_id WHERE l.order_id=? {current} AND d.status='已审核' AND d.kind='销售出库'", (order_id,)):
            shipped[row[0]] += Decimal(row[1])
    if 'erp_production_tasks_v2' in tables:
        for row in db.execute("SELECT t.sales_line_id,t.quantity FROM erp_production_tasks_v2 t JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id WHERE l.order_id=? AND t.status IN ('未审核','已审核')", (order_id,)):
            planned[row[0]] += Decimal(row[1])
    for line in lines:
        line['shipped'] = shipped[line['id']]
        line['outstanding'] = max(Decimal(0), Decimal(line['quantity']) - line['shipped'])
        line['planned'] = planned[line['id']]


def filters_from(values):
    filters = {key: str(values.get(key, '')).strip() for key in
               ('q', 'status', 'date_from', 'date_to', 'due_from', 'due_to')}
    if len(filters['q']) > 160:
        raise ValueError('搜索内容不能超过160个字符')
    if filters['status'] not in ('', '未审核', '已审核'):
        raise ValueError('审核状态无效')
    for field in ('date_from', 'date_to', 'due_from', 'due_to'):
        if filters[field]:
            try:
                if date.fromisoformat(filters[field]).isoformat() != filters[field]:
                    raise ValueError()
            except ValueError as exc:
                raise ValueError('日期格式应为 YYYY-MM-DD') from exc
    for start, end in (('date_from', 'date_to'), ('due_from', 'due_to')):
        if filters[start] and filters[end] and filters[start] > filters[end]:
            raise ValueError('开始日期不能晚于结束日期')
    try:
        page = int(values.get('page', 1))
        page_size = int(values.get('page_size', 50))
    except (TypeError, ValueError) as exc:
        raise ValueError('页码或每页条数无效') from exc
    if page < 1 or page > 1000000000 or page_size not in (50, 100, 200):
        raise ValueError('页码或每页条数无效')
    return dict(filters, **column_filters_from(values), page=page, page_size=page_size)


def list_sales(db, filters):
    clauses, args = ['o.deleted=0'], []
    if filters['q']:
        # Treat %, _ and backslash as literal search characters, not SQL wildcards.
        term = '%' + filters['q'].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        columns = ('o.order_no', 'o.po_number', 'o.customer_code', 'o.customer_name', 'l.purchaser',
                   'l.product_code', 'l.product_name')
        clauses.append('(' + ' OR '.join(f"{col} LIKE ? ESCAPE '\\'" for col in columns) + ')')
        args.extend([term] * len(columns))
    if filters['status']:
        clauses.append('o.status=?')
        args.append(filters['status'])
    for key, column, op in (('date_from', 'o.order_on', '>='), ('date_to', 'o.order_on', '<='),
                            ('due_from', 'l.delivery_on', '>='), ('due_to', 'l.delivery_on', '<=')):
        if filters[key]:
            clauses.append(f'{column}{op}?')
            args.append(filters[key])
    apply_column_filters(db, filters, clauses, args)
    # Match a detail, then retain its complete order for whole-document actions.
    matched = ('SELECT DISTINCT o.id FROM sales_orders_v2 o '
               'JOIN sales_order_lines_v2 l ON l.order_id=o.id WHERE ' + ' AND '.join(clauses))
    source = (' FROM sales_orders_v2 o JOIN sales_order_lines_v2 l ON l.order_id=o.id'
              ' WHERE o.id IN (' + matched + ')')
    # Counts, totals and page rows all use the same read snapshot.
    db.execute('BEGIN')
    counts = db.execute('SELECT COUNT(*), COUNT(DISTINCT o.id)' + source, args).fetchone()
    pages = max(1, (counts[1] + filters['page_size'] - 1) // filters['page_size'])
    page = min(filters['page'], pages)
    ordered = ('SELECT o.id FROM sales_orders_v2 o WHERE o.id IN (' + matched + ')'
               ' ORDER BY o.order_on DESC,o.id DESC')
    page_ids = ordered + ' LIMIT ? OFFSET ?'
    rows = [dict(row) for row in db.execute(
        'SELECT o.id AS order_id,o.order_no,o.order_on,o.customer_code,o.customer_name,'
        'o.po_number,o.currency,o.status,o.revision,l.id AS line_id,l.tax_price,l.tax_rate,'
        'l.product_code,l.product_name,l.quantity,l.unit,l.delivery_on,l.purchaser'
        ' FROM sales_orders_v2 o JOIN sales_order_lines_v2 l ON l.order_id=o.id'
        ' WHERE o.id IN (' + page_ids + ') ORDER BY o.order_on DESC,o.id DESC,l.line_no',
        args + [filters['page_size'], (page - 1) * filters['page_size']])]
    offset = db.execute('SELECT COUNT(*) FROM sales_order_lines_v2 WHERE order_id IN ('
                        + ordered + ' LIMIT ?)', args + [(page - 1) * filters['page_size']]).fetchone()[0]
    groups = OrderedDict()
    for row in rows:
        row['gross_amount'] = gross_amount(row['quantity'], row['tax_price'])
        row['display_numbers'] = {key: format(Decimal(str(row[key])), ',f')
                                  for key in ('quantity', 'tax_price', 'tax_rate', 'gross_amount')}
        groups.setdefault(row['order_id'], []).append(row)
    quantities, amounts = defaultdict(Decimal), defaultdict(Decimal)
    for row in db.execute('SELECT l.quantity,l.unit,l.tax_price,o.currency' + source, args):
        quantities[row['unit']] += Decimal(row['quantity'])
        amounts[row['currency']] += gross_amount(row['quantity'], row['tax_price'])
    return dict(rows=rows, groups=list(groups.values()), offset=offset,
                filters=dict(filters, page=page), page=page, pages=pages,
                line_count=counts[0], order_count=counts[1],
                quantity_totals=dict(sorted(quantities.items())), amount_totals={key: format(value, '.2f') for key, value in sorted(amounts.items())})
