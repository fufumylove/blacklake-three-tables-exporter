"""Inspect and export through the same catalog-authorized POST endpoint."""
import hashlib
import tempfile
import time
from pathlib import Path

from flask import jsonify, request

from processors.bank_project_merge import build_bank_project_merge, inspect_bank_workbook


def run_bank_project_merge(deps):
    started = time.monotonic()
    context = dict(tool_key='bank_project_merge', tool_name='银行账项目合并', source_kind='official_tool')
    deps.set_audit_context(**context)
    upload = request.files.get('workbook')
    action = request.form.get('action', '')
    try:
        if upload is None or not upload.filename:
            raise ValueError('请先选择银行账文件。')
        if Path(upload.filename).suffix.lower() != '.xlsx':
            raise ValueError('请上传 .xlsx 文件。')
        if action not in {'inspect', 'export'}:
            raise ValueError('请先读取工作表，再勾选需要合并的工作表。')
        with tempfile.TemporaryDirectory(prefix='bank_project_merge_') as directory:
            path = deps.save_uploaded_workbook(upload, Path(directory), '银行账 Excel')
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if action == 'inspect':
                return jsonify(sheets=inspect_bank_workbook(path), digest=digest)
            if request.form.get('digest') != digest:
                raise ValueError('文件已变化，请重新读取并选择工作表。')
            content = build_bank_project_merge(
                path, request.form.getlist('sheets'),
                mode=request.form.get('mode', 'combined'),
                blank_policy=request.form.get('blank_policy', ''),
            )
        filename = '银行账项目合并.xlsx'
    except ValueError as exc:
        error = str(exc)
    except Exception:
        error = '无法读取文件，请检查文件是否为有效且未加密的 Excel 工作簿。'
    else:
        deps.record_tool_run_event(**context, status='success', duration_ms=int((time.monotonic()-started)*1000), upload_count=1, output_names=[filename])
        return deps.send_archived_bytes(content, download_name=filename, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    deps.record_tool_run_event(**context, status='failed', duration_ms=int((time.monotonic()-started)*1000), upload_count=int(bool(upload)), output_names=[], error_message=error)
    return jsonify(error=error), 400
