"""Sales import preview and commit for the new, isolated ERP ledger."""
from __future__ import annotations

import csv
import hmac
import io
import json
import secrets
import time
import zipfile
from datetime import date
from pathlib import Path

from flask import abort, redirect, render_template, request, Response, url_for

from .sales_import import parse_sales_workbook
from .sales_store import connect, import_orders, initialize, set_order_approval, update_order_prices, update_order_details, create_sales_order
from .purchase_currency import currency_choices
from .purchase_contract import decode
from .document_people import people_choices, people_labels
from .amounts import gross_amount
from .sales_query import filters_from, list_sales, fulfillment_for_order
from .sales_drafts import set_draft_deleted
from .detail_rows import new_row_keys, row_has_values
from .related_documents import related_documents


def register_sales_v2(app, *, db_path, require_access, current_user_id, csrf_token, can_write, can_action=None):
    def permitted(action):
        return can_action('sales', action) if can_action is not None else (True if action == 'view' else can_write())

    def guard():
        denied = require_access("materials_erp", url_for("materials_erp_sales_v2"))
        if denied is not None:
            return denied
        if current_user_id() is None or not permitted('view'):
            abort(403)
        return None

    def check_csrf(action='create'):
        if not permitted(action):
            abort(403)
        if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(csrf_token())):
            abort(403)

    def path():
        return Path(db_path())

    def batch(token):
        with connect(path()) as db:
            return db.execute("SELECT * FROM sales_import_batches_v2 WHERE token=? AND actor_id=? AND created_at>?", (token, current_user_id(), int(time.time()) - 86400)).fetchone()

    @app.route("/materials-erp/v2/sales", methods=["GET"])
    def materials_erp_sales_v2():
        denied = guard()
        if denied is not None:
            return denied
        initialize(path())
        try:
            filters = filters_from(request.args)
        except ValueError as exc:
            return str(exc), 400
        with connect(path()) as db:
            listing = list_sales(db, filters)
        pagination = {name: url_for('materials_erp_sales_v2', **dict(listing['filters'], page=number))
                      for name, number in (('first', 1), ('previous', max(1, listing['page'] - 1)),
                                           ('next', min(listing['pages'], listing['page'] + 1)), ('last', listing['pages']))}
        return render_template("materials_erp_sales_v2.html", **listing, pagination=pagination, column_settings_user=current_user_id(), csrf_token=csrf_token(), can_print=permitted('print'), can_write=permitted('create'), can_approve=permitted('approve'), can_reverse=permitted('reverse'))

    @app.route('/materials-erp/v2/sales/new', methods=['GET', 'POST'])
    def materials_erp_sales_new():
        denied = guard()
        if denied is not None:
            return denied
        if not permitted('create'):
            abort(403)
        from .inventory_store import initialize as initialize_inventory
        initialize_inventory(path())
        error = None
        header = dict(order_on=date.today().isoformat(), currency='人民币')
        lines = [dict(product_id='', quantity='', tax_price='1', tax_rate='0', delivery_on='')]
        if request.method == 'POST':
            check_csrf()
            header = request.form.to_dict()
            fields = ('product_id', 'quantity', 'tax_price', 'tax_rate', 'delivery_on')
            columns = {key: request.form.getlist(key) for key in fields}
            count = len(columns['product_id'])
            if not 1 <= count <= 500 or any(len(values) != count for values in columns.values()):
                abort(400)
            lines = [dict(zip(fields, values)) for values in zip(*(columns[key] for key in fields))]
            try:
                order_id = create_sales_order(path(), header=header, lines=lines, actor_id=current_user_id())
            except (ValueError, TypeError, KeyError) as exc:
                error = str(exc)
            else:
                return redirect(url_for('materials_erp_sales_detail', order_id=order_id))
        with connect(path()) as db:
            currencies = currency_choices(db)
            people = people_choices(db)
            products = db.execute('SELECT id,code,name,unit FROM erp_products_v2 WHERE active=1 ORDER BY code').fetchall()
        return render_template('materials_erp_sales_new.html', header=header, lines=lines, products=products, currencies=currencies, people=people, error=error, csrf_token=csrf_token()), (409 if error else 200)

    @app.route("/materials-erp/v2/sales/<int:order_id>", methods=["GET", "POST"])
    def materials_erp_sales_detail(order_id):
        denied = guard()
        if denied is not None:
            return denied
        initialize(path())
        with connect(path()) as db:
            db.execute('BEGIN')
            order = db.execute("SELECT * FROM sales_orders_v2 WHERE id=?", (order_id,)).fetchone()
            lines = [dict(row) for row in db.execute("SELECT * FROM sales_order_lines_v2 WHERE order_id=? ORDER BY line_no", (order_id,))]
            for line in lines:
                line['gross_amount'] = gross_amount(line['quantity'], line['tax_price'])
            fulfillment_for_order(db, order_id, lines)
            related = related_documents(db, "sales", order_id, lambda module: can_action(module, "view") if can_action else True, available_endpoints=app.view_functions)
            currencies = currency_choices(db)
            people = people_choices(db)
            products = ([dict(row) for row in db.execute('SELECT id,code,name,unit FROM erp_products_v2 WHERE active=1 ORDER BY code')]
                        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_products_v2'").fetchone() else [])
        if not order or order['deleted']:
            abort(404)
        error = None
        submitted_form = None
        new_keys = ['new1']
        detail_fields = ('product_id', 'product_code', 'product_name', 'unit', 'quantity', 'tax_price', 'tax_rate', 'delivery_on')
        if request.method == "POST":
            check_csrf()
            submitted = request.form.getlist('line_id')
            if len(submitted) != len(set(submitted)) or len(submitted) > 5000:
                abort(400)
            try:
                if request.form.get('edit_details') == '1':
                    removed = set(request.form.getlist('remove'))
                    if not removed.issubset(submitted):
                        abort(400)
                    try:
                        new_keys = new_row_keys(request.form, detail_fields, limit=5000) or ['new1']
                    except ValueError as exc:
                        abort(400, description=str(exc))
                    keys = [line_id for line_id in submitted if line_id not in removed]
                    keys += [key for key in new_keys if row_has_values(request.form, key, detail_fields,
                             defaults={'tax_price': '1', 'tax_rate': '0'})]
                    if any(not request.form.get('product_code:' + key, '').strip() and not request.form.get('product_id:' + key, '').strip() for key in keys):
                        raise ValueError('商品明细请填写商品编码；不需要的新增行请移除')
                    values = [dict(id='' if key.startswith('new') else key, **{field: request.form.get(field + ':' + key, '') for field in detail_fields}) for key in keys]
                    update_order_details(path(), order_id, header=request.form, lines=values, expected_ids=submitted, expected_revision=int(request.form.get('revision', '')), actor_id=current_user_id())
                else:
                    values = {line_id: {'tax_price': request.form.get('tax_price:' + line_id, ''), 'tax_rate': request.form.get('tax_rate:' + line_id, '')} for line_id in submitted}
                    update_order_prices(path(), order_id, currency=request.form.get('currency'), currency_id=request.form.get('currency_id'), lines=values, actor_id=current_user_id())
            except (ValueError, KeyError, TypeError) as exc:
                error = str(exc)
                submitted_form = request.form
            else:
                return redirect(url_for('materials_erp_sales_detail', order_id=order_id))
        fields = ('product_code', 'product_name', 'unit', 'quantity', 'tax_price', 'tax_rate', 'delivery_on')
        if submitted_form is not None and submitted_form.get('edit_details') == '1':
            editor_lines = [dict(id=key, removed=key in submitted_form.getlist('remove'),
                                 **{field: submitted_form.get(field + ':' + key, '') for field in fields})
                            for key in submitted_form.getlist('line_id')]
        else:
            editor_lines = lines
        def destination_allowed(module):
            return can_action(module, 'view') and can_action(module, 'create') if can_action else can_write()
        return render_template('materials_erp_sales_detail.html', related_documents=related, products=products, error=error, new_keys=new_keys, currencies=currencies, currency_snapshot=decode(order['currency_json']), people=people, people_labels=people_labels(order), people_snapshots={kind:decode(order[kind + '_json']) for kind in ('department','employee')}, submitted=submitted_form, editor_lines=editor_lines, order=order, lines=lines, total=sum((line['gross_amount'] for line in lines), start=0), can_approve=permitted('approve'), can_reverse=permitted('reverse'), can_ship=destination_allowed('inventory'), can_produce=destination_allowed('production'), can_print=permitted('print'), can_write=permitted('create'), csrf_token=csrf_token()), (409 if error else 200)

    @app.route("/materials-erp/v2/sales/<int:order_id>/approval", methods=["POST"])
    def materials_erp_sales_approval(order_id):
        denied = guard()
        if denied is not None:
            return denied
        action = request.form.get("action")
        if action not in {"审核", "反审核"}:
            abort(400)
        check_csrf('approve' if action == '审核' else 'reverse')
        try:
            return_filters = filters_from(request.form)
        except ValueError as exc:
            return str(exc), 400
        try:
            set_order_approval(path(), order_id, approve=action == "审核", actor_id=current_user_id())
        except ValueError as exc:
            return str(exc), 409
        if request.form.get('return_detail') == '1':
            return redirect(url_for('materials_erp_sales_detail',order_id=order_id))
        return redirect(url_for("materials_erp_sales_v2", **return_filters))

    @app.post('/materials-erp/v2/sales/bulk')
    def materials_erp_sales_bulk():
        denied = guard()
        if denied is not None:
            return denied
        action = request.form.get('action')
        if action not in ('approve', 'reverse', 'delete'):
            abort(400)
        check_csrf('create' if action == 'delete' else action)
        # Validate the complete request before the first write. Each order keeps
        # its existing transaction, state/downstream guards and audit record.
        identifiers = request.form.getlist('order_id')
        if not 1 <= len(identifiers) <= 200:
            return {'error': '每次请选择 1 至 200 张订单'}, 400
        try:
            orders = [(int(value), int(request.form.get('revision_' + value, ''))) for value in identifiers]
            if any(identifier <= 0 or revision < 0 for identifier, revision in orders) or len({identifier for identifier, _ in orders}) != len(orders):
                raise ValueError()
        except (ValueError, TypeError):
            return {'error': '订单或版本信息无效，请刷新后重试'}, 400
        succeeded, failed = [], []
        for identifier, revision in orders:
            try:
                if action == 'delete':
                    set_draft_deleted(path(), identifier, deleted=True, expected_revision=revision, actor_id=current_user_id())
                else:
                    set_order_approval(path(), identifier, approve=action == 'approve', actor_id=current_user_id(), expected_revision=revision)
                succeeded.append(identifier)
            except ValueError as exc:
                failed.append({'id': identifier, 'error': str(exc)})
        return {'succeeded': succeeded, 'failed': failed}

    @app.get('/materials-erp/v2/sales/trash')
    def materials_erp_sales_trash():
        denied = guard()
        if denied is not None:
            return denied
        if not permitted('create'):
            abort(403)
        initialize(path())
        with connect(path()) as db:
            orders = db.execute('SELECT * FROM sales_orders_v2 WHERE deleted=1 ORDER BY updated_at DESC,id DESC').fetchall()
        return render_template('materials_erp_sales_trash.html',orders=orders,csrf_token=csrf_token())

    @app.post('/materials-erp/v2/sales/<int:order_id>/draft-state')
    def materials_erp_sales_draft_state(order_id):
        denied = guard()
        if denied is not None:
            return denied
        check_csrf()
        action = request.form.get('action')
        if action not in ('delete','restore'):
            abort(400)
        return_filters = None
        if request.form.get('return_list') == '1':
            try:
                return_filters = filters_from(request.form)
            except ValueError as exc:
                return str(exc), 400
        try:
            set_draft_deleted(path(),order_id,deleted=action=='delete',expected_revision=int(request.form.get('revision','')),actor_id=current_user_id())
        except (ValueError,TypeError) as exc:
            return str(exc),409
        if return_filters is not None:
            return redirect(url_for('materials_erp_sales_v2', **return_filters))
        return redirect(url_for('materials_erp_sales_trash') if action=='delete' else url_for('materials_erp_sales_detail',order_id=order_id))

    @app.route("/materials-erp/v2/sales/import", methods=["POST"])
    def materials_erp_sales_import_preview():
        denied = guard()
        if denied is not None:
            return denied
        check_csrf()
        upload = request.files.get("file")
        if not upload or not (upload.filename or "").lower().endswith(".xlsx"):
            return "请选择 XLSX 文件", 400
        data = upload.stream.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            return "文件不能超过 5 MB", 400
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(x.file_size for x in archive.infolist()) > 40 * 1024 * 1024:
                    return "文件解压后过大", 400
            parsed = parse_sales_workbook(io.BytesIO(data))
        except (ValueError, KeyError, zipfile.BadZipFile, OSError):
            return "文件格式或内容无效，请检查模板", 400
        if len(parsed["items"]) + len(parsed["errors"]) > 5000:
            return "单次最多导入 5000 行", 400
        initialize(path())
        token = secrets.token_urlsafe(24)
        with connect(path()) as db:
            db.execute("DELETE FROM sales_import_batches_v2 WHERE created_at<?", (int(time.time()) - 86400,))
            db.execute("INSERT INTO sales_import_batches_v2(token,actor_id,payload,created_at) VALUES(?,?,?,?)", (token, current_user_id(), json.dumps(parsed, ensure_ascii=False), int(time.time())))
        return redirect(url_for("materials_erp_sales_import_batch", token=token))

    @app.route("/materials-erp/v2/sales/import/<token>", methods=["GET", "POST"])
    def materials_erp_sales_import_batch(token):
        denied = guard()
        if denied is not None:
            return denied
        initialize(path())
        item = batch(token)
        if item is None:
            abort(404)
        if request.method == "POST":
            check_csrf()
            mode = request.form.get("mode", "")
            if mode not in {"新增", "覆盖新增"}:
                abort(400)
            with connect(path()) as db:
                db.execute("BEGIN IMMEDIATE")
                claimed = db.execute("UPDATE sales_import_batches_v2 SET state='processing' WHERE token=? AND actor_id=? AND state='preview'", (token, current_user_id())).rowcount
                if not claimed:
                    return "该批次已经提交，请刷新查看结果", 409
                result = import_orders(path(), json.loads(item["payload"]), mode=mode, actor_id=current_user_id(), connection=db)
                db.execute("UPDATE sales_import_batches_v2 SET state='done',result=? WHERE token=? AND actor_id=?", (json.dumps(result, ensure_ascii=False), token, current_user_id()))
            return redirect(url_for("materials_erp_sales_import_batch", token=token))
        parsed = json.loads(item["payload"])
        contracts = {}
        with connect(path()) as db:
            for line in parsed["items"]:
                key = line["order_no"]
                if key in contracts:
                    continue
                existing = db.execute("SELECT status FROM sales_orders_v2 WHERE order_no=?", (key,)).fetchone()
                contracts[key] = existing["status"] if existing else "新订单"
        return render_template("materials_erp_sales_import.html", token=token, batch=item, parsed=parsed, contracts=contracts, result=json.loads(item["result"]) if item["result"] else None, csrf_token=csrf_token())

    @app.route("/materials-erp/v2/sales/import/<token>/errors", methods=["GET"])
    def materials_erp_sales_import_errors(token):
        denied = guard()
        if denied is not None:
            return denied
        item = batch(token)
        if item is None:
            abort(404)
        result = json.loads(item["result"]) if item["result"] else {"failures": json.loads(item["payload"])["errors"]}
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["行号", "销售合同", "失败原因"])
        for error in result["failures"]:
            values = [str(error.get(k, "")) for k in ("row", "order_no", "reason")]
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in values])
        return Response("\ufeff" + output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=sales-import-errors.csv"})
