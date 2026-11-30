"""Supplier-wide shipment snapshots from an archived, complete plan workbook."""
from io import BytesIO
from copy import copy
from openpyxl import load_workbook
from processors.purchase_supplier_split import (
    _collect_supplier_rows, _replace_formulas_with_cached_values,
    _trim_extra_columns, _trim_extra_rows, _build_supplier_workbook_from_source,
)
from .workbooks import safe_archive, digest, text


def inspect_source(content, supplier=None):
    with safe_archive(content): pass
    wb = load_workbook(BytesIO(content), data_only=False)
    values = load_workbook(BytesIO(content), data_only=True)
    try:
        found = None
        for ws in values.worksheets:
            for row in range(1, min(ws.max_row, 20)+1):
                cols = {text(ws.cell(row,col).value):col for col in range(1,min(ws.max_column,300)+1) if text(ws.cell(row,col).value)}
                if '厂商简称' in cols:
                    found = (ws,row,cols['厂商简称'],max(cols.values())); break
            if found: break
        if not found: raise ValueError('完整原表中找不到厂商简称列。')
        ws, header, col, maxcol = found
        groups, _, last = _collect_supplier_rows(ws,header_row=header,supplier_col=col,max_col=maxcol)
        headers = [text(ws.cell(header,c).value) for c in range(1,maxcol+1)]
        hashes = {name:digest([headers,[[text(ws.cell(r,c).value) for c in range(1,maxcol+1)] for r in rows]]) for name,rows in groups.items()}
        if supplier is None: return hashes
        if supplier not in groups: raise ValueError('完整原表中没有该供应商记录，请上传负责人核实。')
        source = wb[ws.title]
        _replace_formulas_with_cached_values(source,ws,max_col=maxcol,max_row=last)
        _trim_extra_columns(source,max_col=maxcol)
        _trim_extra_rows(source,max_row=last)
        buf=BytesIO(); wb.save(buf)
        content = _build_supplier_workbook_from_source(buf.getvalue(),sheet_name=ws.title,header_row=header,max_col=maxcol,rows=groups[supplier])
        # openpyxl moves cells on delete_rows, but leaves explicit row dimensions
        # at their old indices. Keep the selected source rows' height and style.
        result=load_workbook(BytesIO(content)); output=result.active
        try:
            for index in list(output.row_dimensions):
                if index>header: del output.row_dimensions[index]
            for destination,original in enumerate(groups[supplier],header+1):
                if original in source.row_dimensions:
                    dimension=copy(source.row_dimensions[original]); dimension.index=destination; dimension.hidden=False
                    output.row_dimensions[destination]=dimension
            buf=BytesIO();result.save(buf);content=buf.getvalue()
        finally: result.close()
        return content, hashes[supplier], len(groups[supplier])
    finally:
        wb.close(); values.close()
