"""Buyer-scoped shipment rows and persistent, independently editable status."""
import json
import uuid
from collections import defaultdict, deque

from .workbooks import digest, encode, normalized, read_table


KEY_FIELDS = ('销售合同', '客户合同', '产品编号', '厂商编号', '厂商简称', '分配采购员')


def source_rows(content):
    headers, records = read_table(content)
    if '分配采购员' not in headers:
        raise ValueError('总表缺少分配采购员列。')
    if records and any(value.strip().rstrip(':：') in ('合计', '汇总', '总计') for value in records[-1][1].values()):
        records.pop()
    headers = [header for header in headers if header and header != '已出运']
    return headers, [{header: row.get(header, '') for header in headers} for _, row in records]


def sync_rows(db, headers, rows):
    previous = defaultdict(list)
    for record in db.execute('SELECT * FROM shipment_rows WHERE active=1 ORDER BY position,id'):
        previous[record['business_key']].append(dict(record))
    incoming = defaultdict(list)
    for position, row in enumerate(rows):
        key = digest([normalized(row.get(field, '')) for field in KEY_FIELDS])
        incoming[key].append((position, row))
    retained = set()
    for key, entries in incoming.items():
        exact = defaultdict(deque)
        for record in previous[key]:
            exact[record['body']].append(record)
        unmatched = []
        for position, row in entries:
            body = encode(row)
            if exact[body]:
                record = exact[body].popleft()
                retained.add(record['id'])
                db.execute('UPDATE shipment_rows SET position=? WHERE id=?', (position, record['id']))
            else:
                unmatched.append((position, row))
        remaining = [record for record in previous[key] if record['id'] not in retained]
        # Only a unique remaining pair can inherit a status after a content edit.
        if len(remaining) == len(unmatched) == 1:
            record = remaining[0]
            position, row = unmatched.pop()
            retained.add(record['id'])
            db.execute('UPDATE shipment_rows SET body=?,buyer=?,position=?,revision=revision+1 WHERE id=?',
                       (encode(row), row.get('分配采购员', ''), position, record['id']))
        for position, row in unmatched:
            ident = uuid.uuid4().hex
            retained.add(ident)
            db.execute('INSERT INTO shipment_rows(id,business_key,buyer,body,position) VALUES(?,?,?,?,?)',
                       (ident, key, row.get('分配采购员', ''), encode(row), position))
    for records in previous.values():
        for record in records:
            if record['id'] not in retained:
                db.execute('UPDATE shipment_rows SET active=0,revision=revision+1 WHERE id=?', (record['id'],))
    db.execute('INSERT OR REPLACE INTO shipment_metadata VALUES(1,?)', (encode(headers),))
    from .q8_contracts import reconcile_links
    reconcile_links(db)


def migrate_rows(db, root):
    if db.execute("SELECT 1 FROM migrations WHERE name='shipment-tracking-v1'").fetchone():
        return
    source = db.execute('SELECT file_id FROM plan_sources ORDER BY id DESC LIMIT 1').fetchone()
    if source and (root / 'files' / source['file_id']).is_file():
        headers, rows = source_rows((root / 'files' / source['file_id']).read_bytes())
    else:
        rows = [row for plan in db.execute('SELECT body FROM plans WHERE active=1 ORDER BY buyer,supplier,key')
                for row in json.loads(plan['body'])]
        headers = list(dict.fromkeys(header for row in rows for header in row))
    sync_rows(db, headers, rows)
    db.execute("INSERT INTO migrations VALUES('shipment-tracking-v1')")


def procurement_manager(service, actor, db):
    settings = service.settings(db)
    return service.reviewer(actor, settings) and actor['id'] == settings.get('reviewer1_id')


def leadership_readonly(service, actor, db):
    settings = service.settings(db)
    return service.reviewer(actor, settings) and not procurement_manager(service, actor, db)


def filter_scope(service, actor, db, query, status, raw_filters, exclude=None):
    from .service import Rejected
    metadata = db.execute('SELECT headers FROM shipment_metadata WHERE id=1').fetchone()
    headers = json.loads(metadata['headers']) if metadata else []
    try:
        filters = json.loads(raw_filters or '{}')
    except (ValueError, TypeError):
        raise Rejected('列筛选条件无效。') from None
    if not isinstance(filters, dict) or any(
        key not in ['已出运', *headers] or not isinstance(values, list)
        or any(not isinstance(value, str) for value in values)
        for key, values in filters.items()
    ):
        raise Rejected('列筛选条件无效。')
    if status not in ('all', 'blank', 'yes', 'no'):
        raise Rejected('请选择有效的出运状态。')
    names = service.buyer_names(actor, db)
    clauses = ['active=1']
    params = []
    if actor.get('role') != 'admin' and not service.reviewer(actor, service.settings(db)):
        clauses.append('buyer IN (' + ','.join('?' for _ in names) + ')')
        params.extend(names)
    if status != 'all':
        clauses.append('shipped=?')
        params.append('' if status == 'blank' else status)
    if query.strip():
        clauses.append('instr(lower(body),lower(?))>0')
        params.append(query.strip())
    for header, values in filters.items():
        if header == exclude:
            continue
        expression, arguments = column_expression(header)
        clauses.append(expression + ' IN (SELECT value FROM json_each(?))')
        params.extend([*arguments, encode(values)])
    return headers, names, filters, ' AND '.join(clauses), params


def column_expression(header):
    if header == '已出运':
        return "CASE shipped WHEN 'yes' THEN '是' WHEN 'no' THEN '否' ELSE '' END", []
    return "COALESCE(CAST(json_extract(body, ?) AS TEXT),'')", ['$.' + json.dumps(header, ensure_ascii=False)]


def filter_options(service, actor, header, query='', status='all', raw_filters='{}'):
    from .service import Rejected
    with service.store.connect() as db:
        headers, _, _, where, params = filter_scope(service, actor, db, query, status, raw_filters, exclude=header)
        if header not in ['已出运', *headers]:
            raise Rejected('筛选列不存在。')
        expression, arguments = column_expression(header)
        rows = db.execute('SELECT ' + expression + ' AS value,COUNT(*) AS count FROM shipment_rows WHERE '
                          + where + ' GROUP BY value ORDER BY value', [*arguments, *params])
        return [dict(row) for row in rows]


def overview(service, actor, query='', status='all', page=1, raw_filters='{}'):
    with service.store.connect() as db:
        headers, names, filters, where, params = filter_scope(service, actor, db, query, status, raw_filters)
        count = db.execute('SELECT count(*) FROM shipment_rows WHERE ' + where, params).fetchone()[0]
        pages = max(1, (count + 49) // 50)
        page = min(max(1, page), pages)
        readonly = leadership_readonly(service, actor, db)
        manager = procurement_manager(service, actor, db)
        records = []
        for record in db.execute('SELECT * FROM shipment_rows WHERE ' + where + ' ORDER BY position,id LIMIT 50 OFFSET ?',
                                 [*params, (page - 1) * 50]):
            row = dict(record)
            row['body'] = json.loads(row['body'])
            link = db.execute('SELECT contract_id,method FROM q8_shipment_links WHERE shipment_id=?', (row['id'],)).fetchone()
            row['contract_link'] = None
            if link and service.readable(actor, service.get_contract(db, link['contract_id']), db):
                row['contract_link'] = dict(link)
            row['editable'] = manager or (not readonly and row['buyer'] in names)
            records.append(row)
        metadata = db.execute('SELECT headers FROM shipment_metadata WHERE id=1').fetchone()
        headers = json.loads(metadata['headers']) if metadata else []
        return dict(rows=records, headers=headers, count=count, page=page, pages=pages,
                    query=query, status=status, filters=filters, filters_json=encode(filters), manager=manager, mapped=manager or readonly or bool(names) or actor.get('role') == 'admin', readonly=readonly)


def set_status(service, actor, ident, status, revision):
    from .service import Rejected, now
    if status not in ('', 'yes', 'no'):
        raise Rejected('已出运只能选择空白、是或否。')
    with service.store.connect(True) as db:
        if leadership_readonly(service, actor, db):
            raise Rejected('当前账号仅可查看出运明细，不能修改状态。', 403)
        row = db.execute('SELECT * FROM shipment_rows WHERE id=? AND active=1', (ident,)).fetchone()
        if not row or (not procurement_manager(service, actor, db) and row['buyer'] not in service.buyer_names(actor, db)):
            raise Rejected('只能修改本人名下的出运明细。', 403)
        if row['revision'] != revision:
            raise Rejected('明细已更新，请刷新后重新确认出运状态。', 409)
        if row['shipped'] == status:
            return
        db.execute('UPDATE shipment_rows SET shipped=?,revision=revision+1,updated=?,updated_by=? WHERE id=?',
                   (status, now(), actor['id'], ident))
        service.event(db, actor['id'], '出运明细状态更新',
                      body={'shipment_id': ident, 'buyer': row['buyer'], 'before': row['shipped'], 'after': status})
