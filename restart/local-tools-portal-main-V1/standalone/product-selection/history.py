"""Successful business changes are recorded in the same transaction as the data."""
import json

REUSE_FIELDS = {'name_zh','name_en','category','capacity','dimensions','materials_zh','materials_en','description_zh','description_en','features_zh','features_en'}

def validate_sources(db, raw):
    if not isinstance(raw, list) or len(raw) > 30:
        raise ValueError('复用次数过多，请保存后继续编辑')
    sources=[]
    for item in raw:
        if not isinstance(item,dict) or item.get('kind') not in ('duplicate','apply'):
            raise ValueError('复用来源格式不正确')
        source_id=item.get('id')
        if not isinstance(source_id,str): raise ValueError('复用来源格式不正确')
        row=db.execute('SELECT * FROM products WHERE id=?',(source_id,)).fetchone()
        if not row or row['version'] != item.get('version'):
            raise ValueError('来源产品已变更，请重新打开产品并套用资料')
        fields=item.get('fields',[])
        if not isinstance(fields,list) or any(not isinstance(f,str) or f not in REUSE_FIELDS for f in fields):
            raise ValueError('复用字段不正确')
        source=json.loads(row['data'])
        sources.append(dict(kind=item['kind'],id=row['id'],version=row['version'],keycode=row['keycode'] or '',name=source.get('name_zh') or source.get('name_en') or '未命名产品',fields=fields))
    return sources

def append_event(db, *, entity, entity_id, action, actor, at, before, after, sources=None):
    changes={key:dict(before=(before or {}).get(key),after=after.get(key)) for key in sorted(set(before or {})|set(after)) if (before or {}).get(key)!=after.get(key)}
    db.execute('''INSERT INTO operation_history(entity,entity_id,action,actor_id,actor_name,at,before_json,after_json,changes_json,sources_json)
                  VALUES(?,?,?,?,?,?,?,?,?,?)''',
               (entity,str(entity_id),action,int(actor['id']),(str(actor['display_name'])+'（'+str(actor['username'])+'）' if actor['display_name'] else str(actor['username'])),at,
                json.dumps(before,ensure_ascii=False),json.dumps(after,ensure_ascii=False),json.dumps(changes,ensure_ascii=False),json.dumps(sources or [],ensure_ascii=False)))
