"""Continuous, read-only view of a contract's archived shipment workbook."""
from io import BytesIO

from openpyxl import load_workbook

from .workbooks import safe_archive, text


def shipment_table(content):
    with safe_archive(content):
        pass
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        sheet = workbook.worksheets[0]
        sheet.reset_dimensions()
        rows = []
        header_index = None
        width = 0
        for index, values in enumerate(sheet.iter_rows(values_only=True)):
            if index >= 50020 or len(values) > 300:
                raise ValueError('出运明细过大，请下载原文件查看。')
            row = [text(value) for value in values]
            width = max(width, len(row))
            if header_index is None and index < 20 and '厂商简称' in row:
                header_index = len(rows)
            rows.append(row)
        if header_index is None:
            raise ValueError('出运附件中找不到明细表头，请下载原文件查看。')
        headers = rows[header_index]
        return {
            'preamble': [' · '.join(value for value in row if value)
                         for row in rows[:header_index] if any(row)],
            'headers': headers + [''] * (width - len(headers)),
            'rows': [row + [''] * (width - len(row))
                     for row in rows[header_index + 1:] if any(row)],
        }
    finally:
        workbook.close()
