"""On-demand, source-versioned WebP thumbnails for product images."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from PIL import Image, ImageOps


PRODUCT_LIBRARY_THUMBNAIL_SIZES = {
    "table": 160,
    "gallery": 640,
}


def product_library_thumbnail_path(
    source_path: Path,
    asset_id: int,
    variant: str,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Return a cached WebP thumbnail, creating it atomically when needed."""
    normalized_variant = str(variant or "").strip().lower()
    max_size = PRODUCT_LIBRARY_THUMBNAIL_SIZES.get(normalized_variant)
    if max_size is None:
        raise ValueError("不支持的缩略图尺寸。")

    source = Path(source_path).resolve()
    stat = source.stat()
    cache_dir = Path(cache_dir).resolve() if cache_dir is not None else source.parent / ".thumbnails"
    cache_name = f"{int(asset_id)}-{normalized_variant}-{stat.st_mtime_ns}-{stat.st_size}.webp"
    target = cache_dir / cache_name
    if target.is_file():
        return target

    cache_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary = cache_dir / f".{cache_name}.{uuid.uuid4().hex}.tmp"
    try:
        with Image.open(source) as opened:
            image = ImageOps.exif_transpose(opened)
            image.seek(0)
            image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            has_alpha = image.mode in {"RGBA", "LA"} or "transparency" in image.info
            converted = image.convert("RGBA" if has_alpha else "RGB")
            converted.save(temporary, format="WEBP", quality=82, method=5)
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()

    prefix = f"{int(asset_id)}-{normalized_variant}-"
    for stale in cache_dir.glob(f"{prefix}*.webp"):
        if stale != target:
            try:
                stale.unlink()
            except OSError:
                pass
    return target
