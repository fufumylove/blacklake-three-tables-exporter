"""Read-only document-grid projection: whole-document filtering and pagination."""
from collections import OrderedDict, defaultdict
from decimal import Decimal
from flask import request, url_for
from .amounts import gross_amount
from .purchase_contract import decode
from .document_people import inventory_people_fields, people_labels, TASK_PEOPLE_FIELDS
from .print_settings import read_print_settings


def column(key, label, merged=False, numeric=False, link=False):
    return dict(key=key, label=label, merged=merged, numeric=numeric, link=link)


def document_grid(db, kind):
    """Build display rows only; all mutations still use the existing guarded routes."""
    c = column
    categories = []
    if kind == 'purchase':
        title, module = '采购订单列表', 'purchase'
        columns = [c('date','单据日期',True), c('number','单据编号',True,link=True), c('supplier','供应商',True), c('status','审核状态',True), c('currency','币别',True), c('code','商品编码'), c('name','商品名称'), c('specification','规格型号'), c('unit','单位'), c('quantity','数量',numeric=True), c('tax_price','含税单价',numeric=True), c('tax_rate','税率 %',numeric=True), c('gross_amount','含税金额',numeric=True), c('delivery_on','交货日期'), c('notes','商品行备注')]
        rows = [dict(r) for r in db.execute("SELECT o.id,o.order_no AS number,o.supplier,o.currency,o.status,o.created_at,o.contract_json,p.code,p.name,p.unit,l.quantity,l.tax_price,l.tax_rate,l.snapshot_json FROM erp_purchase_orders_v2 o JOIN erp_purchase_lines_v2 l ON l.order_id=o.id JOIN erp_products_v2 p ON p.id=l.product_id WHERE o.status!='已删除' ORDER BY o.id DESC,l.id")]
        for r in rows:
            snapshot = decode(r.pop('snapshot_json'))
            r.update({k:snapshot.get(k,r.get(k,'')) for k in ('code','name','unit','specification','delivery_on','notes')})
            r['date'] = decode(r.pop('contract_json')).get('order_on') or r['created_at'][:10]
            r['gross_amount'] = gross_amount(r['quantity'],r['tax_price'])
            r['url'] = url_for('materials_erp_v2_purchase_detail',order_id=r['id'])
            r['approval_url'] = url_for('materials_erp_v2_purchase_approval',order_id=r['id'])
    elif kind == 'bom':
        title, module = 'BOM维护列表', 'production'
        columns = [c('number','成品编码',True,link=True),c('name','成品名称',True),c('version','版本号',True),c('status','审核状态',True),c('code','物料编码'),c('material_name','物料名称'),c('unit','单位'),c('usage','材料用量',numeric=True)]
        rows = [dict(r) for r in db.execute('SELECT b.id,b.product_id,p.code AS number,p.name,b.version,b.status,m.code,m.name AS material_name,m.unit,l.usage FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id JOIN erp_bom_lines_v2 l ON l.bom_id=b.id JOIN erp_products_v2 m ON m.id=l.material_id ORDER BY b.id DESC,l.id')]
        categories = [dict(r) for r in db.execute('SELECT DISTINCT p.id,p.code,p.name FROM erp_boms_v2 b JOIN erp_products_v2 p ON p.id=b.product_id ORDER BY p.code')]
        for r in rows:
            r['url'] = url_for('materials_erp_v2_bom_detail',bom_id=r['id'])
            r['approval_url'] = url_for('materials_erp_v2_production',view='bom')
            r['action_suffix'],r['id_field'] = 'BOM','bom_id'
    elif kind == 'task':
        title, module = '生产任务单列表', 'production'
        columns = [c('number','单据编号',True,link=True),c('warehouse_name','领料仓库',True),c('status','审核状态',True),c('delivery_on','交货日期'),c('code','商品编码'),c('name','商品名称'),c('version','BOM版本'),c('unit','单位'),c('quantity','生产数量',numeric=True),c('received','已入库数量',numeric=True),c('receipt_status','入库状态'),c('issue_status','领料状态'),c('order_no','销售合同')]
        columns[1:1] = [c(key,label,True) for key,label in TASK_PEOPLE_FIELDS]
        rows = [dict(r) for r in db.execute('SELECT t.id,t.task_no AS number,t.quantity,t.status,t.department_json,t.employee_json,p.code,p.name,p.unit,b.version,w.name AS warehouse_name,l.delivery_on,o.order_no FROM erp_production_tasks_v2 t JOIN erp_boms_v2 b ON b.id=t.bom_id JOIN erp_products_v2 p ON p.id=b.product_id JOIN erp_warehouses_v2 w ON w.id=t.warehouse_id JOIN sales_order_lines_v2 l ON l.id=t.sales_line_id JOIN sales_orders_v2 o ON o.id=l.order_id ORDER BY t.id DESC')]
        received = defaultdict(Decimal)
        for r in db.execute("SELECT d.task_id,l.quantity FROM erp_inventory_docs_v2 d JOIN erp_inventory_lines_v2 l ON l.doc_id=d.id WHERE d.kind='完工入库' AND d.status='已审核' AND l.retired=0"):
            received[r['task_id']] += Decimal(r['quantity'])
        reservations = defaultdict(list)
        for r in db.execute('SELECT task_id,required,issued FROM erp_reservations_v2'):
            reservations[r['task_id']].append((Decimal(r['required']),Decimal(r['issued'])))
        for r in rows:
            for (key,_),(_,value) in zip(TASK_PEOPLE_FIELDS, people_labels(r,fields=TASK_PEOPLE_FIELDS)):
                r[key] = value
            r['received'] = received[r['id']]
            r['receipt_status'] = '已入库' if r['received'] >= Decimal(r['quantity']) else '部分入库' if r['received'] else '未入库'
            req = reservations[r['id']]
            r['issue_status'] = '已领料' if req and all(i >= q for q,i in req) else '部分领料' if any(i for q,i in req) else '未领料'
            r['url'] = url_for('materials_erp_v2_task_detail',task_id=r['id'])
            r['approval_url'] = url_for('materials_erp_v2_production',view='tasks')
            r['action_suffix'],r['id_field'] = '任务','task_id'
    elif kind == '物料清点':
        title, module = '物料清点单列表', 'inventory'
        columns = [c('date','创建日期',True),c('number','单据编号',True,link=True),c('status','审核状态',True),c('code','商品编码'),c('name','商品名称'),c('warehouse_name','仓库'),c('location_name','仓位'),c('unit','单位'),c('snapshot','账面数量',numeric=True),c('counted','实盘数量',numeric=True),c('difference','盘盈 / 盘亏',numeric=True)]
        people_fields = inventory_people_fields(kind)
        columns[2:2] = [c(key, label, True) for key,label in people_fields]
        rows = [dict(r) for r in db.execute("""SELECT s.id,s.doc_no AS number,s.status,s.created_at,s.revision,s.department_json,s.employee_json,p.code,p.name,p.unit,l.snapshot,l.counted,w.name AS warehouse_name,loc.name AS location_name
            FROM erp_stocktakes_v2 s JOIN erp_stocktake_lines_v2 l ON l.stocktake_id=s.id
            JOIN erp_products_v2 p ON p.id=l.product_id JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id
            JOIN erp_locations_v2 loc ON loc.id=l.location_id WHERE (s.status='已删除')=? ORDER BY s.id DESC,l.id""", (request.args.get('trash')=='1',))]
        for r in rows:
            r['date'] = r['created_at'][:10]
            for (key, _), (_, value) in zip(people_fields, people_labels(r, fields=people_fields)):
                r[key] = value
            r['difference'] = Decimal(r['counted']) - Decimal(r['snapshot'])
            r['url'] = url_for('materials_erp_v2_stocktake_detail',identifier=r['id'])
            r['approval_url'] = url_for('materials_erp_v2_inventory_approval',kind='stocktake',doc_id=r['id'])
    else:
        title = ('产品入库' if kind == '完工入库' else kind) + '单列表'
        module = 'sales' if kind == '销售出库' else 'purchase' if kind == '采购入库' else 'production' if kind in ('生产领料','完工入库') else 'inventory'
        columns = [c('date','创建日期',True),c('number','单据编号',True,link=True),c('kind','业务类型',True),c('status','审核状态',True),c('code','商品编码'),c('name','商品名称'),c('warehouse_name','仓库'),c('location_name','仓位'),c('unit','单位'),c('quantity','数量',numeric=True),c('source_no','源单单号')]
        people_fields = inventory_people_fields(kind)
        columns[3:3] = [c(key, label, True) for key,label in people_fields]
        rows = [dict(r) for r in db.execute("""SELECT d.id,d.doc_no AS number,d.kind,d.status,d.created_at,d.revision,d.department_json,d.employee_json,p.code,p.name,p.unit,l.quantity,w.name AS warehouse_name,loc.name AS location_name,COALESCE(po.order_no,so.order_no,t.task_no,'') AS source_no
        FROM erp_inventory_docs_v2 d JOIN erp_inventory_lines_v2 l ON l.doc_id=d.id JOIN erp_products_v2 p ON p.id=l.product_id JOIN erp_warehouses_v2 w ON w.id=l.warehouse_id JOIN erp_locations_v2 loc ON loc.id=l.location_id
        LEFT JOIN erp_purchase_lines_v2 pl ON pl.id=l.purchase_line_id LEFT JOIN erp_purchase_orders_v2 po ON po.id=pl.order_id LEFT JOIN sales_order_lines_v2 sl ON sl.id=l.sales_line_id LEFT JOIN sales_orders_v2 so ON so.id=sl.order_id LEFT JOIN erp_production_tasks_v2 t ON t.id=d.task_id
        WHERE l.retired=0 AND d.kind=? AND (d.status='已删除')=? AND d.id NOT IN (SELECT doc_id FROM erp_stocktake_docs_v2) ORDER BY d.id DESC,l.id""",(kind,request.args.get('trash')=='1'))]
        for r in rows:
            r['date'] = r['created_at'][:10]
            for (key, _), (_, value) in zip(people_fields, people_labels(r, fields=people_fields)):
                r[key] = value
            r['url'] = url_for('materials_erp_v2_inventory_detail',doc_id=r['id'])
            r['approval_url'] = url_for('materials_erp_v2_inventory_approval',kind='inventory',doc_id=r['id'])
    for r in rows:
        r['display_numbers'] = {c['key']: format(Decimal(str(r.get(c['key']) or 0)), ',f') for c in columns if c['numeric']}
        r['print_url'] = url_for('materials_erp_v2_print',kind='stocktake' if kind == '物料清点' else kind if kind in ('purchase','bom','task') else 'inventory',identifier=r['id'])
    groups = OrderedDict()
    for r in rows:
        groups.setdefault(r['id'],[]).append(r)
    q = request.args.get('q','').strip()[:160]
    status = request.args.get('status',request.args.get('task_status',''))
    start,end = request.args.get('date_from',''),request.args.get('date_to','')
    category = request.args.get('category','')
    matched = []
    for items in groups.values():
        r = items[0]
        if status and r['status'] != status: continue
        if not status and r['status']=='已删除' and request.args.get('trash')!='1': continue
        if category and str(r.get('product_id','')) != category: continue
        if q and not any(q.casefold() in str(item.get(c['key'],'')).casefold() for item in items for c in columns): continue
        if start and r.get('date',r.get('delivery_on','')) < start: continue
        if end and r.get('date',r.get('delivery_on','')) > end: continue
        matched.append(items)
    try: size = int(request.args.get('page_size',50))
    except ValueError: size = 50
    size = size if size in (50,100,200) else 50
    pages = max(1,(len(matched)+size-1)//size)
    try: page = max(1,min(pages,int(request.args.get('page',1))))
    except ValueError: page = 1
    def link(**changes):
        args = request.args.to_dict()
        if module == 'inventory':
            args['kind'] = kind
        args.update(changes)
        return url_for(request.endpoint,**args)
    totals = defaultdict(Decimal)
    for items in matched:
        for r in items:
            if 'quantity' in r: totals[('数量',r.get('unit',''))] += Decimal(r['quantity'])
            if 'gross_amount' in r: totals[('含税金额',r.get('currency',''))] += Decimal(r['gross_amount'])
            if kind == '物料清点':
                for key,label in [('snapshot','账面数量'),('counted','实盘数量'),('difference','盘盈 / 盘亏')]:
                    totals[(label,r['unit'])] += Decimal(r[key])
    for cat in categories: cat['url'] = link(category=cat['id'],page=1)
    return dict(title=title,module=module,kind=kind,columns=columns,groups=matched[(page-1)*size:page*size],
                q=q,status=status,date_from=start,date_to=end,category=category,categories=categories,all_category_url=link(category='',page=1),
                page=page,pages=pages,page_size=size,order_count=len(matched),line_count=sum(map(len,matched)),offset=sum(map(len,matched[:(page-1)*size])),
                totals=[dict(label=k[0],unit=k[1],value=v) for k,v in totals.items()],company=read_print_settings(db)['company_name'],
                first=link(page=1),previous=link(page=max(1,page-1)),next=link(page=min(pages,page+1)),last=link(page=pages),refresh=link(),reset=link(q='',status='',task_status='',date_from='',date_to='',page=1))
