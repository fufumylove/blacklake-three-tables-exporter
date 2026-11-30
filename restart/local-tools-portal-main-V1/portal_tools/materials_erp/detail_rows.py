"""Bounded, stable form keys for rows added while editing an order."""
import re


def new_row_keys(form, fields, *, limit):
    keys = []
    seen = set()
    for name in form:
        field, separator, key = name.partition(':')
        if not separator or field not in fields or not key.startswith('new'):
            continue
        if not re.fullmatch(r'new[1-9][0-9]{0,5}', key):
            raise ValueError('新增明细行标识无效，请重新打开订单后录入')
        if len(form.getlist(name)) != 1:
            raise ValueError('新增明细字段重复，请重新打开订单后录入')
        if key not in seen:
            keys.append(key)
            seen.add(key)
        if len(keys) > limit:
            raise ValueError(f'新增明细不能超过 {limit} 行')
    return keys


def row_has_values(form, key, fields, *, defaults):
    return any(form.get(f'{field}:{key}', '').strip() not in ('', defaults.get(field, ''))
               for field in fields)
