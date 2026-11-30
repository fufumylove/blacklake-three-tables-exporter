"""Import Q8 purchase contracts with their original record identities and print bindings."""
from __future__ import annotations

import copy
import io
import json
import re
import zipfile
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from lxml import etree as ET

from .service import Rejected, now
from .workbooks import NS, TAG, decimal, digest, encode, money_upper, text

TEMPLATES = {
    'cny': ('阿拉秀经销采购合同范本', 'q8_cny_template.xlsx'),
    'usd': ('Orientgrow-Bright经销采购合同范本-美金', 'q8_usd_template.xlsx'),
}


def value(row, key):
    return text(row.get(key))


def first_index(rows, field):
    result = {}
    for row in sorted(rows, key=lambda r: int(r['sid'])):
        result.setdefault((value(row, 'cid'), value(row, field)), row)
    return result


def prepare(source):
    suppliers = first_index(source['suppliers'], 'SupplierNo')
    contacts = first_index(source['suppliercontacts'], 'pid')
    sales = first_index(source['salesorders'], 'SalesOrderNo')
    exporters = first_index(source['dic_consigner'], 'CHNName')
    buyers = first_index(source['dic_sales'], 'SalesMan')
    lines = defaultdict(list)
    for line in source['purchaseordersline']:
        lines[(value(line, 'cid'), value(line, 'pid'))].append(line)
    numbers = Counter(value(r, 'PurchaseOrderNo') for r in source['purchaseorders'])
    records = []
    for order in source['purchaseorders']:
        cid = value(order, 'cid')
        supplier = suppliers.get((cid, value(order, 'SupplierNo')), {})
        contact = contacts.get((cid, value(supplier, 'rid')), {})
        exporter = exporters.get((cid, value(order, 'Exporter')), {})
        buyer = buyers.get((cid, value(order, 'PurchasingAgent')), {})
        # These two lookups deliberately reproduce the supplied templates' bindings.
        bank = suppliers.get((cid, value(order, 'SalesOrderNo')), {})
        details = sorted(lines.pop((cid, value(order, 'rid')), []),
                         key=lambda r: (Decimal(str(r.get('sort_id') or 0)), int(r['sid'])))
        rows = []
        for line in details:
            sale = sales.get((cid, value(line, 'SalesOrderNo')), {})
            rows.append({
                'A': value(line, 'SalesOrderNo'), 'C': value(line, 'CHNItemName'),
                'D': value(line, 'ItemNo'), 'E': value(sale, 'CustomerContractNo'),
                'F': value(line, 'PurchasePrice'), 'G': value(line, 'OrderQty'),
                'H': value(line, 'Unit'), 'J': value(line, 'PromiseDate')[:10],
                'K': value(line, 'Memo'),
            })
        date = value(order, 'OrderDate')[:10]
        cells = {
            'B3': value(order, 'Exporter'), 'B4': value(supplier, 'SupplierCorpName'),
            'I4': value(order, 'PurchaseOrderNo'),
            'E11': money_upper(decimal(order.get('TotalOrderAmount') or 0, '货值合计')),
            'C25': value(supplier, 'ClearingWay'), 'C39': value(order, 'Exporter'),
            'H39': value(supplier, 'SupplierCorpName'),
            'C40': value(exporter, 'CHNAddress'), 'H40': value(supplier, 'Address'),
            'C41': value(exporter, 'PostCode'), 'H41': value(supplier, 'Postcode'),
            'C42': value(exporter, 'LegalPerson'), 'H42': value(contact, 'Name'),
            'C43': value(order, 'PurchasingAgent'), 'H43': value(contact, 'Name'),
            'C44': value(buyer, 'Phone'), 'H44': value(contact, 'Phone'),
            'C45': value(buyer, 'Fax'), 'H45': value(contact, 'Fax'),
            'C46': value(exporter, 'BankAccount'), 'H46': value(bank, 'Account'),
            'C47': value(exporter, 'ITIN'), 'C48': value(exporter, 'Bank'),
            'H48': value(bank, 'Bank'), 'C49': date, 'H49': date,
        }
        issues = []
        if not supplier: issues.append('供应商资料未匹配')
        if not details: issues.append('原合同无产品明细')
        if numbers[value(order, 'PurchaseOrderNo')] > 1: issues.append('原合同号重复，已按原记录分别保留')
        currency = value(order, 'PurchaseCurrency')
        template = {'CNY': 'cny', '人民币': 'cny', 'USD': 'usd'}.get(currency.upper(), '')
        if not template: issues.append('采购币种待核对，请选择下载范本')
        body = {'order': order, 'lines': details, 'rows': rows, 'cells': cells,
                'template': template, 'issues': issues}
        records.append((digest([cid, value(order, 'rid')]), value(order, 'PurchaseOrderNo'),
                        value(order, 'PurchasingAgent'), value(order, 'SupplierShortName'),
                        value(order, 'PurchaseOrderStatus'), currency, date, body))
    return records, [row for group in lines.values() for row in group]


def contract_body(record, snapshot):
    ident, number, buyer, supplier, status, currency, date, original = record
    rows = []
    for mapped, line in zip(original['rows'], original['lines']):
        rows.append({'销售合同': mapped['A'], '客户合同': mapped['E'], '中文品名': mapped['C'],
                     '产品编号': mapped['D'], '合同数量': mapped['G'], '采购单价': mapped['F'],
                     '采购总价': value(line, 'PurchaseAmount') or str(Decimal(mapped['F'] or 0) * Decimal(mapped['G'] or 0)),
                     '交货日期': mapped['J'], '计量单位': mapped['H'], '采购币种': currency,
                     '厂商编号': value(original['order'], 'SupplierNo'), '厂商简称': supplier,
                     '分配采购员': buyer, '采购合同': number})
    return {'q8_id': ident, 'source_number': number, 'source_status': status,
            'source_snapshot': snapshot, 'q8_template': original['template'],
            'issues': original['issues'], 'version': 1, 'buyer': buyer, 'rows': rows,
            'contact': {'full': original['cells']['B4']}, 'signed_date': date,
            'created': snapshot, 'plan_keys': [], 'fingerprints': {}, 'plan_changed': False,
            'differences': [], 'difference_note': '', 'confirmed': False}


def import_source(service, actor, source, snapshot):
    if actor.get('role') != 'admin': raise Rejected('仅管理员可以迁入畅想合同。', 403)
    records, orphans = prepare(source)
    fingerprint = digest(source)
    report = {'contracts': len(records), 'lines': len(source['purchaseordersline']),
              'orphan_lines': len(orphans), 'orphan_records': orphans,
              'issues': dict(Counter(issue for record in records for issue in record[-1]['issues']))}
    with service.store.connect(True) as db:
        previous = db.execute('SELECT body FROM q8_contract_imports WHERE fingerprint=?', (fingerprint,)).fetchone()
        if previous: return json.loads(previous[0]) | {'duplicate': True}
        buyers = service.settings(db).get('buyers', {})
        for record in records:
            ident, number, buyer, supplier, status, currency, date, original = record
            current = db.execute('SELECT fingerprint FROM q8_contracts WHERE id=?', (ident,)).fetchone()
            content_hash = digest(original)
            if current and current[0] != content_hash:
                raise Rejected('已有畅想合同内容变化，请先核对后续版本再更新。', 409)
            db.execute('INSERT OR IGNORE INTO q8_contracts VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (ident, number, buyer, supplier, status, currency, date, snapshot, content_hash, encode(original)))
            if db.execute('SELECT 1 FROM contracts WHERE id=?', (ident,)).fetchone(): continue
            existing = db.execute('SELECT id,body FROM contracts WHERE number=?', (number,)).fetchone()
            if existing and not json.loads(existing['body']).get('q8_id'):
                raise Rejected('合同号与工作台现有合同重复，请先核对对应关系。', 409)
            # Retain both original records when Q8 itself has duplicate numbers.
            stored_number = number if not existing else number + ' [Q8 ' + ident + ']'
            body = contract_body(record, snapshot)
            db.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?,?)',
                       (ident, buyers.get(buyer, 0), stored_number, supplier, 'imported', 1, encode(body)))
            db.execute('INSERT INTO versions VALUES(?,?,?,?)', (ident, 1, encode(body), ''))
        report['matching'] = reconcile_links(db)
        db.execute('INSERT INTO q8_contract_imports VALUES(?,?,?,?)', (fingerprint, snapshot, now(), encode(report)))
        service.event(db, actor['id'], '畅想采购合同已迁入合同进度', body={k: v for k, v in report.items() if k != 'orphan_records'})
    return report


def reconcile_links(db):
    numbers = defaultdict(set)
    keys = defaultdict(set)
    for row in db.execute('SELECT id,number,body FROM q8_contracts'):
        numbers[row['number']].add(row['id'])
        original = json.loads(row['body'])
        supplier = value(original['order'], 'SupplierNo')
        for line in original['lines']:
            key = (value(line, 'SalesOrderNo'), value(line, 'ItemNo'), supplier)
            if all(key): keys[key].add(row['id'])
    if not numbers: return {}
    def match(row):
        number = str(row.get('采购合同') or '').strip()
        if number: return numbers.get(number, set()), 'number'
        key = tuple(str(row.get(name) or '').strip() for name in ('销售合同', '产品编号', '厂商编号'))
        return keys.get(key, set()), 'fields'
    db.execute('DELETE FROM q8_shipment_links')
    counts = Counter()
    for record in db.execute('SELECT id,body FROM shipment_rows WHERE active=1'):
        candidates, method = match(json.loads(record['body']))
        if len(candidates) == 1:
            db.execute('INSERT INTO q8_shipment_links VALUES(?,?,?)', (record['id'], next(iter(candidates)), method))
            counts[method] += 1
        else: counts['ambiguous' if candidates else 'unmatched'] += 1
    for plan in db.execute("SELECT key,body,contract_id FROM plans WHERE active=1"):
        if plan['contract_id']: continue
        matches = [match(row)[0] for row in json.loads(plan['body'])]
        if matches and all(len(m) == 1 for m in matches) and len(set.union(*matches)) == 1:
            db.execute("UPDATE plans SET contract_id=?,task='contract' WHERE key=?",
                       (next(iter(matches[0])), plan['key']))
            counts['plans'] += 1
    return dict(counts)


def original_contract(service, actor, ident):
    with service.store.connect() as db:
        contract = service.get_contract(db, ident)
        if not service.readable(actor, contract, db): raise Rejected('无权访问该合同。', 403)
        row = db.execute('SELECT body FROM q8_contracts WHERE id=?', (ident,)).fetchone()
        if not row: raise Rejected('该合同没有畅想原始范本数据。', 404)
        return contract, json.loads(row['body'])


def linked_shipments(db, ident):
    return [dict(row) | {'body': json.loads(row['body'])} for row in db.execute(
        'SELECT s.*,l.method FROM q8_shipment_links l JOIN shipment_rows s ON s.id=l.shipment_id '
        'WHERE l.contract_id=? AND s.active=1 ORDER BY s.position,s.id', (ident,))]


def workbook(body, template_key):
    if template_key not in TEMPLATES: raise Rejected('请选择合同范本。')
    path = Path(__file__).with_name(TEMPLATES[template_key][1])
    rows = body['rows']
    count = max(1, len(rows))
    delta = count - 1
    if count > 5000: raise Rejected('单份合同超过 5,000 行，请核对原合同。')

    def shift(ref):
        def move(match):
            number = int(match[2])
            return match[1] + str(number + delta if number >= 10 else number)
        return re.sub(r'([A-Z]+\$?)(\d+)', move, ref)

    def set_cell(row, column, data, formula=None):
        ref = column + row.get('r')
        cell = next((c for c in row if c.get('r') == ref), None)
        if cell is None: cell = ET.SubElement(row, TAG + 'c', r=ref)
        for child in list(cell): cell.remove(child)
        cell.attrib.pop('t', None)
        if formula is not None: ET.SubElement(cell, TAG + 'f').text = formula
        if isinstance(data, Decimal):
            ET.SubElement(cell, TAG + 'v').text = str(data)
        else:
            cell.set('t', 'inlineStr')
            ET.SubElement(ET.SubElement(cell, TAG + 'is'), TAG + 't').text = text(data)

    with zipfile.ZipFile(path) as archive:
        sheet = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
        data = sheet.find('m:sheetData', NS)
        prototype = copy.deepcopy(next(row for row in data if row.get('r') == '9'))
        for row in list(data):
            number = int(row.get('r'))
            if number == 9:
                data.remove(row)
            elif number >= 10:
                row.set('r', str(number + delta))
                for cell in row: cell.set('r', shift(cell.get('r')))
        totals = []
        for index in range(count):
            row = copy.deepcopy(prototype)
            number = index + 9
            row.set('r', str(number))
            for cell in row: cell.set('r', re.sub(r'\d+', str(number), cell.get('r')))
            record = rows[index] if rows else {}
            for column in 'ABCDEFGHJK':
                item = record.get(column, '')
                if column in ('F', 'G') and item != '': item = decimal(item, column)
                set_cell(row, column, item)
            amount = decimal(record.get('F') or 0, '单价') * decimal(record.get('G') or 0, '数量')
            totals.append(amount)
            set_cell(row, 'I', amount, f'F{number}*G{number}')
            data.append(row)
        data[:] = sorted(data, key=lambda row: int(row.get('r')))
        by_number = {row.get('r'): row for row in data}
        for ref, item in body['cells'].items():
            ref = shift(ref)
            column, number = re.fullmatch(r'([A-Z]+)(\d+)', ref).groups()
            set_cell(by_number[number], column, item)
        set_cell(by_number[str(11 + delta)], 'I', sum(totals, Decimal(0)), f'SUM(I8:I{10 + delta})')
        merges = sheet.find('m:mergeCells', NS)
        for merge in merges: merge.set('ref', shift(merge.get('ref')))
        for number in range(10, 9 + count): ET.SubElement(merges, TAG + 'mergeCell', ref=f'A{number}:B{number}')
        merges.set('count', str(len(merges)))
        sheet.find('m:dimension', NS).set('ref', f'A1:K{49 + delta}')
        # Bindings in cell comments belong to Q8. The generated workbook is fully resolved.
        for name in ('legacyDrawing', 'drawing'):
            for node in sheet.findall('m:' + name, NS): sheet.remove(node)
        book = ET.fromstring(archive.read('xl/workbook.xml'))
        for node in book.findall('m:definedNames/m:definedName', NS):
            if node.get('name') == '_xlnm.Print_Area': node.text = f"'Sheet1'!$A$1:$K${49 + delta}"
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as result:
            for item in archive.infolist():
                content = archive.read(item.filename)
                if item.filename == 'xl/worksheets/sheet1.xml': content = ET.tostring(sheet, encoding='UTF-8', xml_declaration=True)
                elif item.filename == 'xl/workbook.xml': content = ET.tostring(book, encoding='UTF-8', xml_declaration=True)
                elif item.filename == 'xl/comments1.xml':
                    comments = ET.fromstring(content)
                    comments.find('m:commentList', NS).clear()
                    content = ET.tostring(comments, encoding='UTF-8', xml_declaration=True)
                result.writestr(item, content)
        from .layout import compact_contract
        return compact_contract(output.getvalue(), last_column=11, remove_blank=False)
