"""Finance upload adapter using the portal's existing audit/archive boundary."""
import tempfile
import time
from pathlib import Path
from flask import flash, redirect, request, url_for


def run_invoice_name_merge(deps):
    from processors.invoice_name_merge import build_invoice_name_merge
    started = time.monotonic()
    context = dict(tool_key='invoice_name_merge', tool_name='发票名称合并', source_kind='official_tool')
    deps.set_audit_context(**context)
    upload = request.files.get('workbook')
    try:
        if upload is None or not upload.filename:
            raise ValueError('请先选择 Excel 文件。')
        if Path(upload.filename).suffix.lower() != '.xlsx':
            raise ValueError('仅支持 .xlsx 文件，请另存为此格式后上传。')
        with tempfile.TemporaryDirectory(prefix='invoice_name_merge_') as directory:
            path = deps.save_uploaded_workbook(upload, Path(directory), '电子发票统计')
            content = build_invoice_name_merge(path)
        name = '发票名称合并结果.xlsx'
    except Exception as exc:
        deps.record_tool_run_event(**context, status='failed', duration_ms=int((time.monotonic()-started)*1000), upload_count=int(bool(upload)), output_names=[], error_message=str(exc))
        flash(f'名称合并失败：{exc}')
        return redirect(url_for('tool_page', tool_id='invoice_name_merge'))
    deps.record_tool_run_event(**context, status='success', duration_ms=int((time.monotonic()-started)*1000), upload_count=1, output_names=[name])
    return deps.send_archived_bytes(content, download_name=name, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
