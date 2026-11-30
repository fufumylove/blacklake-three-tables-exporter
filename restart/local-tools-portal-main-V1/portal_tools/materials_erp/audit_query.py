"""Read-only, stable pagination over both ERP audit streams."""
from datetime import date

ENTITIES = {
    'purchase_payment': '采购付款单据',
    'sales_order': '销售订单', 'purchase': '采购订单', 'inventory': '出入库单',
    'production': '生产任务', 'bom': 'BOM', 'stocktake': '盘点单',
    'product': '商品', 'warehouse': '仓库', 'location': '仓位',
    'supplier': '供应商', 'department': '部门', 'employee': '职员',
    'currency': '币别', 'unit': '计量单位', 'basic_record': '基础资料',
    'role': '岗位权限', 'settings': '系统设置', 'master': '基础资料打印',
    'sales': '销售订单打印', 'task': '生产任务打印',
}
STREAM = """SELECT id, 0 AS source, entity, CAST(entity_id AS TEXT) AS entity_id,
    action, actor_id, created_at FROM erp_operation_log_v2
    UNION ALL SELECT id, 1 AS source, 'sales_order', order_no,
    action, actor_id, created_at FROM sales_import_audit_v2"""


def query_audit(db, args):
    q = args.get('q', '').strip()[:160]
    entity = args.get('entity', '')
    start, end = args.get('date_from', ''), args.get('date_to', '')
    for value in (start, end):
        if value:
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except ValueError:
                raise ValueError('请输入有效的查询日期') from None
    if start and end and start > end:
        raise ValueError('开始日期不能晚于结束日期')
    if entity and entity not in ENTITIES:
        raise ValueError('请选择有效的业务模块')
    try:
        page = max(1, int(args.get('page', '1')))
    except ValueError:
        raise ValueError('页码无效') from None
    clauses, params = [], []
    if q:
        # instr treats %, _ and SQL punctuation as literal search text.
        clauses.append('(instr(entity_id, ?) > 0 OR instr(action, ?) > 0 OR CAST(actor_id AS TEXT) = ?)')
        params.extend([q, q, q])
    if entity:
        clauses.append('entity = ?')
        params.append(entity)
    if start:
        clauses.append('substr(created_at, 1, 10) >= ?')
        params.append(start)
    if end:
        clauses.append('substr(created_at, 1, 10) <= ?')
        params.append(end)
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    source = '(' + STREAM + ')'
    total = db.execute('SELECT COUNT(*) FROM ' + source + where, params).fetchone()[0]
    pages = max(1, (total + 49) // 50)
    page = min(page, pages)
    rows = [dict(row) for row in db.execute('SELECT * FROM ' + source + where +
        ' ORDER BY created_at DESC, source DESC, id DESC LIMIT 50 OFFSET ?', [*params, (page - 1) * 50])]
    return dict(rows=rows, total=total, page=page, pages=pages, q=q, entity=entity,
                date_from=start, date_to=end, entities=ENTITIES)
