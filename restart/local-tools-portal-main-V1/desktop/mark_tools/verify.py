"""Compare the bundled legacy processor with the current website processor."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime
import zipfile

from openpyxl import Workbook, load_workbook
from openpyxl.xml.functions import tostring

from build import HERE, MAPPING, MODES, REPO, WORK, prepare_common


def load_engine():
    spec = importlib.util.spec_from_file_location('website_mark_engine', REPO/'processors/mark_tools.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def workbook_snapshot(path):
    wb = load_workbook(path)
    sheets = []
    for ws in wb:
        cells = {}
        for row in ws:
            for cell in row:
                # All cell content and visible style; IDs are library-specific.
                if cell.value is not None or cell.has_style:
                    cells[cell.coordinate] = {
                        'value': cell.value, 'number_format': cell.number_format,
                        'font': tostring(cell.font.to_tree()).decode(),
                        'alignment': tostring(cell.alignment.to_tree()).decode(),
                        'border': tostring(cell.border.to_tree()).decode(),
                        'fill': tostring(cell.fill.to_tree()).decode(),
                    }
        sheets.append({'name': ws.title, 'cells': cells, 'merged': sorted(map(str, ws.merged_cells.ranges)),
                       'rows': {k: dict(v) for k,v in ws.row_dimensions.items()},
                       'cols': {k: dict(v) for k,v in ws.column_dimensions.items()},
                       'page_setup': dict(ws.page_setup), 'margins': dict(ws.page_margins),
                       'print_options': dict(ws.print_options), 'print_area': str(ws.print_area),
                       'print_title_rows': ws.print_title_rows, 'print_title_cols': ws.print_title_cols})
    wb.close()
    return sheets


def verify():
    common = prepare_common()
    templates = common/'templates'
    templates.mkdir(exist_ok=True)
    for target, original in MAPPING.items():
        (templates/target).write_bytes((REPO/'tool_library/data/mark_tools'/original).read_bytes())
    source = WORK/'verification-input.xlsx'
    wb = Workbook()
    ws = wb.active
    ws.title = '汇总'
    ws.append(['交货日期','销售合同','客户合同','客户简称','中文品名','产品编号','英文品名','合同数量','计量单位','单箱','装量','箱数','长','宽','高','净重','毛重','体积'])
    for market, customer, code in [('AU','KMART040','43752935'), ('NZ','KMART040','43754205'), ('TG','Target040','43754311 (987654)')]:
        ws.append([datetime(2026,9,10),'SC-'+market,'PO-'+market,customer,'测试收纳盒',code,'TEST STORAGE BOX',120,'PCS',12,12,10,55,26,20,3.5,4.3,0.1])
    ws.append([cell.value for cell in ws[2]])
    wb.save(source)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    engine = load_engine()
    functions = {'standard': engine.generate_standard_mark_files, 'cambodia': engine.generate_cambodia_mark_files,
                 'christmas': engine.generate_christmas_mark_files, 'home040': engine.generate_xmas_mark_files}
    checks = []
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(common/'Lib/site-packages'),str(common)]), OPENPYXL_LXML='False', OPENPYXL_DEFUSEDXML='False')
    for mode, (title,names,color) in MODES.items():
        for fields in ([], ['delivery_date','customer_order','product_code','chinese_name']):
            label = mode + ('-custom' if fields else '-default')
            baseline_dir = WORK/'verification'/label/'website'
            baseline_dir.mkdir(parents=True,exist_ok=True)
            # Remove only files created by the same deterministic fixture run.
            for p in baseline_dir.glob('*.xlsx'): p.unlink()
            paths = [REPO/'tool_library/data/mark_tools'/MAPPING[n] for n in names]
            expected, issues = functions[mode](source,*paths,output_dir=baseline_dir,filename_fields=fields)
            request = {'mode': mode,'source': str(source),'destination': str(WORK/'verification'/label/'desktop'), 'fields': fields}
            request_file, result_file = WORK/(label+'-request.json'), WORK/(label+'-result.json')
            request_file.write_text(json.dumps(request))
            subprocess.run([sys.executable, str(common/'worker.py'), str(request_file), str(result_file)], env=env, check=True)
            response = json.loads(result_file.read_text())
            assert response['ok'], response
            result = response['result']
            assert result['issues'] == issues, (label,result['issues'],issues)
            assert result['files'] == [p.name for p in expected], (label,result['files'])
            assert result['count'] == 4
            for p in expected:
                actual = Path(result['folder'])/p.name
                a,b = workbook_snapshot(p), workbook_snapshot(actual)
                if a != b:
                    diagnostic = WORK/(label+'-diff.json')
                    diagnostic.write_text(json.dumps({'expected':a,'actual':b},ensure_ascii=False,default=str,indent=2))
                    raise AssertionError('Workbook difference: ' + str(diagnostic))
            with zipfile.ZipFile(result['zip']) as archive:
                assert archive.testzip() is None
                assert len(archive.namelist()) == 5
            checks.append({'case': label,'outputs':len(expected),'identical_content_and_layout':True})
            print(label, '4 outputs match website content, style, merged cells and print settings',flush=True)
    assert hashlib.sha256(source.read_bytes()).hexdigest()==source_hash
    # One malformed row must be visible as a warning; invalid input must leave no completed batch.
    ws.append([None,'SC-AU-BAD','PO-BAD','KMART040','无产品编号',None,'MISSING PRODUCT'])
    missing = WORK/'verification-missing.xlsx';wb.save(missing)
    for mode in ('cambodia','christmas','home040'):
        request={'mode':mode,'source':str(missing),'destination':str(WORK/'verification'/('warning-'+mode))}
        req,res=WORK/'warning-request.json',WORK/'warning-result.json';req.write_text(json.dumps(request))
        subprocess.run([sys.executable,str(common/'worker.py'),str(req),str(res)],env=env,check=True)
        result=json.loads(res.read_text())
        assert result['ok'] and len(result['result']['issues'])==1,result
        checks.append({'case':'warning-'+mode,'warning_count':1})
    invalid=WORK/'invalid.xlsx';invalid.write_bytes(b'not a workbook')
    request={'mode':'standard','source':str(invalid),'destination':str(WORK/'verification/invalid')}
    req,res=WORK/'invalid-request.json',WORK/'invalid-result.json';req.write_text(json.dumps(request))
    subprocess.run([sys.executable,str(common/'worker.py'),str(req),str(res)],env=env,check=True)
    assert not json.loads(res.read_text())['ok']
    assert list(Path(request['destination']).iterdir())==[]
    from verify_xls import verify_xls
    checks.extend(verify_xls(common, engine, env, workbook_snapshot))
    report={'checks':checks,'source_unchanged':True,'invalid_input_publishes_no_batch':True,'windows_runtime_tested':False}
    (WORK/'verification-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print('Parity and failure handling verified.',flush=True)


if __name__=='__main__':
    verify()
