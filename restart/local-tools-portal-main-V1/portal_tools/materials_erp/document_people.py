"""Explicit document department/employee identities and historical labels."""
import json

from .purchase_contract import decode


def _table(table):
    if table not in {'sales_orders_v2', 'erp_purchase_orders_v2', 'erp_inventory_docs_v2', 'erp_stocktakes_v2', 'erp_production_tasks_v2'}:
        raise ValueError('不支持的业务单据')
    return table


def initialize_schema(db, *, table='sales_orders_v2'):
    table = _table(table)
    from .master_fields import initialize_schema as initialize_master_fields
    initialize_master_fields(db)
    columns = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
    for kind in ('department', 'employee'):
        if kind + '_id' not in columns:
            db.execute(f'ALTER TABLE {table} ADD COLUMN {kind}_id INTEGER REFERENCES erp_basic_records_v2(id)')
        if kind + '_json' not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {kind}_json TEXT NOT NULL DEFAULT '{{}}'")


def people_choices(db):
    return {kind + 's': [dict(row) for row in db.execute(
        'SELECT id,code,name,department_id FROM erp_basic_records_v2 WHERE kind=? AND active=1 ORDER BY code,id', (kind,))]
        for kind in ('department', 'employee')}


TASK_PEOPLE_FIELDS = (('department', '生产部门'), ('employee', '生产负责人'))


DEFAULT_FIELDS = (('department', '业务部门'), ('employee', '业务员'))


def inventory_people_fields(kind):
    labels = {'物料清点': ('盘点部门', '盘点人'), '生产领料': ('领料部门', '领料人'), '完工入库': ('交货部门', '交货人')}
    department, employee = labels.get(kind, ('业务部门', '经办人'))
    return (('department', department), ('employee', employee))


def resolve_people(db, values, *, current=None, fields=DEFAULT_FIELDS):
    current = dict(current or {})
    result = {}
    snapshots = {}
    for kind, label in fields:
        key = kind + '_id'
        raw = values.get(key, current.get(key))
        if raw in (None, ''):
            identifier, snapshot = None, {}
        else:
            raw = str(raw)
            if len(raw) > 18 or not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
                raise ValueError(f'{label}无效，请重新选择')
            identifier = int(raw)
            if identifier == current.get(key):
                snapshot = decode(current.get(kind + '_json'))
            else:
                row = db.execute('SELECT id,code,name,department_id FROM erp_basic_records_v2 WHERE id=? AND kind=? AND active=1', (identifier, kind)).fetchone()
                if not row:
                    raise ValueError(f'{label}不存在或已停用，请重新选择')
                snapshot = dict(row)
        result[key] = identifier
        result[kind + '_json'] = json.dumps(snapshot, ensure_ascii=False)
        snapshots[kind] = snapshot
    assigned_department = snapshots['employee'].get('department_id')
    if assigned_department and assigned_department != result['department_id']:
        labels = dict(fields)
        raise ValueError(f"{labels['employee']}不属于所选{labels['department']}，请重新选择部门或人员")
    return result


def people_labels(doc, *, fields=DEFAULT_FIELDS):
    doc = dict(doc)
    result = []
    for kind, label in fields:
        snapshot = decode(doc.get(kind + '_json'))
        result.append((label, ' · '.join(filter(None, (snapshot.get('code'), snapshot.get('name'))))))
    return result


def save_people(db, order_id, people, *, table='sales_orders_v2'):
    table = _table(table)
    db.execute(f'UPDATE {table} SET department_id=:department_id,department_json=:department_json,employee_id=:employee_id,employee_json=:employee_json WHERE id=:id', dict(people, id=order_id))
