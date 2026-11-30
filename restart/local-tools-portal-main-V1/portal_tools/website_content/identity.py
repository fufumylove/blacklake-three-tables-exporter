"""Verified catalogue aliases. Shared codes alone do not establish identity."""
import copy
import json

# Same item number AND verified matching name/colour. Multi-colour bag codes and
# the differently described 43751068 records are deliberately not merged.
ALIASES = {
    'photo-mini-green': 'mini-bottle',
    'photo-mini-lilac': 'mini-rose',
    'photo-mini-butter': 'mini-butter',
    'photo-wide-bottle-cherry': 'cherry-flask',
    'photo-kids-bottle-unicorn': 'web-144410957',
    'photo-kids-bottle-dinosaur': 'web-146579481',
    'web-43808915': 'studio-lemon-snack-box',
    'web-43710508': 'photo-mini-cocoa',
    'web-43806829': 'photo-colour-bottle-peach',
    'web-43808472': 'photo-wide-bottle-steel-brown',
}
FIELDS = ('name', 'intro', 'capacity', 'dimensions', 'colourPrint', 'materials', 'features', 'image', 'images', 'imageCaptions')
GROUPS = {canonical: [canonical, *[alias for alias, target in ALIASES.items() if target == canonical]]
          for canonical in dict.fromkeys(ALIASES.values())}


def canonical(key):
    return ALIASES.get(key, key)


def normalize_slots(body):
    for slot in body['slots'].values():
        slot['variants'] = list(dict.fromkeys(canonical(key) for key in slot['variants']))
        slot['defaultVariant'] = canonical(slot['defaultVariant'])


def historical_body(body, seed, history):
    """Merge initial galleries; for each field preserve the last explicit edit."""
    result = copy.deepcopy(body)
    for target, ids in GROUPS.items():
        if not all(key in result['products'] for key in ids):
            continue
        for field in FIELDS:
            value = copy.deepcopy(seed['products'][target][field])
            if field == 'images':
                value = list(dict.fromkeys(image for key in ids for image in seed['products'][key]['images']))
            previous = {key: seed['products'][key][field] for key in ids}
            for revision in history:
                changes = [revision['products'][key][field] for key in ids
                           if revision['products'][key][field] != previous[key]]
                unique = {json.dumps(item, sort_keys=True, ensure_ascii=False): item for item in changes}
                if len(unique) > 1:
                    raise ValueError(f'同一版本中的重复产品 {target} 的 {field} 存在不同修改，需要先核对。')
                if changes:
                    value = changes[0]
                previous = {key: revision['products'][key][field] for key in ids}
            for key in ids:
                result['products'][key][field] = copy.deepcopy(value)
    normalize_slots(result)
    return result


def synchronize(body, current, base=None):
    """Accept an edit through any legacy ID, but reject conflicting alias edits."""
    result = copy.deepcopy(body)
    base = base or current
    for target, ids in GROUPS.items():
        if not all(key in result['products'] for key in ids):
            continue
        for field in FIELDS:
            changes = [body['products'][key][field] for key in ids
                       if body['products'][key][field] != current['products'][key][field]]
            unique = {json.dumps(item, sort_keys=True, ensure_ascii=False): item for item in changes}
            if len(unique) > 1:
                raise ValueError(f'同一产品 {target} 的 {field} 有冲突修改，请刷新后从统一产品入口编辑。')
            value = changes[0] if changes else base['products'][target][field]
            for key in ids:
                result['products'][key][field] = copy.deepcopy(value)
    normalize_slots(result)
    return result


def contexts(context):
    if context.get('kind') != 'products':
        return [context]
    target = canonical(context['key'])
    return [context | {'key': key} for key in GROUPS.get(target, [target])]
