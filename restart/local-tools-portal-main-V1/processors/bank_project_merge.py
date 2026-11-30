"""Selected bank worksheets aggregated by their final project column."""
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from io import BytesIO

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

MAX_ROWS = 100000
MAX_COLUMNS = 100
TOTAL_LABELS = {'合计', '总计', '小计', '本月合计', '本年累计'}


def _amount(cell, cached, location):
    value = cached if cell.data_type == 'f' else cell.value
    if value in (None, ''):
        if cell.data_type == 'f':
            raise ValueError(f'{location} 公式没有计算结果，请用 Excel 重新计算并保存。')
        return Decimal(0)
    if isinstance(value, bool):
        raise ValueError(f'{location} 金额格式无效。')
    try:
        number = Decimal(str(value).replace(',', '').strip())
    except InvalidOperation:
        raise ValueError(f'{location} 金额格式无效。') from None
    if not number.is_finite():
        raise ValueError(f'{location} 金额格式无效。')
    return number


def _sheet_kind(sheet):
    headers = [str(cell.value or '').strip() for cell in next(sheet.iter_rows(max_row=1), ())]
    while headers and not headers[-1]:
        headers.pop()
    return 'personal' if headers == ['名称', '项目', '金额'] else 'bank'


def _read_personal_sheet(sheet, cached_sheet):
    # Only inherit labels inside actual merged cells. A truly blank name is ambiguous.
    merged_labels = {}
    for region in sheet.merged_cells.ranges:
        if region.min_col > 3:
            continue
        if region.min_col != region.max_col or region.min_col == 3:
            raise ValueError('个人模板仅支持名称、项目列各自纵向合并，金额列须逐行填写。')
        if region.max_row > MAX_ROWS:
            raise ValueError('合并单元格超出最大支持行数。')
        anchor = sheet.cell(region.min_row, region.min_col)
        for row_number in range(region.min_row, region.max_row + 1):
            merged_labels[(row_number, region.min_col)] = anchor
    records, blanks, skipped = [], [], []
    cached_rows = cached_sheet.iter_rows(min_row=2, max_col=3, values_only=True)
    for row_number, (row, cached) in enumerate(zip(sheet.iter_rows(min_row=2, max_col=3), cached_rows), 2):
        if row[2].value in (None, ''):
            continue
        name_cell = merged_labels.get((row_number, 1), row[0])
        project_cell = merged_labels.get((row_number, 2), row[1])
        if name_cell.data_type == 'f' or project_cell.data_type == 'f':
            raise ValueError(f'第 {row_number} 行名称或项目是公式，请转为文本。')
        name = str(name_cell.value or '').strip()
        project = str(project_cell.value or '').strip()
        if name in TOTAL_LABELS or project in TOTAL_LABELS:
            skipped.append(row_number)
            continue
        if not name:
            raise ValueError(f'第 {row_number} 行名称为空，且不在名称合并单元格内，请补齐名称。')
        amount = _amount(row[2], cached[2], f'第 {row_number} 行第 3 列')
        records.append(((name, project), [amount]))
        if not project:
            blanks.append({'row': row_number, 'name': name, 'amount': str(amount)})
    if not records:
        raise ValueError('没有可汇总的金额明细。')
    return records, blanks, skipped


def _read_sheet(sheet, cached_sheet):
    if sheet.max_row > MAX_ROWS or sheet.max_column > MAX_COLUMNS:
        raise ValueError('最多支持每表 100000 行、100 列。')
    if _sheet_kind(sheet) == 'personal':
        return _read_personal_sheet(sheet, cached_sheet)
    rows = iter(sheet.iter_rows())
    header = next(rows, ())
    used = [i for i, cell in enumerate(header) if cell.value not in (None, '')]
    if not used or used[-1] < 4 or str(header[used[-1]].value).strip() != '项目':
        raise ValueError('首行最后一个有效表头须为“项目”，且须包含第 3、4 列金额。')
    project_index = used[-1]
    allowed_headers = ({'金额', '汇入', '汇入金额', '收入', '收入金额'},
                       {'金额', '汇出', '汇出金额', '支出', '支出金额'})
    for index, allowed in zip((2, 3), allowed_headers):
        if str(header[index].value or '').strip() not in allowed:
            raise ValueError('第 3 列须为汇入金额，第 4 列须为汇出金额（表头可为“金额”）。')
    cached_rows = iter(cached_sheet.iter_rows(values_only=True))
    next(cached_rows, None)
    records, blanks, skipped = [], [], []
    for row_number, (row, cached) in enumerate(zip(rows, cached_rows), 2):
        if all(cell.value in (None, '') for cell in row):
            continue
        if all(cell.value is None or str(cell.value).strip() == '' for cell in row[:2]):
            skipped.append(row_number)
            continue
        project_cell = row[project_index]
        project = str(project_cell.value or '').strip()
        # Recognizable subtotal labels are excluded to avoid counting them twice.
        labels = [str(cell.value or '').strip() for cell in row[:2]] + [project]
        if any(label in TOTAL_LABELS for label in labels):
            skipped.append(row_number)
            continue
        if project_cell.data_type == 'f':
            raise ValueError(f'第 {row_number} 行项目是公式，请转为文本。')
        if row[2].value in (None, '') and row[3].value in (None, ''):
            continue
        amounts = [_amount(row[i], cached[i], f'第 {row_number} 行第 {i+1} 列') for i in (2, 3)]
        records.append((project, amounts))
        if not project:
            blanks.append({'row': row_number, 'incoming': str(amounts[0]), 'outgoing': str(amounts[1])})
    if not records:
        raise ValueError('没有可汇总的金额明细。')
    return records, blanks, skipped


def inspect_bank_workbook(path):
    workbook = load_workbook(path, read_only=False, data_only=False)
    try:
        cached = load_workbook(path, read_only=True, data_only=True)
        try:
            reports = []
            for sheet in workbook:
                report = {'kind': _sheet_kind(sheet), 'name': sheet.title, 'eligible': False, 'blank_projects': [], 'skipped_rows': []}
                try:
                    rows, blanks, skipped = _read_sheet(sheet, cached[sheet.title])
                    report.update(eligible=True, row_count=len(rows), blank_projects=blanks, skipped_rows=skipped)
                except ValueError as exc:
                    report['reason'] = str(exc)
                reports.append(report)
            return reports
        finally:
            cached.close()
    finally:
        workbook.close()


def build_bank_project_merge(path, selected_sheets, *, mode='combined', blank_policy=''):
    if not selected_sheets or len(set(selected_sheets)) != len(selected_sheets):
        raise ValueError('请勾选至少一个工作表，且不能重复选择。')
    if mode not in {'combined', 'separate'} or blank_policy not in {'', 'include', 'skip'}:
        raise ValueError('汇总选项无效。')
    source = load_workbook(path, read_only=False, data_only=False)
    output = Workbook()
    output.remove(output.active)
    try:
        cached = load_workbook(path, read_only=True, data_only=True)
        try:
            combined = {}
            for name in selected_sheets:
                if name not in source.sheetnames:
                    raise ValueError(f'工作表“{name}”不存在，请重新读取文件。')
                try:
                    rows, blanks, _ = _read_sheet(source[name], cached[name])
                except ValueError as exc:
                    raise ValueError(f'工作表“{name}” · {exc}') from exc
                if blanks and not blank_policy:
                    raise ValueError(f'工作表“{name}”存在未填写项目，请先选择处理方式。')
                kind = _sheet_kind(source[name])
                groups = combined.setdefault(kind, OrderedDict()) if mode == 'combined' else OrderedDict()
                for key, amounts in rows:
                    project = key[1] if kind == 'personal' else key
                    if not project and blank_policy == 'skip':
                        continue
                    label = project or '未填写项目'
                    group_key = (key[0], label) if kind == 'personal' else label
                    total = groups.setdefault(group_key, [Decimal(0)] * len(amounts))
                    for index, amount in enumerate(amounts):
                        total[index] += amount
                if mode == 'separate':
                    _write_summary(output, name, groups, kind)
            if mode == 'combined':
                for kind, groups in combined.items():
                    title = '个人项目汇总' if kind == 'personal' else '项目汇总'
                    _write_summary(output, title, groups, kind)
        finally:
            cached.close()
        result = BytesIO()
        output.save(result)
        return result.getvalue()
    finally:
        source.close()
        output.close()


def _write_summary(workbook, name, groups, kind):
    if not groups:
        raise ValueError(f'“{name}”按当前选项没有可导出的项目。')
    if kind == 'personal':
        _write_personal_summary(workbook, name, groups)
        return
    sheet = workbook.create_sheet(name)
    sheet.append(['项目', '汇入金额', '汇出金额'])
    for label, amounts in groups.items():
        sheet.append([label, float(amounts[0]), float(amounts[1])])
        sheet.cell(sheet.max_row, 1).data_type = 's'
    sheet.append(['合计', float(sum(v[0] for v in groups.values())), float(sum(v[1] for v in groups.values()))])
    _format_summary(sheet, money_column=2)


def _format_summary(sheet, money_column):
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = f'A1:C{sheet.max_row-1}'
    for column in 'ABC':
        sheet.column_dimensions[column].width = 30 if column == 'A' else 22
    for row in sheet:
        for cell in row:
            cell.alignment = Alignment(vertical='center', wrap_text=True)
            if cell.column >= money_column and cell.row > 1:
                cell.number_format = '#,##0.00;[Red]-#,##0.00'
        sheet.row_dimensions[row[0].row].height = 24
    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='234D65')
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)



def _write_personal_summary(workbook, name, groups):
    sheet = workbook.create_sheet(name)
    sheet.append(['名称', '项目', '金额'])
    by_name = OrderedDict()
    for (person, project), amounts in groups.items():
        by_name.setdefault(person, []).append((project, amounts[0]))
    for person, projects in by_name.items():
        first_row = sheet.max_row + 1
        for project, amount in projects:
            sheet.append([person, project, float(amount)])
            sheet.cell(sheet.max_row, 1).data_type = 's'
            sheet.cell(sheet.max_row, 2).data_type = 's'
        if sheet.max_row > first_row:
            sheet.merge_cells(start_row=first_row, start_column=1, end_row=sheet.max_row, end_column=1)
    sheet.append(['合计', None, float(sum(amounts[0] for amounts in groups.values()))])
    _format_summary(sheet, money_column=3)
    sheet.column_dimensions['B'].width = 42
    # Filtering merged name blocks would hide their labels on some detail rows.
    sheet.auto_filter.ref = None
