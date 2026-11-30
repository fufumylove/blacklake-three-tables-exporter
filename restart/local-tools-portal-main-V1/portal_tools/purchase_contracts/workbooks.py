from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import zipfile
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from lxml import etree as ET
from openpyxl import Workbook, load_workbook

NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
TAG = '{' + NS['m'] + '}'
HEADERS = ['销售合同', '客户合同', '中文品名', '产品编号', '合同数量', '计量单位', '分配采购员',
           '采购币种', '采购单价', '采购总价', '厂商编号', '厂商简称', '交货日期', '采购合同']
CONTACT_FIELDS = {
    'short': '供应商简称', 'full': '供应商全称', 'address': '单位地址', 'postal': '邮政编码',
    'legal': '供方法人', 'representative': '供方代表', 'phone': '电话', 'fax': '传真',
    'account_holder': '收款户名', 'account': '银行账号', 'tax': '税号', 'bank': '开户银行', 'supplier_signed_date': '供方签订日期', 'supplier_email': '供应商邮箱',
    'merchandiser': '跟单姓名', 'merchandiser_email': '跟单邮箱', 'buyer_email': '采购邮箱', 'cc': '抄送邮箱',
}
REQUIRED_CONTACT = ('short', 'full', 'address', 'legal', 'representative')


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def text(value):
    if value is None:
        return ''
    if isinstance(value, (date, datetime)):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def normalized(value):
    return re.sub(r'\s+', '', text(value)).replace('（', '(').replace('）', ')')


def safe_archive(content):
    if len(content) > 20 * 1024 * 1024:
        raise ValueError('Excel 文件不能超过 20 MB。')
    try:
        z = zipfile.ZipFile(io.BytesIO(content))
        if sum(i.file_size for i in z.infolist()) > 150 * 1024 * 1024 or len(z.infolist()) > 3000:
            raise ValueError('Excel 解压内容过大。')
        if any('vbaProject' in i.filename or 'externalLinks/' in i.filename for i in z.infolist()):
            raise ValueError('请上传不含宏或外部链接的 xlsx 文件。')
        return z
    except zipfile.BadZipFile as exc:
        raise ValueError('文件不是有效的 xlsx。') from exc


def read_table(content):
    safe_archive(content).close()
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        ws.reset_dimensions()
        iterator = ws.iter_rows(values_only=True)
        headers = [text(v) for v in next(iterator, ())]
        if len(set(h for h in headers if h)) != len([h for h in headers if h]):
            raise ValueError('表头存在重复列名。')
        rows = []
        for number, row in enumerate(iterator, 2):
            if number > 50001:
                raise ValueError('最多支持 50,000 条明细。')
            if not any(text(v) for v in row):
                continue
            rows.append((number, {h: text(v) for h, v in zip(headers, row) if h}))
        return headers, rows
    finally:
        wb.close()


def read_plans(content):
    headers, records = read_table(content)
    missing = [h for h in HEADERS if h not in headers]
    if missing:
        raise ValueError('总表缺少列：' + '、'.join(missing))
    groups = defaultdict(list)
    if records and any(v.strip().rstrip(':：') in ('合计','汇总','总计') for v in records[-1][1].values()):
        records=records[:-1]
    for number, raw in records:
        if not raw.get('产品编号'):
            raise ValueError(f'第 {number} 行缺少产品编号。')
        row = {h: raw.get(h, '') for h in HEADERS}
        row['合同备注'] = raw.get('合同备注', '')
        # Retain duplicates as a multiset: no unsafe row-number identity or quantity collapse.
        key = digest([normalized(row[h]) for h in ('销售合同', '客户合同', '产品编号', '厂商编号', '厂商简称', '分配采购员')])
        groups[key].append(row)
    if not groups:
        raise ValueError('总表没有产品明细。')
    return {key: sorted(rows, key=encode) for key, rows in groups.items()}


def decimal(value, label):
    try:
        number = Decimal(str(value).replace(',', ''))
    except (InvalidOperation, ValueError):
        raise ValueError(f'{label}不是有效数字。') from None
    if not number.is_finite() or number < 0 or number > Decimal('100000000000'):
        raise ValueError(f'{label}超出有效范围。')
    return number


def contract_value(row, key):
    # Only server-created adjustment rows may carry a negative fee.
    if row.get('_amendment_fee') is True and key in ('采购单价', '采购总价'):
        try:
            value = Decimal(str(row[key]))
            if not value.is_finite() or value >= 0 or value < Decimal('-100000000000') or value != value.quantize(Decimal('.01')):
                raise ValueError
            if str(row.get('合同数量')) != '1' or row['采购单价'] != row['采购总价']:
                raise ValueError
            return value
        except (InvalidOperation, ValueError):
            raise ValueError('费用扣减行无效。') from None
    return decimal(row[key], key)


def money_upper(value):
    amount = decimal(value, '金额').quantize(Decimal('.01'))
    units = ['元', '万', '亿', '兆']
    digits = '零壹贰叁肆伍陆柒捌玖'
    integer, cents = divmod(int(amount * 100), 100)
    groups = []
    while integer:
        integer, part = divmod(integer, 10000)
        groups.append(part)
    out = ''
    for index in range(len(groups)-1, -1, -1):
        part = groups[index]
        if not part:
            if out and not out.endswith('零'): out += '零'
            continue
        if out and part < 1000 and not out.endswith('零'): out += '零'
        chunk = ''
        for power, unit in ((3, '仟'), (2, '佰'), (1, '拾'), (0, '')):
            digit = part // (10**power) % 10
            if digit: chunk += digits[digit] + unit
            elif chunk and not chunk.endswith('零'): chunk += '零'
        out += chunk.rstrip('零') + (units[index] if index else '')
    out = out.rstrip('零') + '元' if out else '零元'
    jiao, fen = divmod(cents, 10)
    return out + (digits[jiao] + '角' if jiao else ('零' if fen else '')) + (digits[fen] + '分' if fen else ('整' if not jiao else ''))


def contract_bytes(template: Path, rows, contact, buyer, number, signed_date):
    """Patch the supplied OOXML; styles, boilerplate, media and relationships survive."""
    if not rows or len(rows) > 5000:
        raise ValueError('每份合同需包含 1 至 5,000 条明细。')
    if any(r['采购币种'].upper() != 'CNY' for r in rows):
        raise ValueError('当前模板为人民币含税合同；美元或未填币种需先提供对应模板。')
    for r in rows:
        for h in ('销售合同', '产品编号', '中文品名', '计量单位', '交货日期'):
            if not r[h]: raise ValueError(f'计划缺少{h}，请更新总表。')
        for h in ('合同数量', '采购单价', '采购总价'): contract_value(r, h)
    with zipfile.ZipFile(template) as archive:
        sheet = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
        data = sheet.find('m:sheetData', NS)
        prototype = copy.deepcopy(next(r for r in data if r.get('r') == '9'))
        delta = len(rows) - 43
        for row in list(data):
            n = int(row.get('r'))
            if 9 <= n <= 51:
                data.remove(row)
            elif n >= 52 and delta:
                row.set('r', str(n + delta))
                for c in row:
                    c.set('r', re.sub(r'\d+', str(n + delta), c.get('r')))
        def cell(row, col, value):
            ref = f'{col}{row.get("r")}'
            c = next((c for c in row if c.get('r') == ref), None)
            if c is None: c = ET.SubElement(row, TAG+'c', r=ref)
            for node in list(c): c.remove(node)
            c.attrib.pop('t', None)
            if isinstance(value, Decimal):
                ET.SubElement(c, TAG+'v').text = str(value)
            else:
                c.set('t', 'inlineStr')
                ET.SubElement(ET.SubElement(c, TAG+'is'), TAG+'t').text = str(value or '')
        for i in range(len(rows)):
            row = copy.deepcopy(prototype)
            row.set('r', str(i+9))
            for c in row: c.set('r', re.sub(r'\d+', str(i+9), c.get('r')))
            values = {}
            if i < len(rows):
                r = rows[i]
                values = dict(zip('ACDEFGHIJKL', [r['销售合同'], r['中文品名'], r['产品编号'], r['客户合同'],
                    contract_value(r, '采购单价'), decimal(r['合同数量'], '数量'), r['计量单位'],
                    contract_value(r, '采购总价'), r['交货日期'], '', '']))
            for col in 'ABCDEFGHIJKL': cell(row, col, values.get(col, ''))
            data.append(row)
        data[:] = sorted(data, key=lambda r: int(r.get('r')))
        def set_value(ref, value):
            n = int(re.search(r'\d+', ref)[0]); col = re.match('[A-Z]+', ref)[0]
            if n >= 52: n += delta
            row = next(r for r in data if int(r.get('r')) == n)
            cell(row, col, value)
        total = sum((contract_value(r, '采购总价') for r in rows), Decimal(0))
        for ref, value in {'B4':contact['full'], 'I4':number, 'E52':money_upper(total), 'I52':total,
            'C84':buyer, 'C90':signed_date, 'H80':contact['full'], 'H81':contact['address'],
            'H82':contact['postal'], 'H83':contact['legal'], 'H84':contact['representative'],
            'H85':contact['phone'], 'H86':contact['fax'], 'H87':contact['account'],
            'H88':contact['tax'], 'H89':contact['bank'], 'H90':contact.get('supplier_signed_date','')}.items(): set_value(ref, value)
        merges = sheet.find('m:mergeCells', NS)
        def shift_ref(ref):
            return re.sub(r'(\$?[A-Z]+\$?)(\d+)', lambda m: m[1]+str(int(m[2])+(delta if int(m[2])>=52 else 0)), ref)
        for merge in list(merges):
            if re.fullmatch(r'A(?:[9]|[1-4]\d|5[01]):B\d+', merge.get('ref')):
                merges.remove(merge)
            else: merge.set('ref', shift_ref(merge.get('ref')))
        for i in range(len(rows)): ET.SubElement(merges, TAG+'mergeCell', ref=f'A{i+9}:B{i+9}')
        merges.set('count', str(len(merges)))
        dimension = sheet.find('m:dimension', NS)
        if dimension is not None: dimension.set('ref', shift_ref(dimension.get('ref')))
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as target:
            for member in archive.infolist():
                content = archive.read(member.filename)
                if member.filename == 'xl/worksheets/sheet1.xml': content = ET.tostring(sheet, xml_declaration=True, encoding='UTF-8', standalone=True)
                elif member.filename == 'xl/workbook.xml' and delta:
                    root = ET.fromstring(content)
                    for defined in root.findall('m:definedNames/m:definedName', NS):
                        if defined.get('name') == '_xlnm.Print_Area': defined.text = shift_ref(defined.text)
                    content = ET.tostring(root, xml_declaration=True, encoding='UTF-8', standalone=True)
                elif member.filename.startswith('xl/drawings/drawing') and member.filename.endswith('.xml') and delta:
                    root = ET.fromstring(content)
                    for node in root.iter():
                        if ET.QName(node).localname == 'row' and node.text and int(node.text) >= 51: node.text = str(int(node.text)+delta)
                    content = ET.tostring(root, xml_declaration=True, encoding='UTF-8', standalone=True)
                target.writestr(member, content)
        from .layout import compact_contract
        return compact_contract(output.getvalue())


def contacts_workbook(contacts):
    wb = Workbook(); ws = wb.active; ws.title = '供应商合同资料'
    ws.append(list(CONTACT_FIELDS.values()))
    for item in contacts:
        ws.append([item.get(k, '') for k in CONTACT_FIELDS])
    for row in ws:
        for c in row:
            if c.data_type == 'f': c.data_type = 's'
    ws.freeze_panes = 'A2'; ws.auto_filter.ref = ws.dimensions
    for col in ws.columns: ws.column_dimensions[col[0].column_letter].width = 24
    stream = io.BytesIO(); wb.save(stream); return stream.getvalue()
