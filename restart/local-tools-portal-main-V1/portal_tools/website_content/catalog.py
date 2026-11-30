"""Product-family membership shared by the preview catalogue and the editor."""
import json
from pathlib import Path

from .identity import canonical

CATALOG = json.loads(Path(__file__).with_name('catalog.json').read_text())
FAMILIES = CATALOG['families']
PLACEMENTS = dict(CATALOG['placements'])
for family in FAMILIES:
    for key in family.get('slots', []):
        PLACEMENTS[key] = family['ids']


def repair_placements(body, seed):
    """Replace the old stock suggestions. Keep explicit designer selections."""
    for key in ('photo-quilted-bag-rose', 'photo-quilted-bag-teal'):
        product = body['products'][key]
        if product['images'] == seed['products'][key]['images']:
            product['images'] = [seed['products'][key]['image']]
    product = body['products']['web-7225273']
    original = seed['products']['web-7225273']
    # The selection sheet labels a floral bottle but supplies a plain steel photograph.
    if product['image'] == original['image'] and body['assets'].get(product['image']) == product['image']:
        product['image'] = ''
    if product['images'] == original['images']:
        product['images'] = []
    slim_box = 'studio-slim-steel-box-blue'
    gallery = body['products'][slim_box]['images']
    if gallery == seed['products'][slim_box]['images']:
        # The old second photograph shows the brown lid instead of the blue/mint lid.
        body['products'][slim_box]['images'] = gallery[:1]
    for key, slot in body['slots'].items():
        original = seed['slots'][key]
        old = list(dict.fromkeys(map(canonical, original['variants'])))
        linked = list(dict.fromkeys(map(canonical, slot['variants'])))
        default = canonical(slot['defaultVariant'])
        if linked == old:
            linked = PLACEMENTS.get(key, linked)
        elif len(linked) > 4:
            linked = [default, *(i for i in linked if i != default)][:4]
        slot['variants'] = list(linked)
        slot['defaultVariant'] = default if default in linked else linked[0]
    return body


def family_gallery(body, family):
    """Old snapshots keep detail photos on each member. Preserve their order and captions."""
    saved = body.get('familyGalleries', {}).get(family['key'])
    if saved is not None:
        return saved
    members = [body['products'][key] for key in family['variants'] if key in body['products']]
    covers = {product['image'] for product in members}
    captions_by_image = {}
    for product in members:
        for pos, image in enumerate(product['images'], 1):
            if not image or image in covers:
                continue
            caption = captions_by_image.setdefault(image, {'zh': '', 'en': ''})
            for lang, text in product.get('imageCaptions', {}).get(str(pos), {}).items():
                if not caption[lang]:
                    caption[lang] = text
    return {'images': list(captions_by_image), 'imageCaptions': {
        str(pos): caption for pos, caption in enumerate(captions_by_image.values(), 1) if any(caption.values())}}


def catalog_families(body, *, galleries=False):
    result = []
    for family in FAMILIES:
        slots = family.get('slots', [])
        ids = body['slots'][slots[0]]['variants'] if slots else family['ids']
        assigned = set(ids) if slots else body['products']
        ids = iter(i for i in ids if not i.startswith('catalog-'))
        positions = []
        for n in range(1, 5):
            key = f"catalog-{family['key']}-v{n}"
            positions.append(key if key in assigned else next(ids, None))
        entry = dict(key=family['key'], categories=family['categories'], variants=positions, slots=slots)
        if galleries:
            entry['gallery'] = family_gallery(body, entry)
        result.append(entry)
    return result


def synchronize_placements(body, previous):
    for family, old in zip(FAMILIES, catalog_families(previous)):
        slots = family.get('slots', [])
        added = []
        for position, occupant in enumerate(old['variants'], 1):
            key = f"catalog-{family['key']}-v{position}"
            if key in body['products'] and key not in previous['products']:
                if occupant:
                    raise ValueError('此款位已有产品，请刷新后选择空位。')
                added.append((position, key))
        if not slots:
            continue
        edits = {tuple(body['slots'][key]['variants']) for key in slots
                 if body['slots'][key]['variants'] != previous['slots'][key]['variants']}
        if len(edits) > 1:
            raise ValueError('同一系列的多个展示位置有不同配色修改，请核对。')
        if not edits and not added:
            continue
        ids = list(edits.pop()) if edits else list(body['slots'][slots[0]]['variants'])
        for position, key in added:
            if key not in ids:
                if len(ids) >= 4:
                    raise ValueError('此系列的四个款位已满。')
                ids.insert(position - 1, key)
        for key in slots:
            slot = body['slots'][key]
            slot['variants'] = ids.copy()
            if slot['defaultVariant'] not in ids:
                slot['defaultVariant'] = ids[0]
    seen = set()
    for family in catalog_families(body):
        for product in filter(None, family['variants']):
            if product in seen:
                raise ValueError('此款已关联其他产品库系列。')
            seen.add(product)
