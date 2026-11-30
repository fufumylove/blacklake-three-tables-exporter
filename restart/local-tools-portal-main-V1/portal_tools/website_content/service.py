"""Validate the public content contract against an immutable catalogue."""
import re

from .catalog import FAMILIES
from auth_store import is_guest_account, is_user_expired


def authorized(actor):
    return bool(actor and actor.get('is_active', True) and not is_guest_account(actor)
                and not is_user_expired(actor)
                and (actor.get('role') == 'admin' or actor.get('department_id') == 'design'))


def image_path(value, assets):
    if value in assets:
        return True
    return bool(isinstance(value, str) and re.fullmatch(r'/tools/website-content/public/images/[a-f0-9]{64}\.(png|jpg|webp)', value))


def catalog_variant(key, seed):
    """A reserved product belongs to a known family and one of four positions."""
    match = re.fullmatch(r'catalog-(.+)-v[1-4]', key) if isinstance(key, str) else None
    return bool(match and (match[1] in seed['products'] or any(
        slot['group'] == 'bestsellers' and slot['sourceId'] == match[1] for slot in seed['slots'].values())))


def blank_variant():
    return {field: {'zh': '', 'en': ''} for field in ('name', 'intro', 'capacity', 'dimensions', 'colourPrint')} | {
        'number': '', 'image': '', 'images': [], 'features': [], 'materials': []}


def validate(body, seed, image_exists):
    if not isinstance(body, dict) or set(body) - {'familyGalleries'} != set(seed) - {'familyGalleries'} or body['buildId'] != seed['buildId']:
        raise ValueError('官网资料版本不匹配。')
    assets = seed['assets']
    def image(value):
        if not image_path(value, assets) or (value not in assets and not image_exists(value.rsplit('/', 1)[1])):
            raise ValueError('图片必须来自官网资源库或已上传图片。')
    def pair(value):
        if not isinstance(value, dict) or set(value) != {'zh', 'en'}:
            raise ValueError('请填写中英文内容。')
        for text in value.values():
            if not isinstance(text, str) or len(text) > 10000:
                raise ValueError('文字格式无效或超过长度限制。')
    if not set(seed['products']).issubset(body['products']) or set(body['slots']) != set(seed['slots']):
        raise ValueError('产品与位置标识必须对应当前官网。')
    if body['assetUsage'] != seed['assetUsage'] or body['features'] != seed['features'] or set(body['assets']) != set(assets):
        raise ValueError('资源目录不匹配。')
    galleries = body.get('familyGalleries', {})
    if not isinstance(galleries, dict) or not galleries.keys() <= {family['key'] for family in FAMILIES}:
        raise ValueError('系列图库不存在。')
    for gallery in galleries.values():
        if not isinstance(gallery, dict) or set(gallery) != {'images', 'imageCaptions'}:
            raise ValueError('请核对系列图库。')
        images = gallery['images']
        if not isinstance(images, list) or len(images) > 30 or len(set(images)) != len(images):
            raise ValueError('系列图库最多可放 30 张不同的详情图。')
        for value in images:
            image(value)
        captions = gallery['imageCaptions']
        if not isinstance(captions, dict) or not captions.keys() <= {str(i + 1) for i in range(len(images))}:
            raise ValueError('图片说明必须对应系列图库中的图片。')
        for caption in captions.values():
            pair(caption)
    for key, product in body['products'].items():
        original = seed['products'].get(key)
        if original is None and not catalog_variant(key, seed):
            raise ValueError('款式位置不存在。')
        if set(product) - {'imageCaptions'} != set(original or blank_variant()) - {'imageCaptions'}:
            raise ValueError('产品字段不匹配。')
        if original is not None and product['number'] != original['number']:
            raise ValueError('产品编号由官网资料绑定。')
        for field in ('name', 'intro', 'capacity', 'dimensions', 'colourPrint'):
            pair(product[field])
        if not isinstance(product['materials'], list) or len(product['materials']) > 30:
            raise ValueError('最多可填写 30 项材质。')
        for part in product['materials']:
            if not isinstance(part, dict) or set(part) != {'label', 'value'}:
                raise ValueError('材质格式无效。')
            pair(part['label'])
            pair(part['value'])
        if original is None:
            if not all(value.strip() for value in product['name'].values()) or not product['image']:
                raise ValueError('请确认新款式的中英文名称并上传展示图。')
            if not isinstance(product['number'], str) or len(product['number']) > 160:
                raise ValueError('款式货号格式无效。')
        if not isinstance(product['features'], list) or len(product['features']) > 50 or any(f not in seed['features'] for f in product['features']):
            raise ValueError('请选择有效的 description 标签。')
        required_photos = 1 if original and key != 'web-7225273' else 0
        if not isinstance(product['images'], list) or not required_photos <= len(product['images']) <= 30:
            raise ValueError('请核对详情图库数量，最多可放 30 张图片。')
        if product['image'] or key != 'web-7225273':
            image(product['image'])
        captions = product.get('imageCaptions', {})
        positions = {'cover', *(str(i + 1) for i in range(len(product['images'])))}
        if not isinstance(captions, dict) or not captions.keys() <= positions:
            raise ValueError('图片说明必须对应当前图库中的图片。')
        for caption in captions.values():
            pair(caption)
        for value in product['images']:
            image(value)
    for key, slot in body['slots'].items():
        original = seed['slots'][key]
        if set(slot) != set(original) or slot['group'] != original['group'] or slot['sourceId'] != original['sourceId']:
            raise ValueError('位置字段不匹配。')
        if not isinstance(slot['order'], int) or isinstance(slot['order'], bool) or not 1 <= slot['order'] <= 1000:
            raise ValueError('位置顺序无效。')
        if not isinstance(slot['variants'], list) or not 1 <= len(slot['variants']) <= 4 or len(set(slot['variants'])) != len(slot['variants']) or any(p not in body['products'] for p in slot['variants']):
            raise ValueError('每个位置须关联一至四款有效产品。')
        if slot['defaultVariant'] not in slot['variants']:
            raise ValueError('默认配色必须位于已选产品中。')
        for field in ('image', 'sceneImage'):
            if slot[field]:
                image(slot[field])
        pair(slot['name'])
    for group in {slot['group'] for slot in body['slots'].values()}:
        orders = [slot['order'] for slot in body['slots'].values() if slot['group'] == group]
        if len(set(orders)) != len(orders):
            raise ValueError('同一栏目中的位置顺序不能重复。')
    for value in body['assets'].values():
        image(value)
