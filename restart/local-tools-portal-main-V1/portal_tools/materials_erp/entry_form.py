"""Preserve submitted entry rows without zipping away incomplete fields."""


def entry_rows(form, fields, *, limit, initial):
    if form is None:
        return [{} for _ in range(initial)]
    columns = {key: form.getlist(key) for key in fields}
    size = max((len(values) for values in columns.values()), default=0)
    if size > limit:
        raise ValueError(f'明细最多支持 {limit} 行，请减少行数后重新提交')
    return [{key: values[index] if index < len(values) else ''
             for key, values in columns.items()} for index in range(max(size, 1))]
