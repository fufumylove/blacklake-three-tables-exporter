"""Permission-bound backup purchase import, with user-owned one-shot previews."""
import csv
import hmac
import io
import json
from pathlib import Path
import secrets
import time
import zipfile
from xml.etree.ElementTree import ParseError

from flask import abort, redirect, render_template, request, Response, url_for
from openpyxl.utils.exceptions import InvalidFileException

from .inventory_store import initialize
from .sales_store import connect
from .purchase_import import TEMPLATE_HEADERS, initialize_batches, parse_purchase_file, prepare_purchase, preview_purchase, commit_purchase


def register_purchase_import_v2(app, *, db_path, require_access, current_user_id, csrf_token, can_action):
    def guard(write=False):
        denied = require_access('materials_erp', url_for('materials_erp_v2_purchase'))
        if denied is not None:
            return denied
        if current_user_id() is None or not can_action('purchase', 'view') or not can_action('purchase', 'create'):
            abort(403)
        if write and not hmac.compare_digest(str(request.form.get('csrf_token', '')), str(csrf_token())):
            abort(403)

    def path():
        return Path(db_path())

    def setup():
        initialize(path())
        with connect(path()) as db:
            initialize_batches(db)

    def get_batch(db, token):
        row = db.execute('SELECT * FROM erp_purchase_import_batches_v2 WHERE token=? AND actor_id=? AND created_at>?',
                         (token, current_user_id(), int(time.time()) - 86400)).fetchone()
        if row is None:
            abort(404)
        return row

    @app.get('/materials-erp/v2/purchase/import/template')
    def materials_erp_v2_purchase_import_template():
        denied = guard()
        if denied is not None:
            return denied
        output = io.StringIO(newline='')
        csv.writer(output).writerow(TEMPLATE_HEADERS)
        return Response('\ufeff' + output.getvalue(), mimetype='text/csv', headers={'Content-Disposition':'attachment; filename=purchase-order-template.csv'})

    @app.route('/materials-erp/v2/purchase/import', methods=['GET', 'POST'])
    def materials_erp_v2_purchase_import():
        denied = guard(request.method == 'POST')
        if denied is not None:
            return denied
        if request.method == 'POST':
            upload = request.files.get('file')
            if not upload or not upload.filename:
                return render_template('materials_erp_v2_purchase_import.html', csrf_token=csrf_token(), parsed=None, result=None, form_error='请选择采购订单文件'), 400
            try:
                parsed = parse_purchase_file(upload.stream.read(5 * 1024 * 1024 + 1), upload.filename)
            except (ValueError, KeyError, OSError, zipfile.BadZipFile, ParseError, InvalidFileException, csv.Error) as exc:
                message = '文件无法读取：' + (str(exc) if isinstance(exc, ValueError) else '请检查文件格式和模板表头')
                return render_template('materials_erp_v2_purchase_import.html', csrf_token=csrf_token(), parsed=None, result=None, form_error=message), 400
            setup()
            token = secrets.token_urlsafe(24)
            with connect(path()) as db:
                db.execute('BEGIN IMMEDIATE')
                parsed = prepare_purchase(db, parsed)
                db.execute('DELETE FROM erp_purchase_import_batches_v2 WHERE created_at<?', (int(time.time()) - 86400,))
                db.execute('INSERT INTO erp_purchase_import_batches_v2(token,actor_id,payload,created_at) VALUES(?,?,?,?)',
                           (token, current_user_id(), json.dumps(parsed, ensure_ascii=False), int(time.time())))
            return redirect(url_for('materials_erp_v2_purchase_import_batch', token=token))
        return render_template('materials_erp_v2_purchase_import.html', csrf_token=csrf_token(), parsed=None, result=None)

    @app.route('/materials-erp/v2/purchase/import/<token>', methods=['GET', 'POST'])
    def materials_erp_v2_purchase_import_batch(token):
        denied = guard(request.method == 'POST')
        if denied is not None:
            return denied
        setup()
        with connect(path()) as db:
            if request.method == 'POST':
                db.execute('BEGIN IMMEDIATE')
            batch = get_batch(db, token)
            raw = json.loads(batch['payload'])
            if request.method == 'POST':
                if batch['state'] != 'preview':
                    return '该批次已经提交，请刷新查看结果', 409
                result = commit_purchase(db, raw, current_user_id())
                db.execute("UPDATE erp_purchase_import_batches_v2 SET state='done',result=? WHERE token=?", (json.dumps(result, ensure_ascii=False), token))
                return redirect(url_for('materials_erp_v2_purchase_import_batch', token=token))
            parsed = preview_purchase(db, raw) if batch['state'] == 'preview' else raw
            result = json.loads(batch['result']) if batch['result'] else None
        return render_template('materials_erp_v2_purchase_import.html', csrf_token=csrf_token(), token=token, parsed=parsed, result=result)

    @app.get('/materials-erp/v2/purchase/import/<token>/errors')
    def materials_erp_v2_purchase_import_errors(token):
        denied = guard()
        if denied is not None:
            return denied
        setup()
        with connect(path()) as db:
            batch = get_batch(db, token)
            errors = json.loads(batch['result'])['failures'] if batch['result'] else preview_purchase(db, json.loads(batch['payload']))['errors']
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(('行号', '采购单号', '失败原因'))
        for error in errors:
            values = [str(error.get(key, '')) for key in ('row', 'order_no', 'reason')]
            writer.writerow(["'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value for value in values])
        return Response('\ufeff' + output.getvalue(), mimetype='text/csv', headers={'Content-Disposition':'attachment; filename=purchase-import-errors.csv'})
