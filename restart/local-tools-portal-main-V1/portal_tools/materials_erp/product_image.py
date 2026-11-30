"""Bounded, decoded raster uploads; persisted with the product transaction."""
from io import BytesIO


def read_upload(upload):
    if not upload or not upload.filename:
        return None
    from PIL import Image, UnidentifiedImageError
    data = upload.stream.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise ValueError('商品图片不能超过5MB')
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in {'PNG', 'JPEG', 'WEBP'} or image.width * image.height > 16000000:
                raise ValueError('请上传不超过1600万像素的 PNG、JPG 或 WebP 图片')
            image.load()
            output = BytesIO()
            image.convert('RGBA' if 'A' in image.getbands() else 'RGB').save(output, format='PNG')
            return output.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('图片文件无法读取，请重新上传') from exc


def save(db, identifier, image):
    if image is not None:
        db.execute('INSERT INTO erp_product_images_v2(product_id,data) VALUES(?,?) ON CONFLICT(product_id) DO UPDATE SET data=excluded.data', (identifier, image))
