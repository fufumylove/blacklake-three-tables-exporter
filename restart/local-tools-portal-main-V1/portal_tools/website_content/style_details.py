"""Default product details taken from the bilingual preview catalogue."""
import copy
import json
from pathlib import Path

from .catalog import FAMILIES, catalog_families

_seed = json.loads(Path(__file__).with_name('seed.json').read_text())
SEED_PRODUCTS = _seed['products']
STRAW_CUP = 'web-43336265'
STRAW_CUP_FEATURES = {key: _seed['features'][key] for key in SEED_PRODUCTS[STRAW_CUP]['features']}
DEFAULTS = json.loads(Path(__file__).with_name('style_defaults.json').read_text())
EVERYDAY = 'catalog-everyday-use'
EVERYDAY_COPY = {'zh': '为日常饮水、带餐与出行增添色彩。', 'en': 'A little colour for everyday drinks, meals and outings.'}
EVERYDAY_FEATURE = {'icon': 'sun', 'label': {'zh': '日常使用', 'en': 'Everyday Use'}, 'copy': EVERYDAY_COPY}


def empty_pair():
    return {'zh': '', 'en': ''}


def original_features(key, product):
    original = SEED_PRODUCTS.get(key)
    if not original or original['features'] or original['intro'] != product['intro']:
        return []
    if original['intro'] == EVERYDAY_COPY:
        return [EVERYDAY]
    if 'three-compartment silicone bento' in original['intro']['en'].lower():
        return ['silicone-lunchbox-feature-0']
    return []


def update_straw_cup_draft(body):
    """Fill the original feature selections from Web selection sheet row 36."""
    if STRAW_CUP_FEATURES.keys() <= body['features'].keys():
        return False
    body['features'].update(copy.deepcopy(STRAW_CUP_FEATURES))
    for key in (STRAW_CUP, 'web-43336241', 'web-43331666', 'catalog-web-43336265-v4'):
        product = body['products'].get(key)
        if product is None:
            continue
        previous = [STRAW_CUP + '-feature-0'] if key in (STRAW_CUP, 'catalog-web-43336265-v4') else [EVERYDAY]
        if product['features'] == previous or (
                previous == [EVERYDAY] and not product['features'] and 'colourPrint' not in product):
            product['features'] = list(STRAW_CUP_FEATURES)
    return True


def decode_body(raw):
    """Supply fields absent from older snapshots without rewriting stored history."""
    body = json.loads(raw)
    body.setdefault('familyGalleries', {})
    body['features'].setdefault(EVERYDAY, copy.deepcopy(EVERYDAY_FEATURE))
    # Restored revisions keep their selected features and can use the current editor.
    for key, value in STRAW_CUP_FEATURES.items():
        body['features'].setdefault(key, value)
    legacy_styles = []
    for key, product in body['products'].items():
        if key.startswith('catalog-') and 'colourPrint' not in product:
            legacy_styles.append(key)
        product.setdefault('imageCaptions', {})
        defaults = DEFAULTS.get(key, {})
        if 'colourPrint' not in product:
            if not product['features']:
                product['features'] = original_features(key, product)
            product['colourPrint'] = copy.deepcopy(defaults.get('colourPrint', empty_pair()))
        if 'materials' not in product:
            product['materials'] = copy.deepcopy(defaults.get('materials', []))
    for key in legacy_styles:
        product = body['products'][key]
        template = new_style(key, body)
        for field in ('name', 'intro'):
            for lang, value in template[field].items():
                if not product[field][lang].strip():
                    product[field][lang] = value
        if not product['features']:
            product['features'] = template['features']
        if not product['materials']:
            product['materials'] = template['materials']
    return body


def new_style(key, body, members=None):
    family = key[len('catalog-'):key.rindex('-v')]
    if members is None:
        members = next((entry['variants'] for entry in catalog_families(body) if entry['key'] == family), None)
    if members is None:
        members = next((slot['variants'] for slot in body['slots'].values() if slot['sourceId'] == family), [])
    default_id = next((entry['ids'][0] for entry in FAMILIES if entry['key'] == family), family)
    source_id = next((member for member in members if member and not member.startswith('catalog-')), default_id)

    source = body['products'][source_id]
    original = SEED_PRODUCTS.get(source_id, {})
    name = source['name'].copy()
    for lang in name:
        if name[lang] == original.get('name', {}).get(lang):
            name[lang] = DEFAULTS.get(source_id, {}).get('name', name)[lang]
    features = list(source['features'])
    intro = source['intro'].copy()
    # The three original bento descriptions name a specific colourway.
    if original_features(source_id, source) == ['silicone-lunchbox-feature-0']:
        intro = body['features'][features[0]]['copy'].copy()
    siblings = [body['products'][member] for member in members if member in body['products'] and member != key]

    def common(field, empty):
        return copy.deepcopy(source[field]) if all(item[field] == source[field] for item in siblings) else empty

    return {'number': '', 'image': '', 'images': [], 'imageCaptions': {}, 'name': name, 'intro': intro,
            'features': features, 'capacity': common('capacity', empty_pair()), 'dimensions': common('dimensions', empty_pair()),
            'colourPrint': empty_pair(), 'materials': common('materials', [])}
