"""Permission-scoped Q8 synchronization receipts and changes needing review."""
import json
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from flask import abort, render_template, request, url_for


def register_q8_sync(app, *, db_path, require_access, current_user_id, can_action):
    @app.get('/materials-erp/v2/q8-sync')
    def materials_erp_q8_sync():
        denied = require_access('materials_erp', request.path)
        if denied is not None:
            return denied
        kind = request.args.get('kind', 'sales')
        if kind not in {'sales','purchase'}:
            abort(404)
        if current_user_id() is None or not can_action(kind,'view'):
            abort(403)
        try:
            page = max(1, min(100000, int(request.args.get('page','1'))))
        except ValueError:
            abort(400)
        query = request.args.get('q','').strip()[:160]
        issues=[];total=0;latest=None;linked=0
        path=Path(db_path())
        if path.is_file():
            with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
                db.row_factory=sqlite3.Row
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='erp_q8_runs'").fetchone():
                    r=db.execute('SELECT * FROM erp_q8_runs ORDER BY rowid DESC LIMIT 1').fetchone()
                    if r:
                        latest=dict(r);latest['summary']=json.loads(r['summary_json'])
                        latest['completed_at']=datetime.fromisoformat(r['completed_at']).replace(tzinfo=timezone.utc).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
                    linked=db.execute('SELECT COUNT(*) FROM erp_q8_links WHERE kind=?',(kind,)).fetchone()[0]
                    where='kind=? AND resolved=0';params=[kind]
                    if query:
                        where+=' AND instr(lower(order_no),lower(?))>0';params.append(query)
                    total=db.execute('SELECT COUNT(*) FROM erp_q8_issues WHERE '+where,params).fetchone()[0]
                    for r in db.execute('SELECT * FROM erp_q8_issues WHERE '+where+' ORDER BY updated_at DESC,order_no LIMIT 50 OFFSET ?',[*params,(page-1)*50]):
                        issue=dict(r)
                        source=json.loads(r['source_json']);header=source.get('header',{})
                        issue['source_date']=header.get('OrderDate','')
                        issue['party']=header.get('CustomerShortName' if kind=='sales' else 'SupplierShortName','')
                        issue['lines']=source.get('lines',[])
                        issue['erp_url']=url_for('materials_erp_sales_detail' if kind=='sales' else 'materials_erp_v2_purchase_detail',order_id=r['order_id']) if r['order_id'] else None
                        issues.append(issue)
        return render_template('materials_erp_q8_sync.html',active_module=kind,kind=kind,
                               latest=latest,linked=linked,issues=issues,total=total,page=page,query=query,
                               can_sales=can_action('sales','view'),can_purchase=can_action('purchase','view'))
