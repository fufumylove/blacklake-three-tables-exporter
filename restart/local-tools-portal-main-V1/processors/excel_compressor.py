from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo

from PIL import Image, UnidentifiedImageError


MIB = 1024 * 1024
MAX_SOURCE_BYTES = 512 * MIB
MAX_ENTRY_COUNT = 20_000
MAX_UNCOMPRESSED_BYTES = 4 * 1024 * MIB
LARGE_IMAGE_BYTES = 256 * 1024
RASTER_EXTENSIONS = {".bmp", ".jpeg", ".jpg", ".png", ".tif", ".tiff"}
REQUIRED_PARTS = {"[Content_Types].xml", "xl/workbook.xml"}


@dataclass(frozen=True)
class ExcelCompressionResult:
    workbook_bytes: bytes
    original_size: int
    compressed_size: int
    target_size: int
    target_reached: bool
    saved_bytes: int
    saved_percent: float
    large_image_count: int
    large_image_bytes: int
    compressed_image_count: int
    strategy: str


@dataclass(frozen=True)
class _ImageStrategy:
    code: str
    quality: int | None = None
    max_dimension: int | None = None


_STRATEGIES = (
    _ImageStrategy("zip-only"),
    _ImageStrategy("jpeg-q98", quality=98),
    _ImageStrategy("jpeg-q96", quality=96),
    _ImageStrategy("jpeg-q94", quality=94),
    _ImageStrategy("jpeg-q92", quality=92),
    _ImageStrategy("jpeg-q90-4096", quality=90, max_dimension=4096),
    _ImageStrategy("jpeg-q88-3200", quality=88, max_dimension=3200),
    _ImageStrategy("jpeg-q84-2560", quality=84, max_dimension=2560),
    _ImageStrategy("jpeg-q80-2200", quality=80, max_dimension=2200),
    _ImageStrategy("jpeg-q76-1800", quality=76, max_dimension=1800),
    _ImageStrategy("jpeg-q72-1440", quality=72, max_dimension=1440),
    _ImageStrategy("jpeg-q68-1200", quality=68, max_dimension=1200),
)


def _validate_member_name(name: str) -> None:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name:
        raise ValueError("Excel 文件包含不安全的内部路径，已停止处理。")


def _copy_zip_info(info: ZipInfo, filename: str) -> ZipInfo:
    copied = ZipInfo(filename=filename, date_time=info.date_time)
    copied.compress_type = ZIP_DEFLATED
    copied.comment = info.comment
    copied.extra = info.extra
    copied.create_system = info.create_system
    copied.create_version = info.create_version
    copied.extract_version = info.extract_version
    copied.flag_bits = info.flag_bits & ~0x1
    copied.volume = info.volume
    copied.internal_attr = info.internal_attr
    copied.external_attr = info.external_attr
    return copied


def _image_has_transparency(image: Image.Image) -> bool:
    if image.mode in {"RGBA", "LA"}:
        alpha = image.getchannel("A")
        return alpha.getextrema()[0] < 255
    return image.mode == "P" and "transparency" in image.info


def _resize_image(image: Image.Image, max_dimension: int | None) -> Image.Image:
    if not max_dimension or max(image.size) <= max_dimension:
        return image.copy()
    resized = image.copy()
    resized.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
    return resized


def _compress_raster_image(
    raw: bytes,
    member_name: str,
    strategy: _ImageStrategy,
) -> tuple[bytes, str] | None:
    if strategy.quality is None or len(raw) < LARGE_IMAGE_BYTES:
        return None
    try:
        with Image.open(BytesIO(raw)) as source:
            if getattr(source, "is_animated", False):
                return None
            source.load()
            working = _resize_image(source, strategy.max_dimension)
            output = BytesIO()
            if _image_has_transparency(working):
                rgba = working.convert("RGBA")
                quantized = rgba.quantize(
                    colors=256,
                    method=Image.Quantize.FASTOCTREE,
                    dither=Image.Dither.FLOYDSTEINBERG,
                )
                quantized.save(output, format="PNG", optimize=True, compress_level=9)
                new_name = str(PurePosixPath(member_name).with_suffix(".png"))
            else:
                rgb = working.convert("RGB")
                save_kwargs: dict[str, object] = {
                    "format": "JPEG",
                    "quality": strategy.quality,
                    "optimize": True,
                    "progressive": True,
                    "subsampling": 1,
                }
                exif = source.info.get("exif")
                if isinstance(exif, bytes) and len(exif) <= 256 * 1024:
                    save_kwargs["exif"] = exif
                icc_profile = source.info.get("icc_profile")
                if isinstance(icc_profile, bytes) and len(icc_profile) <= 256 * 1024:
                    save_kwargs["icc_profile"] = icc_profile
                rgb.save(output, **save_kwargs)
                new_name = str(PurePosixPath(member_name).with_suffix(".jpg"))
    except (OSError, UnidentifiedImageError, ValueError):
        return None

    compressed = output.getvalue()
    if len(compressed) >= int(len(raw) * 0.97):
        return None
    return compressed, new_name


def _ensure_jpg_content_type(content_types: bytes) -> bytes:
    if re.search(br'<Default\s+[^>]*Extension=["\'](?:jpg|jpeg)["\']', content_types, re.IGNORECASE):
        return content_types
    marker = b"</Types>"
    if marker not in content_types:
        raise ValueError("Excel 内容类型清单损坏，无法安全压缩。")
    addition = b'<Default Extension="jpg" ContentType="image/jpeg"/>'
    return content_types.replace(marker, addition + marker, 1)


def _patch_relationship_targets(data: bytes, rename_map: dict[str, str]) -> bytes:
    patched = data
    for old_name, new_name in rename_map.items():
        if old_name == new_name:
            continue
        patched = patched.replace(
            PurePosixPath(old_name).name.encode("utf-8"),
            PurePosixPath(new_name).name.encode("utf-8"),
        )
    return patched


def _build_variant(
    source: ZipFile,
    infos: list[ZipInfo],
    strategy: _ImageStrategy,
) -> tuple[bytes, int]:
    replacements: dict[str, tuple[bytes, str]] = {}
    rename_map: dict[str, str] = {}
    used_names = {info.filename for info in infos}

    if strategy.quality is not None:
        for info in infos:
            member = info.filename
            if not member.startswith("xl/media/") or PurePosixPath(member).suffix.lower() not in RASTER_EXTENSIONS:
                continue
            raw = source.read(info)
            compressed = _compress_raster_image(raw, member, strategy)
            if compressed is None:
                continue
            payload, requested_name = compressed
            new_name = requested_name
            if new_name != member and new_name in used_names:
                requested_path = PurePosixPath(requested_name)
                counter = 1
                while new_name in used_names:
                    new_name = str(
                        requested_path.with_name(
                            f"{requested_path.stem}_compressed{counter if counter > 1 else ''}{requested_path.suffix}"
                        )
                    )
                    counter += 1
            replacements[member] = (payload, new_name)
            rename_map[member] = new_name
            used_names.add(new_name)

    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=9, allowZip64=True) as target:
        for info in infos:
            old_name = info.filename
            new_name = rename_map.get(old_name, old_name)
            if old_name in replacements:
                data = replacements[old_name][0]
            else:
                data = source.read(info)
                if old_name.endswith(".rels") and rename_map:
                    data = _patch_relationship_targets(data, rename_map)
                elif old_name == "[Content_Types].xml" and any(
                    PurePosixPath(name).suffix.lower() == ".jpg" for name in rename_map.values()
                ):
                    data = _ensure_jpg_content_type(data)
            target.writestr(_copy_zip_info(info, new_name), data, compress_type=ZIP_DEFLATED, compresslevel=9)
    return output.getvalue(), len(replacements)


def _validate_source(source_path: Path) -> tuple[list[ZipInfo], int, int]:
    source_size = source_path.stat().st_size
    if source_size <= 0:
        raise ValueError("上传的 Excel 是空文件。")
    if source_size > MAX_SOURCE_BYTES:
        raise ValueError("单个 Excel 最大支持 512 MB，请先拆分后再压缩。")

    try:
        with ZipFile(source_path) as workbook:
            infos = workbook.infolist()
            if len(infos) > MAX_ENTRY_COUNT:
                raise ValueError("Excel 内部文件数量异常，已停止处理。")
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ValueError("Excel 内部存在重复文件名，无法安全压缩。")
            for info in infos:
                _validate_member_name(info.filename)
                if info.flag_bits & 0x1:
                    raise ValueError("暂不支持加密的 Excel 文件。")
            if not REQUIRED_PARTS.issubset(names):
                raise ValueError("这不是有效的 .xlsx / .xlsm 文件。")
            total_uncompressed = sum(info.file_size for info in infos)
            if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("Excel 解压后的内容超过安全处理上限。")
            corrupt_member = workbook.testzip()
            if corrupt_member:
                raise ValueError(f"Excel 内部文件损坏：{PurePosixPath(corrupt_member).name}")
            large_images = [
                info
                for info in infos
                if info.filename.startswith("xl/media/")
                and PurePosixPath(info.filename).suffix.lower() in RASTER_EXTENSIONS
                and info.file_size >= LARGE_IMAGE_BYTES
            ]
            return infos, len(large_images), sum(info.file_size for info in large_images)
    except BadZipFile as exc:
        raise ValueError("这不是有效的 .xlsx / .xlsm 文件，或文件已经损坏。") from exc


def compress_excel_workbook(
    source_path: str | Path,
    *,
    target_size_bytes: int = 10 * MIB,
) -> ExcelCompressionResult:
    path = Path(source_path)
    if not path.is_file():
        raise ValueError("没有找到要压缩的 Excel 文件。")
    if target_size_bytes < 2 * MIB or target_size_bytes > 50 * MIB:
        raise ValueError("目标大小需在 2 MB 到 50 MB 之间。")

    infos, large_image_count, large_image_bytes = _validate_source(path)
    original_size = path.stat().st_size
    best_bytes = b""
    best_image_count = 0
    best_strategy = "zip-only"

    with ZipFile(path) as source:
        for strategy in _STRATEGIES:
            variant, compressed_image_count = _build_variant(source, infos, strategy)
            if not best_bytes or len(variant) < len(best_bytes):
                best_bytes = variant
                best_image_count = compressed_image_count
                best_strategy = strategy.code
            if len(variant) <= target_size_bytes:
                best_bytes = variant
                best_image_count = compressed_image_count
                best_strategy = strategy.code
                break

    try:
        with ZipFile(BytesIO(best_bytes)) as verified:
            if verified.testzip() is not None or not REQUIRED_PARTS.issubset(verified.namelist()):
                raise ValueError
    except (BadZipFile, ValueError) as exc:
        raise ValueError("压缩结果校验失败，原文件未被修改。") from exc

    compressed_size = len(best_bytes)
    saved_bytes = max(original_size - compressed_size, 0)
    saved_percent = (saved_bytes / original_size * 100) if original_size else 0.0
    return ExcelCompressionResult(
        workbook_bytes=best_bytes,
        original_size=original_size,
        compressed_size=compressed_size,
        target_size=target_size_bytes,
        target_reached=compressed_size <= target_size_bytes,
        saved_bytes=saved_bytes,
        saved_percent=saved_percent,
        large_image_count=large_image_count,
        large_image_bytes=large_image_bytes,
        compressed_image_count=best_image_count,
        strategy=best_strategy,
    )
