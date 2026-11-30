"""Read a consistent, allowlisted order snapshot from the local Q8 replica."""
import json
import subprocess
from decimal import Decimal

FIELDS = {
    'salesorders': 'rid SalesOrderNo OrderDate SalesOrderStatus CustomerNo CustomerShortName CustomerContractNo DeliveryDate Currency Remark',
    'salesordersline': 'rid pid sort_id ItemNo CHNItemName ENGItemName OrderQty Unit SalesPrice DeliveryDate',
    'purchaseorders': 'rid PurchaseOrderNo OrderDate PurchaseOrderStatus SupplierNo SupplierShortName PurchaseCurrency Remark',
    'purchaseordersline': 'rid pid sort_id ItemNo CHNItemName ENGItemName OrderQty Unit PurchasePrice DeliveryDate CHNSpecification',
}


def read_orders(client='/usr/local/bin/q8-readonly'):
    statements = ['SET TRANSACTION ISOLATION LEVEL REPEATABLE READ', 'START TRANSACTION WITH CONSISTENT SNAPSHOT']
    for table, names in FIELDS.items():
        pairs = ','.join("'%s',`%s`" % (name, name) for name in names.split())
        statements.append("SELECT JSON_OBJECT('table','%s','row',JSON_OBJECT(%s)) FROM `%s`" % (table, pairs, table))
    statements.append('COMMIT')
    result = subprocess.run([client, '--batch', '--raw', '--skip-column-names'],
                            input=';\n'.join(statements)+';\n', text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
    if result.returncode:
        raise RuntimeError('畅想数据库暂时无法读取，本次未更新 ERP')
    data = {key: [] for key in FIELDS}
    for line in result.stdout.splitlines():
        item = json.loads(line, parse_float=Decimal)
        data[item['table']].append(item['row'])
    return data
