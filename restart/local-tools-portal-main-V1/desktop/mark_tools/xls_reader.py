# -*- coding: utf-8 -*-
"""Read legacy Excel input values without Excel; Python 3.4 compatible.

The mark processors read input values only and obtain all output formatting
from their own XLSX templates. Formula values are the results saved by Excel.
"""
from datetime import timedelta
import io

import xlrd
from openpyxl import Workbook


def load_xls_values(filename):
    with open(filename, 'rb') as stream:
        signature = stream.read(8)
    if signature != b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' and signature[:2] not in (b'\x09\x00', b'\x09\x02', b'\x09\x04', b'\x09\x08'):
        raise ValueError('此文件不是旧版 Excel 工作簿，请在 Excel 中另存为 .xls 或 .xlsx 后再选择。')
    try:
        book = xlrd.open_workbook(filename, on_demand=True, use_mmap=False,
                                  formatting_info=True, ragged_rows=True, logfile=io.StringIO())
    except xlrd.XLRDError as exc:
        if 'encrypt' in str(exc).lower():
            raise ValueError('此 .xls 文件有打开密码，请先在 Excel 中取消密码后保存。')
        raise ValueError('无法读取此 .xls 文件，请确认它是 Excel 97–2003 工作簿，且文件没有损坏。')
    try:
        if not book.nsheets:
            raise ValueError('此 .xls 文件没有可读取的工作表。')
        result = Workbook()
        result.remove(result.active)
        active, selected = [], []
        for index in range(book.nsheets):
            source = book.sheet_by_index(index)
            target = result.create_sheet(source.name)
            target.sheet_state = ('visible', 'hidden', 'veryHidden')[source.visibility]
            if source.sheet_visible and not source.visibility:
                active.append(index)
            if source.sheet_selected and not source.visibility:
                selected.append(index)
            for row in range(source.nrows):
                for col, cell in enumerate(source.row(row)):
                    kind, value = cell.ctype, cell.value
                    if kind in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    if kind == xlrd.XL_CELL_DATE:
                        converted = xlrd.xldate_as_datetime(value, book.datemode)
                        value = converted.time() if 0 <= value < 1 else converted
                        # Match openpyxl's handling of elapsed time formats.
                        fmt = book.format_map[book.xf_list[cell.xf_index].format_key].format_str.lower()
                        if any(token in fmt for token in ('[h]', '[hh]', '[m]', '[mm]', '[s]', '[ss]')):
                            value = timedelta(milliseconds=round(cell.value * 86400000))
                    elif kind == xlrd.XL_CELL_BOOLEAN:
                        value = bool(value)
                    elif kind == xlrd.XL_CELL_ERROR:
                        value = xlrd.error_text_from_code.get(value, '#VALUE!')
                    elif kind == xlrd.XL_CELL_NUMBER and value.is_integer():
                        value = int(value)
                    output = target.cell(row=row + 1, column=col + 1, value=value)
                    if kind == xlrd.XL_CELL_TEXT:
                        # A literal text value beginning with '=' is not a formula.
                        output.data_type = 's'
                    elif kind == xlrd.XL_CELL_ERROR:
                        output.data_type = 'e'
            book.unload_sheet(index)
        visible = [i for i, sheet in enumerate(result.worksheets) if sheet.sheet_state == 'visible']
        result.active = (active or selected or visible or [0])[0]
        return result
    finally:
        book.release_resources()
