"""Compact generated contract sheets without rewriting their OOXML resources."""
from __future__ import annotations

import bisect
import copy
import io
import math
import re
import unicodedata
import zipfile

from lxml import etree as ET
from openpyxl import load_workbook

NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
TAG = '{' + NS['m'] + '}'


def compact_contract(content, *, last_column=12, remove_blank=True):
    last_letter = chr(64 + last_column)
    wb = load_workbook(io.BytesIO(content), data_only=True)
    try:
        ws = wb.worksheets[0]
        total = next((r for r in range(9, ws.max_row+1) if ws.cell(r,1).value == '金额总计'), None)
        if total is None: raise ValueError('合同模板缺少金额总计行。')
        removed = [r for r in range(9,total) if not any(ws.cell(r,c).value not in (None,'') for c in range(1,13))]
        if not remove_blank: removed = []
        widths = {c: 13.0 for c in range(1,13)}
        for dim in ws.column_dimensions.values():
            for c in range(dim.min or 1, (dim.max or dim.min or 1)+1): widths[c] = dim.width
        # The template hides the populated first delivery column. Show it and
        # hide only the unused duplicate delivery column.
        hide_duplicate = last_column == 12 and all(ws.cell(r,11).value in (None,'') for r in range(9,total))
        if hide_duplicate: widths[11] = 0
        headings = {r for r in range(3,ws.max_row+1) if ws.cell(r,1).value and not any(ws.cell(r,c).value not in (None,'') for c in range(2,13))}
        merges = {(m.min_row,m.min_col):m for m in ws.merged_cells.ranges}
        signature = next((r for r in range(total+1,ws.max_row+1) if ws.cell(r,2).value=='需方单位：'), None)
        # Give names more room; the style number no longer contains packing suffixes.
        widths[3] = 36
        widths[4] = 15
        for n in range(9, total):
            value = ws.cell(n, 4).value
            if value:
                ws.cell(n, 4).value = re.split(r'[（(]', str(value), maxsplit=1)[0].strip()
        stamp_row = next((r for r in range(total+1, ws.max_row+1) if ws.cell(r,2).value == '需方盖章：'), ws.max_row+1)
        heights = {}
        for row in ws:
            n = row[0].row
            if n in removed: continue
            height = ws.row_dimensions[n].height or ws.sheet_format.defaultRowHeight or 15
            for cell in row:
                if cell.value in (None,''): continue
                if signature and n>=signature and cell.column in (2,7):continue
                span = merges.get((n,cell.column))
                if span and span.max_row > n: continue
                last = last_column if n in headings and cell.column==1 else (span.max_col if span else cell.column)
                width = max(10, sum(widths.get(c,13)*5.25 for c in range(cell.column,last+1))-6)
                size = cell.font.sz or 11
                lines = sum(max(1, math.ceil(sum(1 if unicodedata.east_asian_width(ch) in ('W','F') else .55 for ch in line)*size/width)) for line in str(cell.value).split('\n'))
                height = max(height, lines*size*1.3+5)
            heights[n] = min(409, height)
        heights[stamp_row] = 125
        signature_break = signature
    finally: wb.close()
    def shift(n): return n-bisect.bisect_left(removed,n)
    def ref(value):
        return re.sub(r'(\$?[A-Z]+\$?)(\d+)',lambda m:m[1]+str(shift(int(m[2]))),value)
    with zipfile.ZipFile(io.BytesIO(content)) as src:
        sheet=ET.fromstring(src.read('xl/worksheets/sheet1.xml'))
        styles=ET.fromstring(src.read('xl/styles.xml')); xfs=styles.find('m:cellXfs',NS); wrapped={}
        data=sheet.find('m:sheetData',NS)
        for row in list(data):
            n=int(row.get('r'))
            if n in removed: data.remove(row);continue
            row.set('r',str(shift(n)));row.set('ht',str(heights.get(n,20.1)));row.set('customHeight','1')
            for cell in row:
                cell.set('r',ref(cell.get('r')))
                if 9 <= n < total and cell.get('r').startswith('D'):
                    value = ws.cell(n,4).value
                    if value is not None:
                        for child in list(cell): cell.remove(child)
                        cell.set('t','inlineStr')
                        ET.SubElement(ET.SubElement(cell,TAG+'is'),TAG+'t').text = str(value)
                idx=int(cell.get('s','0'))
                label = bool(signature and n>=signature and re.match(r'[A-Z]+',cell.get('r'))[0] in ('B','G'))
                style_key = (idx,label)
                if style_key not in wrapped:
                    xf=copy.deepcopy(xfs[idx]);align=xf.find('m:alignment',NS)
                    if align is None:align=ET.SubElement(xf,TAG+'alignment')
                    align.set('wrapText','0' if label else '1')
                    if label:align.set('shrinkToFit','1')
                    xf.set('applyAlignment','1');wrapped[style_key]=len(xfs);xfs.append(xf)
                cell.set('s',str(wrapped[style_key]))
                for formula in cell.findall('m:f',NS):
                    if formula.text:formula.text=ref(formula.text)
        stamp_style=copy.deepcopy(xfs[0])
        align=stamp_style.find('m:alignment',NS)
        if align is None: align=ET.SubElement(stamp_style,TAG+'alignment')
        align.set('vertical','top'); stamp_style.set('applyAlignment','1')
        stamp_style_id=len(xfs);xfs.append(stamp_style)
        if stamp_row > ws.max_row:
            row = ET.SubElement(data,TAG+'row',r=str(shift(stamp_row)),ht='125',customHeight='1')
            for col, label in [('B','需方盖章：'),('G','供方盖章：')]:
                cell=ET.SubElement(row,TAG+'c',r=f'{col}{shift(stamp_row)}',t='inlineStr',s=str(stamp_style_id))
                ET.SubElement(ET.SubElement(cell,TAG+'is'),TAG+'t').text=label
        for col in sheet.findall('m:cols/m:col',NS):
            if col.get('min') in ('3','4') and col.get('min') == col.get('max'):
                col.set('width',str(widths[int(col.get('min'))]))
        xfs.set('count',str(len(xfs)))
        merges_node=sheet.find('m:mergeCells',NS)
        for merge in list(merges_node):
            nums=[int(x) for x in re.findall(r'\d+',merge.get('ref'))]
            if nums and all(r in removed for r in range(min(nums),max(nums)+1)):merges_node.remove(merge)
            else:merge.set('ref',ref(merge.get('ref')))
        for n in headings:
            if (n,1) not in merges: ET.SubElement(merges_node,TAG+'mergeCell',ref=f'A{shift(n)}:{last_letter}{shift(n)}')
        merges_node.set('count',str(len(merges_node)))
        if hide_duplicate:
            for col in sheet.findall('m:cols/m:col',NS):
                if col.get('min')=='10' and col.get('max')=='10':col.set('hidden','0')
                if col.get('min')=='11' and col.get('max')=='11':col.set('hidden','1')
        dimension=sheet.find('m:dimension',NS)
        if dimension is not None:dimension.set('ref',f'A1:{last_letter}{shift(stamp_row)}')
        props=sheet.find('m:sheetPr',NS)
        if props is None:props=ET.Element(TAG+'sheetPr');sheet.insert(0,props)
        page_props=props.find('m:pageSetUpPr',NS)
        if page_props is None:page_props=ET.SubElement(props,TAG+'pageSetUpPr')
        page_props.set('fitToPage','1')
        setup=sheet.find('m:pageSetup',NS)
        if setup is not None:
            setup.set('fitToWidth','1');setup.set('fitToHeight','0');setup.attrib.pop('scale',None)
        for breaks in sheet.findall('m:rowBreaks',NS)+sheet.findall('m:colBreaks',NS):sheet.remove(breaks)
        if signature_break:
            breaks=ET.Element(TAG+'rowBreaks',count='1',manualBreakCount='1')
            ET.SubElement(breaks,TAG+'brk',id=str(shift(signature_break)-1),min='0',max='16383',man='1')
            # Break elements precede drawings in worksheet schema order.
            drawing=sheet.find('m:drawing',NS)
            sheet.insert(list(sheet).index(drawing) if drawing is not None else len(sheet),breaks)
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as dst:
            for member in src.infolist():
                raw=src.read(member.filename)
                if member.filename=='xl/worksheets/sheet1.xml':raw=ET.tostring(sheet)
                elif member.filename=='xl/styles.xml':raw=ET.tostring(styles)
                elif member.filename=='xl/workbook.xml':
                    root=ET.fromstring(raw)
                    for name in root.findall('m:definedNames/m:definedName',NS):
                        if name.get('name')=='_xlnm.Print_Area':
                            name.text=ref(name.text)
                            if signature_break:
                                sheet_name="'"+ws.title.replace("'","''")+"'"
                                name.text=f'{sheet_name}!$A$1:${last_letter}${shift(signature_break)-1},{sheet_name}!$A${shift(signature_break)}:${last_letter}${shift(stamp_row)}'
                    raw=ET.tostring(root)
                elif member.filename.startswith('xl/drawings/drawing') and member.filename.endswith('.xml'):
                    root=ET.fromstring(raw)
                    for node in root.iter():
                        if ET.QName(node).localname=='row' and node.text:node.text=str(shift(int(node.text)+1)-1)
                    raw=ET.tostring(root)
                dst.writestr(member,raw)
        return out.getvalue()
