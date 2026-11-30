# -*- coding: utf-8 -*-
"""Offline desktop adapter. Keep this module compatible with Python 3.4."""
import json
import os
import shutil
import tempfile
import uuid
import zipfile
from datetime import datetime
from legacy_compat import Path

TOOLS = {
    'standard': ('唛头生成', ('kmart.xlsx', 'target.xlsx')),
    'cambodia': ('柬埔寨唛头生成', ('au.xlsx', 'nz.xlsx')),
    'christmas': ('柬埔寨圣诞唛头生成', ('christmas_au.xlsx', 'christmas_nz.xlsx', 'christmas_target.xlsx', 'markings.xlsx')),
    'home040': ('040部门圣诞唛头', ('home_au.xlsx', 'home_nz.xlsx', 'home_tg.xlsx')),
}
FIELDS = [('delivery_date', '交货日期'), ('sales_contract', '销售合同'),
          ('customer_order', '客户合同'), ('product_code', '产品编号'), ('chinese_name', '中文品名')]


def run(mode, source, destination, fields=None, resources=None):
    import mark_engine as engine
    if mode not in TOOLS:
        raise ValueError('工具类型不正确。')
    source = os.path.abspath(source)
    if not os.path.isfile(source):
        raise ValueError('请先选择有效的 Excel 文件。')
    if os.path.splitext(source)[1].lower() not in ('.xls', '.xlsx', '.xlsm', '.xltx', '.xltm'):
        raise ValueError('请选择 .xls / .xlsx / .xlsm / .xltx / .xltm 文件。')
    fields = list(fields or [])
    if len(fields) != len(set(fields)) or any(f not in dict(FIELDS) for f in fields):
        raise ValueError('文件名设置不正确。')
    if not destination.strip():
        raise ValueError('请选择结果保存文件夹。')
    destination = os.path.abspath(destination)
    os.makedirs(destination, exist_ok=True)
    title, names = TOOLS[mode]
    resources = resources or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates')
    templates = [Path(os.path.join(resources, name)) for name in names]
    if not all(p.is_file() for p in templates):
        raise ValueError('内置模板不完整，请重新复制原始 EXE 文件。')
    functions = {'standard': engine.generate_standard_mark_files,
                 'cambodia': engine.generate_cambodia_mark_files,
                 'christmas': engine.generate_christmas_mark_files,
                 'home040': engine.generate_xmas_mark_files}
    # A new private batch prevents overwrites and publishes only checked results.
    stage = tempfile.mkdtemp(prefix='.mark-', dir=destination)
    final = os.path.join(destination, '{}_{}_{}'.format(title, datetime.now().strftime('%Y%m%d_%H%M%S'), uuid.uuid4().hex[:6]))
    try:
        with tempfile.TemporaryDirectory(prefix='mark-source-') as source_tmp:
            snapshot = os.path.join(source_tmp, 'input' + os.path.splitext(source)[1])
            shutil.copyfile(source, snapshot)
            if os.path.splitext(source)[1].lower() == '.xls':
                from xls_reader import load_xls_values
                workbook = load_xls_values(snapshot)
                snapshot = os.path.join(source_tmp, 'input.xlsx')
                workbook.save(snapshot)
                workbook.close()
            generated, issues = functions[mode](Path(snapshot), *templates, output_dir=Path(stage), filename_fields=fields)
        generated = [str(p) for p in generated]
        for filename in generated:
            with zipfile.ZipFile(filename) as archive:
                bad = archive.testzip()
                if bad:
                    raise ValueError('生成文件校验失败：' + os.path.basename(filename))
        lines = [title, '生成时间：' + datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                 '成功生成：{} 份 Excel'.format(len(generated)), '提示数量：{}'.format(len(issues)), '']
        lines.extend(issues or ['所有有效数据行已完成。'])
        report = os.path.join(stage, '生成说明.txt')
        with open(report, 'w', encoding='utf-8-sig') as stream:
            stream.write('\r\n'.join(lines))
        bundle = os.path.join(stage, title + '结果.zip')
        with zipfile.ZipFile(bundle, 'w', zipfile.ZIP_DEFLATED) as archive:
            for filename in generated + [report]:
                archive.write(filename, os.path.basename(filename))
        with zipfile.ZipFile(bundle) as archive:
            if archive.testzip():
                raise ValueError('结果压缩包校验失败。')
        os.rename(stage, final)
        return {'count': len(generated), 'issues': issues, 'folder': final,
                'files': [os.path.basename(p) for p in generated], 'zip': os.path.join(final, os.path.basename(bundle))}
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


if __name__ == '__main__':
    import sys
    with open(sys.argv[1], 'r', encoding='utf-8') as stream:
        request = json.load(stream)
    try:
        result = dict(ok=True, result=run(**request))
    except Exception as exc:
        result = dict(ok=False, error=str(exc))
    with open(sys.argv[2], 'w', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
