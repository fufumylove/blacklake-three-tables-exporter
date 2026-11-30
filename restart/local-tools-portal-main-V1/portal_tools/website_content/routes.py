import hashlib
import io
import json
import os
import tempfile
import re
import secrets
from pathlib import Path

from flask import Blueprint, abort, g, jsonify, render_template, request, send_file, session
from PIL import Image, UnidentifiedImageError

from .service import authorized, catalog_variant, image_path, validate
from .style_details import decode_body, new_style
from .store import Conflict
from .identity import ALIASES, historical_body
from .catalog import FAMILIES, catalog_families, repair_placements

MAX_IMAGE = 15 * 1024 * 1024


def preview_thumbnail(source):
    # The filename identifies immutable source bytes. Keep derivatives outside the upload history.
    directory = source.parent.parent / 'thumbnails-128-v1'
    directory.mkdir(exist_ok=True)
    result = directory / source.name
    if result.is_file():
        return result
    with Image.open(source) as image:
        image.thumbnail((128, 128), Image.Resampling.LANCZOS)
        descriptor, name = tempfile.mkstemp(dir=directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, 'wb') as output:
                image.save(output, format='WEBP', quality=68, method=3)
            os.replace(temporary, result)
        finally:
            temporary.unlink(missing_ok=True)
    return result


def create_blueprint(store, current_user):
    bp = Blueprint('website_content', __name__, url_prefix='/website-content')
    seed = decode_body(store.seed.read_text())

    @bp.before_request
    def guard():
        if request.endpoint in {'website_content.public', 'website_content.public_image'}:
            return
        actor = current_user()
        if not authorized(actor):
            abort(403)
        g.website_actor = str(actor['id']) + ' · ' + str(actor.get('display_name') or actor.get('username'))
        if request.method == 'POST':
            request.max_content_length = MAX_IMAGE + 65536
            token = request.headers.get('X-CSRF-Token', '')
            expected = session.get('website_content_csrf', '')
            if not token or not expected or not secrets.compare_digest(token, expected):
                abort(403)

    @bp.errorhandler(ValueError)
    def invalid(exc):
        return jsonify(error=str(exc)), 409 if isinstance(exc, Conflict) else 400

    @bp.get('')
    def home():
        csrf = session.setdefault('website_content_csrf', secrets.token_urlsafe(32))
        return render_template('website_content.html', csrf=csrf)

    @bp.get('/api/draft')
    def draft():
        draft = store.read()
        key = request.args.get('product')
        if catalog_variant(key, seed) and key not in draft['body']['products']:
            draft['newVariant'] = new_style(key, draft['body'])
        return jsonify(draft | {'history': store.history(), 'productAliases': ALIASES,
            'catalogFamilies': catalog_families(draft['body'], galleries=True),
            'productAssets': list(dict.fromkeys(image for product in seed['products'].values() for image in [product['image'], *product['images']]))})

    @bp.post('/api/save')
    def save():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('body'), dict):
            raise ValueError('请求格式无效。')
        try:
            validate(data['body'], seed, lambda name: (store.root / 'images' / name).is_file())
        except (KeyError, TypeError, AttributeError):
            raise ValueError('资料字段格式无效。')
        revision = store.save(data['body'], data.get('revision'), g.website_actor)
        return jsonify(revision=revision)

    @bp.post('/api/apply')
    def apply():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or type(data.get('revision')) is not int:
            raise ValueError('请选择已保存的草稿版本。')
        return jsonify(revision=store.publish(data['revision'], g.website_actor))

    def image_context(value):
        if value is None or value == {}:
            return {}
        if not isinstance(value, dict) or set(value) != {'kind', 'key', 'field'}:
            raise ValueError('图片位置格式无效。')
        kind, key, field = value['kind'], value['key'], value['field']
        if kind == 'familyGalleries' and field == 'images' and isinstance(key, str) and key in {family['key'] for family in FAMILIES}:
            return value
        allowed = {'products': {'image', 'images'}, 'slots': {'image', 'sceneImage'}, 'assets': {'value'}}
        if not all(isinstance(item, str) for item in (kind, key, field)) or kind not in allowed or field not in allowed[kind]:
            raise ValueError('图片位置不存在。')
        if key not in seed[kind] and not (kind == 'products' and catalog_variant(key, seed)):
            raise ValueError('图片位置不存在。')
        return value

    @bp.get('/api/image-history')
    def image_history():
        try:
            context = image_context(json.loads(request.args.get('context', '{}')))
        except (TypeError, json.JSONDecodeError):
            raise ValueError('图片位置格式无效。')
        return jsonify(items=store.image_history(context, request.args.get('all') == '1'))

    @bp.get('/api/versions')
    def versions():
        before = request.args.get('before')
        if before is not None:
            if not before.isdecimal() or not 0 < int(before) < 2**63:
                raise ValueError('版本分页参数无效。')
            before = int(before)
        return jsonify(store.versions(before))

    @bp.get('/api/versions/<int:revision>')
    def version_detail(revision):
        if revision >= 2**63:
            raise ValueError('版本号无效。')
        target = store.revision(revision)
        current = store.read()
        changes = {}
        for kind in ('products', 'slots', 'assets', 'familyGalleries'):
            changes[kind] = [key for key in sorted(target['body'][kind].keys() | current['body'][kind].keys())
                             if current['body'][kind].get(key) != target['body'][kind].get(key)]
        return jsonify(id=target['id'], actor=target['actor'], created=target['created'],
                       changes=changes, current=current['id'])

    @bp.post('/api/restore')
    def restore():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or any(type(data.get(key)) is not int or not 0 < data[key] < 2**63 for key in ('source', 'revision')):
            raise ValueError('请选择需要恢复的版本。')
        historical = store.revision(data['source'])
        validate(repair_placements(historical['body'], seed), seed, lambda name: (store.root / 'images' / name).is_file())
        revision = store.restore(data['source'], data['revision'], g.website_actor)
        return jsonify(revision=revision, source=data['source'])

    @bp.post('/api/images')
    def upload():
        uploaded = request.files.get('file')
        if not uploaded:
            raise ValueError('请选择图片。')
        try:
            context = image_context(json.loads(request.form.get('context', '{}')))
        except (TypeError, json.JSONDecodeError):
            raise ValueError('图片位置格式无效。')
        previous = request.form.get('previous', '')
        if previous and (not image_path(previous, seed['assets']) or
                         previous not in seed['assets'] and not (store.root / 'images' / previous.rsplit('/', 1)[-1]).is_file()):
            raise ValueError('原图片地址无效。')
        content = uploaded.stream.read(MAX_IMAGE + 1)
        if len(content) > MAX_IMAGE:
            abort(413)
        try:
            with Image.open(io.BytesIO(content)) as original:
                if original.width * original.height > 40_000_000 or original.format not in {'PNG', 'JPEG', 'WEBP'}:
                    raise ValueError('请选择 4000 万像素以内的 PNG、JPEG 或 WebP 图片。')
                original.load()
                output = io.BytesIO()
                original.convert('RGBA').save(output, format='WEBP', lossless=True)
                content = output.getvalue()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
            raise ValueError('无法读取图片。')
        name = hashlib.sha256(content).hexdigest() + '.webp'
        path = store.root / 'images' / name
        descriptor, temporary = tempfile.mkstemp(dir=store.root / 'images')
        try:
            with os.fdopen(descriptor, 'wb') as target:
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary)
        url = '/tools/website-content/public/images/' + name
        filename = (uploaded.filename or '上传图片').replace('\\', '/').rsplit('/', 1)[-1]
        store.record_upload(url, filename, g.website_actor, context, previous)
        return jsonify(url=url)

    def image_response(name):
        if not re.fullmatch(r'[a-f0-9]{64}\.webp', name):
            abort(404)
        path = store.root / 'images' / name
        if not path.is_file():
            abort(404)
        thumbnail = request.args.get('size') == 'thumb'
        if thumbnail:
            path = preview_thumbnail(path)
        public_thumb = thumbnail and request.endpoint == 'website_content.public_image'
        response = send_file(path, mimetype='image/webp', conditional=True,
                             max_age=31536000 if public_thumb else None)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @bp.get('/images/<name>')
    def preview_image(name):
        response = image_response(name)
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @bp.get('/public/images/<name>')
    def public_image(name):
        if not re.fullmatch(r'[a-f0-9]{64}\.webp', name) or not store.image_was_published(name):
            abort(404)
        return image_response(name)

    @bp.get('/public')
    def public():
        published = store.read(published=True)
        body = published['body'] if published else None
        extra = {}
        if request.args.get('catalog') == '1':
            if body is None:
                body = repair_placements(historical_body(seed, seed, []), seed)
            extra['catalogFamilies'] = catalog_families(body, galleries=True)
        response = jsonify(body=body,
                           revision=published['id'] if published else None,
                           productAliases=ALIASES, **extra)
        response.headers['Cache-Control'] = 'no-store'
        return response

    return bp
