"""Merge invoice name/quantity/amount rows without fuzzy product matching."""
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment


def _number(value, location):
    if value is None or isinstance(value, bool):
        raise ValueError(f'{location} 缺少有效数字，请补全后再合并。')
    try:
        result = Decimal(str(value).replace(',', '').strip())
    except InvalidOperation:
        raise ValueError(f'{location} 不是有效数字。') from None
    if not result.is_finite():
        raise ValueError(f'{location} 不是有限数字。')
    return result


def analyze_invoice_names(path):
    """Read the first sheet; only skip recognizable summary formulas/labels."""
    source = load_workbook(path, data_only=False, read_only=True)
    cached = load_workbook(path, data_only=True, read_only=True)
    try:
        sheet = source.worksheets[0]
        if sheet.max_row > 100001 or sheet.max_column > 100:
            raise ValueError('文件过大，最多支持 100000 条明细、100 列。')
        rows = iter(sheet.iter_rows())
        header = next(rows, ())
        labels = [str(c.value or '').strip() for c in header]
        if any(labels.count(key) != 1 for key in ('名称', '数量', '价格')):
            raise ValueError('第一个工作表的首行须包含唯一的“名称”“数量”“价格”列。')
        indices = [labels.index(key) for key in ('名称', '数量', '价格')]
        groups = OrderedDict()
        details = []
        skipped = []
        cached_rows = iter(cached.worksheets[0].iter_rows(values_only=True))
        next(cached_rows, None)
        for row_number, (row, values) in enumerate(zip(rows, cached_rows), start=2):
            if all(c.value is None for c in row):
                continue
            name_cell, quantity_cell, amount_cell = [row[i] for i in indices]
            name = str(name_cell.value or '').strip()
            if name_cell.data_type == 'f':
                raise ValueError(f'第 {row_number} 行名称为公式，请转换为文本后上传。')
            # A nameless SUM footer is not an invoice line (the supplied template uses this).
            formula_footer = (not name and quantity_cell.value is None and
                              amount_cell.data_type == 'f' and
                              str(amount_cell.value).upper().startswith('=SUM('))
            if name in ('合计', '总计', '总合计') or formula_footer:
                skipped.append(row_number)
                continue
            if not name:
                raise ValueError(f'第 {row_number} 行有数据但名称为空，无法确定归属。')
            numbers = [_number(values[i], f'第 {row_number} 行{labels[i]}') for i in indices[1:]]
            entry = groups.setdefault(name, [Decimal(0), Decimal(0)])
            entry[0] += numbers[0]
            entry[1] += numbers[1]
            details.append([row_number, str(name_cell.value), *numbers])
        if not details:
            raise ValueError('没有可合并的有效明细。')
        return {'groups': [[name, *values] for name, values in groups.items()],
                'details': details, 'skipped': skipped, 'sheet': sheet.title,
                'totals': [sum((r[i] for r in details), Decimal(0)) for i in (2, 3)]}
    finally:
        source.close()
        cached.close()


def build_invoice_name_merge(path):
    result = analyze_invoice_names(path)
    wb = Workbook()
    summary = wb.active
    summary.title = '名称合并'
    summary.append(['名称', '数量', '价格'])
    for row in result['groups']:
        summary.append([row[0], float(row[1]), float(row[2])])
    summary.append(['合计', float(result['totals'][0]), float(result['totals'][1])])
    detail = wb.create_sheet('原始明细')
    detail.append(['源行号', '名称', '数量', '价格'])
    for row in result['details']:
        detail.append([row[0], row[1], float(row[2]), float(row[3])])
    check = wb.create_sheet('核对说明')
    for row in [
        ['项目', '结果'], ['来源文件', Path(path).name], ['来源工作表', result['sheet']],
        ['原明细行数', len(result['details'])], ['合并后名称数', len(result['groups'])],
        ['数量总计', float(result['totals'][0])], ['价格总计', float(result['totals'][1])],
        ['跳过的原合计行', '、'.join(map(str, result['skipped'])) or '无'],
        ['合并规则', '名称去除首尾空格后完全相同才合并；数量、价格分别累加。'],
        ['价格口径', '价格按每行金额处理，不作为单价；不同名称不自动归类。'],
    ]:
        check.append(row)
    for ws in wb:
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = f'A1:{ws.cell(1,ws.max_column).column_letter}{ws.max_row - (1 if ws == summary else 0)}'
        for c in ws[1]:
            c.fill = PatternFill('solid', fgColor='234D65')
            c.font = Font(color='FFFFFF', bold=True)
        ws.row_dimensions[1].height = 28
        for column in ws.columns:
            ws.column_dimensions[column[0].column_letter].width = 26
        for row in ws.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value, str):
                    c.data_type = 's'
                c.alignment = Alignment(vertical='center', wrap_text=True)
                if isinstance(c.value, (int,float)):
                    c.number_format = '#,##0.00' if c.column == ws.max_column else '#,##0.########'
        if ws == check:
            ws.column_dimensions['B'].width = 85
            for i in (9,10): ws.row_dimensions[i].height = 32
    output = BytesIO()
    wb.save(output)
    wb.close()
    return output.getvalue()
