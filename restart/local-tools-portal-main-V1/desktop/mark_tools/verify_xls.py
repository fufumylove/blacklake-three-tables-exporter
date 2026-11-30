"""Real BIFF8 fixtures: source values, cached formulas and all four outputs."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import zipfile

from openpyxl import Workbook
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from build import MAPPING, MODES, REPO, WORK


def fixture_pair(datemode):
    sys.path.insert(0, str(WORK / 'builddeps'))
    import xlwt
    from xlwt.CompoundDoc import XlsDoc

    old, modern = xlwt.Workbook(), Workbook()
    old.dates_1904 = bool(datemode)
    if datemode:
        modern.epoch = CALENDAR_MAC_1904
    modern.active.title = '说明'
    old.add_sheet('说明').write(0, 0, '请读取第二张汇总表')
    modern.active['A1'] = '请读取第二张汇总表'
    data = [
        ['交货日期','销售合同','客户合同','客户简称','中文品名','产品编号','英文品名','合同数量','计量单位','单箱','装量','箱数','长','宽','高','净重','毛重','体积'],
        [datetime(2026,9,10),'SC-AU','0000123456','KMART040','测试收纳盒','043752935','=LITERAL TEXT',120,'PCS',12,12,10,55,26,20,3.5,4.3,0.1],
        [datetime(2026,9,11,12,30),'SC-NZ','PO-NZ','KMART040','圣诞收纳盒','43754205','TEST STORAGE BOX',120,'PCS',12,12,10,55,26,20,3.5,4.3,0.1],
        [datetime(2026,9,12),'SC-TG','PO-TG','Target040','测试产品','43754311 (987654)','TEST TARGET BOX',120,'PCS',12,12,10,55,26,20,3.5,4.3,0.1],
    ]
    data.append(list(data[1]))
    old_sheet, modern_sheet = old.add_sheet('汇总'), modern.create_sheet('汇总')
    old.active_sheet = modern.active = 1
    old_sheet.sheet_visible = True
    date_style = xlwt.easyxf(num_format_str='yyyy-mm-dd hh:mm:ss')
    for row, values in enumerate(data):
        for col, value in enumerate(values):
            if isinstance(value, datetime):
                old_sheet.write(row, col, value, date_style)
            elif row and col == 7:
                old_sheet.write(row, col, xlwt.Formula('12*10'))
            else:
                old_sheet.write(row, col, value)
            cell = modern_sheet.cell(row=row+1, column=col+1, value=value)
            if isinstance(value, str):
                cell.data_type = 's'
    old_extra = old.add_sheet('类型校验')
    old_extra.write(0,0,'0000123')
    old_extra.write(0,1,123)
    old_extra.write(0,2,True)
    old_extra.write(0,3,'=TEXT')
    old_extra.write(0,4,0.5,xlwt.easyxf(num_format_str='hh:mm:ss'))
    old_extra.write(0,5,1.5,xlwt.easyxf(num_format_str='[h]:mm:ss'))
    old_extra.row(0).set_cell_error(6, 0x2a)
    old_extra.write_merge(2,2,0,2,'合并标题')
    old_extra.visibility = 1
    # xlwt emits formulas without caches. Write known saved results into the
    # documented BIFF FORMULA result field, leaving real formula tokens intact.
    biff = bytearray(old.get_biff_data())
    position, formula_count = 0, 0
    while position + 4 <= len(biff):
        opcode, length = struct.unpack_from('<HH', biff, position)
        if opcode == 0x0006:
            struct.pack_into('<d', biff, position + 4 + 6, 120.0)
            formula_count += 1
        position += 4 + length
    assert formula_count == 4
    root = WORK/'verification'/'旧版XLS中文路径'
    root.mkdir(parents=True,exist_ok=True)
    source = root/('订单-{}.XLS'.format(datemode))
    reference = root/('订单-{}.xlsx'.format(datemode))
    XlsDoc().save(str(source), bytes(biff))
    modern.save(reference)
    return source, reference


def verify_xls(common, engine, env, snapshot):
    functions = {'standard': engine.generate_standard_mark_files, 'cambodia': engine.generate_cambodia_mark_files,
                 'christmas': engine.generate_christmas_mark_files, 'home040': engine.generate_xmas_mark_files}
    checks = []
    for datemode in (0,1):
        source, reference = fixture_pair(datemode)
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        probe = '''from datetime import datetime, time, timedelta
import sys
import legacy_compat
from xls_reader import load_xls_values
wb = load_xls_values(sys.argv[1])
assert wb.active.title == '汇总'
ws = wb.active
assert ws['A2'].value == datetime(2026, 9, 10)
assert ws['A3'].value == datetime(2026, 9, 11, 12, 30)
assert ws['C2'].value == '0000123456'
assert ws['F2'].value == '043752935'
assert ws['G2'].value == '=LITERAL TEXT' and ws['G2'].data_type == 's'
assert ws['H2'].value == 120 and type(ws['H2'].value) is int
ws = wb['类型校验']
assert ws.sheet_state == 'hidden'
assert ws['A1'].value == '0000123'
assert ws['B1'].value == 123 and type(ws['B1'].value) is int
assert ws['C1'].value is True
assert ws['D1'].value == '=TEXT' and ws['D1'].data_type == 's'
assert ws['E1'].value == time(12)
assert ws['F1'].value == timedelta(days=1.5)
assert ws['G1'].value == '#N/A' and ws['G1'].data_type == 'e'
assert ws['A3'].value == '合并标题' and ws['B3'].value is None
'''
        subprocess.run([sys.executable,'-c',probe,str(source)],env=env,check=True)
        for mode, (title,names,color) in MODES.items():
            for fields in ([],['delivery_date','customer_order','product_code','chinese_name']):
                label='xls-{}-{}-{}'.format(datemode,mode,'custom' if fields else 'default')
                baseline_dir=WORK/'verification'/label/'website'
                baseline_dir.mkdir(parents=True,exist_ok=True)
                for p in baseline_dir.glob('*.xlsx'): p.unlink()
                paths=[REPO/'tool_library/data/mark_tools'/MAPPING[n] for n in names]
                expected,issues=functions[mode](reference,*paths,output_dir=baseline_dir,filename_fields=fields)
                request={'mode':mode,'source':str(source),'destination':str(WORK/'verification'/label/'desktop'),'fields':fields}
                req,res=WORK/'xls-request.json',WORK/'xls-result.json'
                req.write_text(json.dumps(request))
                subprocess.run([sys.executable,str(common/'worker.py'),str(req),str(res)],env=env,check=True)
                response=json.loads(res.read_text())
                assert response['ok'],response
                result=response['result']
                assert result['count']==len(expected)==4,(label,result)
                assert result['issues']==issues,(label,result['issues'],issues)
                assert result['files']==[p.name for p in expected],(label,result['files'])
                for p in expected:
                    assert snapshot(p)==snapshot(Path(result['folder'])/p.name),(label,p.name)
                with zipfile.ZipFile(result['zip']) as archive:
                    assert archive.testzip() is None and len(archive.namelist())==5
                checks.append({'case':label,'outputs':4,'identical_content_and_layout':True})
                print(label,'4 outputs match XLSX baseline',flush=True)
        assert hashlib.sha256(source.read_bytes()).hexdigest()==source_hash
    for name,content in [('corrupt.xls',b'not a workbook'),('html.xls',b'<html><table><tr><td>test</td></tr></table></html>')]:
        source=WORK/name; source.write_bytes(content)
        request={'mode':'standard','source':str(source),'destination':str(WORK/'verification'/name)}
        req,res=WORK/'xls-invalid-request.json',WORK/'xls-invalid-result.json'
        req.write_text(json.dumps(request))
        subprocess.run([sys.executable,str(common/'worker.py'),str(req),str(res)],env=env,check=True)
        response=json.loads(res.read_text())
        assert not response['ok'] and 'Excel' in response['error'],response
        assert list(Path(request['destination']).iterdir())==[]
    checks.append({'case':'xls-value-types-and-failures','date_modes':[1900,1904],
                   'cached_formulas':True,'leading_zero_text':True,'active_sheet':True,'source_unchanged':True,
                   'invalid_input_publishes_no_batch':True})
    return checks
