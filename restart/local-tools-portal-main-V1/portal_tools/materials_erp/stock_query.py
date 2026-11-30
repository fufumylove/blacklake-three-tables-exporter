"""Warehouse stock projection using exact ledger quantities in one read snapshot."""
from collections import defaultdict
from decimal import Decimal

from flask import request, url_for


def stock_grid(db):
    actual, reserved = defaultdict(Decimal), defaultdict(Decimal)
    for row in db.execute('SELECT product_id,warehouse_id,delta FROM erp_stock_movements_v2'):
        actual[(row['product_id'], row['warehouse_id'])] += Decimal(row['delta'])
    for row in db.execute("SELECT r.material_id,r.warehouse_id,r.required,r.issued FROM erp_reservations_v2 r JOIN erp_production_tasks_v2 t ON t.id=r.task_id WHERE t.status='已审核'"):
        reserved[(row['material_id'], row['warehouse_id'])] += Decimal(row['required']) - Decimal(row['issued'])
    products = {r['id']:dict(r) for r in db.execute('SELECT id,code,name,unit FROM erp_products_v2')}
    warehouses = {r['id']:dict(r) for r in db.execute('SELECT id,code,name FROM erp_warehouses_v2 ORDER BY code,id')}
    q = request.args.get('q','').strip()[:160]
    warehouse = request.args.get('warehouse','')
    state = request.args.get('stock_state','')
    if state not in ('','available','shortage','zero'):
        raise ValueError('库存状态无效')
    if warehouse and warehouse not in {str(k) for k in warehouses}:
        raise ValueError('请选择有效仓库')
    rows = []
    for key in actual.keys() | reserved.keys():
        product, store = products[key[0]], warehouses[key[1]]
        row = dict(product=product, warehouse=store, actual=actual[key], reserved=reserved[key], available=actual[key]-reserved[key])
        if warehouse and str(key[1]) != warehouse:
            continue
        if q and not any(q.casefold() in product[k].casefold() for k in ('code','name')):
            continue
        if ((state == 'available' and row['available'] <= 0)
                or (state == 'shortage' and row['available'] >= 0)
                or (state == 'zero' and any(row[k] for k in ('actual','reserved')))):
            continue
        rows.append(row)
    rows.sort(key=lambda r:(r['product']['code'],r['product']['id'],r['warehouse']['code'],r['warehouse']['id']))
    try: size = int(request.args.get('page_size',50))
    except ValueError: size = 50
    size = size if size in (50,100,200) else 50
    pages = max(1,(len(rows)+size-1)//size)
    try: page = max(1,min(pages,int(request.args.get('page',1))))
    except ValueError: page = 1
    totals = defaultdict(lambda:dict(actual=Decimal(0),reserved=Decimal(0),available=Decimal(0)))
    for row in rows:
        for key in ('actual','reserved','available'):
            totals[row['product']['unit']][key] += row[key]
    def link(**changes):
        args = request.args.to_dict(); args.update(changes)
        return url_for('materials_erp_v2_inventory',**args)
    return dict(rows=rows[(page-1)*size:page*size],count=len(rows),q=q,warehouse=warehouse,state=state,
                warehouses=list(warehouses.values()),totals=totals,page=page,pages=pages,size=size,offset=(page-1)*size,
                previous=link(page=max(1,page-1)),next=link(page=min(pages,page+1)),refresh=link(),
                reset=link(q='',warehouse='',stock_state='',page=1))
