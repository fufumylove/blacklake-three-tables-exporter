"""Workbook and ZIP import helpers for the product library."""

from __future__ import annotations

import os
import re
import stat
import struct
import tempfile
import unicodedata
import zipfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from openpyxl import load_workbook


BLANK_ROW_STOP = 50
MAX_PRODUCT_LIBRARY_ZIP_ARCHIVE_BYTES = 640 * 1024 * 1024
MAX_PRODUCT_LIBRARY_ZIP_MEMBERS = 5_000
MAX_PRODUCT_LIBRARY_ZIP_CENTRAL_DIRECTORY_BYTES = 32 * 1024 * 1024
MAX_PRODUCT_LIBRARY_ZIP_COMPRESSED_BYTES = 512 * 1024 * 1024
MAX_PRODUCT_LIBRARY_ZIP_MEMBER_BYTES = 128 * 1024 * 1024
MAX_PRODUCT_LIBRARY_ZIP_TOTAL_BYTES = 512 * 1024 * 1024
MAX_PRODUCT_LIBRARY_ZIP_COMPRESSION_RATIO = 1_000
PRODUCT_LIBRARY_ZIP_RATIO_CHECK_MIN_BYTES = 1024 * 1024
PRODUCT_LIBRARY_ZIP_READ_CHUNK_BYTES = 1024 * 1024
PRODUCT_LIBRARY_ZIP_SUPPORTED_COMPRESSION_METHODS = frozenset(
    {
        zipfile.ZIP_STORED,
        zipfile.ZIP_DEFLATED,
    }
)
_ZIP_END_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x05\x06"
_ZIP64_END_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x06\x06"
_ZIP64_END_CENTRAL_DIRECTORY_LOCATOR_SIGNATURE = b"PK\x06\x07"
_ZIP_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
_ZIP_END_CENTRAL_DIRECTORY_SIZE = 22
_ZIP_END_CENTRAL_DIRECTORY_MAX_COMMENT = 65_535
_ZIP64_END_CENTRAL_DIRECTORY_SIZE = 56
_ZIP64_END_CENTRAL_DIRECTORY_LOCATOR_SIZE = 20
_ZIP_CENTRAL_DIRECTORY_HEADER_SIZE = 46
PRODUCT_LIBRARY_CATEGORY_ALIASES = {
    "打样中": "sampling",
    "打样": "sampling",
    "sampling": "sampling",
    "已出货": "shipped",
    "出货": "shipped",
    "shipped": "shipped",
}
PRODUCT_LIBRARY_CANDIDATE_ALIASES = {"候选选品", "候选", "candidate"}


@dataclass(frozen=True)
class ProductLibraryImportDeps:
    ensure_db: Callable[[], Path]
    upsert_product: Callable[..., tuple[dict[str, object], bool]]
    current_user_id: Callable[[], int | None]
    store_asset_file: Callable[..., dict[str, object]]
    resolve_category: Callable[[Path, object], dict[str, object] | None] | None = None


class ProductLibraryZipArchiveError(ValueError):
    """The uploaded ZIP failed a fail-closed archive safety check."""


class ProductLibraryZipCleanupError(ProductLibraryZipArchiveError):
    """Private ZIP staging could not be completely removed."""


@dataclass(frozen=True)
class _ProductLibraryZipPreflight:
    archive_size: int
    entry_count: int
    central_directory_size: int
    central_directory_offset: int


@dataclass
class _ProductLibraryZipExtractionBudget:
    limit_bytes: int
    attempted_bytes: int = 0

    def consume(self, byte_count: int) -> None:
        if byte_count <= 0:
            return
        self.attempted_bytes += int(byte_count)
        if self.attempted_bytes > self.limit_bytes:
            raise ProductLibraryZipArchiveError(
                "附件 ZIP 本次实际解压总量超过 512MB 限制。"
            )


def product_library_header_map(worksheet) -> dict[str, int]:
    header_row = next(worksheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
    headers: dict[str, int] = {}
    for index, value in enumerate(header_row, start=1):
        label = str(value or "").strip().lower()
        if label:
            headers[label] = index
    return headers


def product_library_cell(row: tuple[object, ...], headers: dict[str, int], *names: str) -> str:
    for name in names:
        index = headers.get(name.lower())
        if not index or index > len(row):
            continue
        value = row[index - 1]
        text = str(value or "").strip()
        if text:
            return text
    return ""


def product_library_split_filenames(value: object) -> list[str]:
    text = str(value or "").strip()
    if not text:
        return []
    parts = re.split(r"[\n\r;,，；]+", text)
    return [
        _product_library_zip_basename(part.strip())
        for part in parts
        if part.strip()
    ]


def product_library_category(value: object) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in PRODUCT_LIBRARY_CANDIDATE_ALIASES:
        raise ValueError("“候选选品”不再是正式产品阶段，请使用候选素材池。")
    status = PRODUCT_LIBRARY_CATEGORY_ALIASES.get(text)
    if status is None:
        raise ValueError(f"产品阶段“{value}”无效，只能填写“打样中”或“已出货”。")
    return status


def _product_library_zip_basename(value: object) -> str:
    normalized = unicodedata.normalize(
        "NFC", str(value or "").replace("\\", "/")
    )
    return unicodedata.normalize("NFC", normalized.rsplit("/", 1)[-1])


def _product_library_zip_basename_key(value: object) -> str:
    return _product_library_zip_basename(value).casefold()


def _product_library_zip_read_exact(
    source: BinaryIO,
    offset: int,
    byte_count: int,
    *,
    label: str,
) -> bytes:
    if offset < 0 or byte_count < 0:
        raise ProductLibraryZipArchiveError(f"附件 ZIP {label}边界无效。")
    try:
        source.seek(offset, os.SEEK_SET)
        data = source.read(byte_count)
    except OSError as exc:
        raise ProductLibraryZipArchiveError(f"附件 ZIP {label}读取失败。") from exc
    if len(data) != byte_count:
        raise ProductLibraryZipArchiveError(f"附件 ZIP {label}被截断。")
    return data


def _product_library_zip_preflight(source: BinaryIO) -> _ProductLibraryZipPreflight:
    try:
        file_status = os.fstat(source.fileno())
    except (AttributeError, OSError) as exc:
        raise ProductLibraryZipArchiveError("无法读取附件 ZIP 文件大小。") from exc
    if not stat.S_ISREG(file_status.st_mode):
        raise ProductLibraryZipArchiveError("附件 ZIP 必须是普通文件。")
    archive_size = int(file_status.st_size)
    if archive_size < _ZIP_END_CENTRAL_DIRECTORY_SIZE:
        raise ProductLibraryZipArchiveError("附件 ZIP 缺少结束目录记录。")
    if archive_size > MAX_PRODUCT_LIBRARY_ZIP_ARCHIVE_BYTES:
        raise ProductLibraryZipArchiveError("附件 ZIP 文件大小超过 640MB 限制。")

    tail_size = min(
        archive_size,
        _ZIP_END_CENTRAL_DIRECTORY_SIZE
        + _ZIP_END_CENTRAL_DIRECTORY_MAX_COMMENT,
    )
    tail_offset = archive_size - tail_size
    tail = _product_library_zip_read_exact(
        source,
        tail_offset,
        tail_size,
        label="结束目录",
    )
    eocd_offset = -1
    eocd_fields: tuple[object, ...] | None = None
    search_end = len(tail)
    while search_end > 0:
        candidate = tail.rfind(
            _ZIP_END_CENTRAL_DIRECTORY_SIGNATURE,
            0,
            search_end,
        )
        if candidate < 0:
            break
        if candidate + _ZIP_END_CENTRAL_DIRECTORY_SIZE <= len(tail):
            fields = struct.unpack_from("<4s4H2LH", tail, candidate)
            comment_size = int(fields[-1])
            absolute_offset = tail_offset + candidate
            if (
                absolute_offset
                + _ZIP_END_CENTRAL_DIRECTORY_SIZE
                + comment_size
                == archive_size
            ):
                eocd_offset = absolute_offset
                eocd_fields = fields
                break
        search_end = candidate
    if eocd_fields is None:
        raise ProductLibraryZipArchiveError("附件 ZIP 结束目录记录无效。")

    (
        _signature,
        disk_number,
        central_directory_disk,
        entries_on_disk,
        entry_count_32,
        central_directory_size_32,
        central_directory_offset_32,
        _comment_size,
    ) = eocd_fields
    locator_offset = eocd_offset - _ZIP64_END_CENTRAL_DIRECTORY_LOCATOR_SIZE
    locator = (
        _product_library_zip_read_exact(
            source,
            locator_offset,
            _ZIP64_END_CENTRAL_DIRECTORY_LOCATOR_SIZE,
            label="Zip64 定位记录",
        )
        if locator_offset >= 0
        else b""
    )
    has_zip64_locator = locator.startswith(
        _ZIP64_END_CENTRAL_DIRECTORY_LOCATOR_SIGNATURE
    )
    if has_zip64_locator:
        (
            _locator_signature,
            zip64_disk,
            zip64_eocd_offset,
            zip64_disk_count,
        ) = struct.unpack("<4sLQL", locator)
        if zip64_disk != 0 or zip64_disk_count != 1:
            raise ProductLibraryZipArchiveError("附件 ZIP 不支持跨磁盘 Zip64。")
        zip64_record = _product_library_zip_read_exact(
            source,
            int(zip64_eocd_offset),
            _ZIP64_END_CENTRAL_DIRECTORY_SIZE,
            label="Zip64 结束目录",
        )
        (
            zip64_signature,
            zip64_record_size,
            _version_made_by,
            _version_needed,
            zip64_disk_number,
            zip64_central_directory_disk,
            zip64_entries_on_disk,
            zip64_entry_count,
            zip64_central_directory_size,
            zip64_central_directory_offset,
        ) = struct.unpack("<4sQ2H2L4Q", zip64_record)
        if zip64_signature != _ZIP64_END_CENTRAL_DIRECTORY_SIGNATURE:
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 结束目录签名无效。")
        if zip64_record_size != 44:
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 扩展结束目录不受支持。")
        if int(zip64_eocd_offset) + _ZIP64_END_CENTRAL_DIRECTORY_SIZE != locator_offset:
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 目录边界无效。")
        if (
            zip64_disk_number != 0
            or zip64_central_directory_disk != 0
            or zip64_entries_on_disk != zip64_entry_count
        ):
            raise ProductLibraryZipArchiveError("附件 ZIP 不支持跨磁盘成员。")
        entry_count = int(zip64_entry_count)
        central_directory_size = int(zip64_central_directory_size)
        central_directory_offset = int(zip64_central_directory_offset)
        central_directory_anchor = int(zip64_eocd_offset)
        if int(disk_number) != 0 or int(central_directory_disk) != 0:
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 磁盘声明无效。")
        if int(entries_on_disk) != min(int(zip64_entries_on_disk), 0xFFFF):
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 磁盘成员声明不一致。")
        if int(entry_count_32) != min(entry_count, 0xFFFF):
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 成员数量声明不一致。")
        if int(central_directory_size_32) != min(
            central_directory_size, 0xFFFFFFFF
        ):
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 中央目录大小声明不一致。")
        if int(central_directory_offset_32) != min(
            central_directory_offset, 0xFFFFFFFF
        ):
            raise ProductLibraryZipArchiveError("附件 ZIP 的 Zip64 中央目录偏移声明不一致。")
    else:
        if (
            int(entry_count_32) == 0xFFFF
            or int(central_directory_size_32) == 0xFFFFFFFF
            or int(central_directory_offset_32) == 0xFFFFFFFF
        ):
            raise ProductLibraryZipArchiveError("附件 ZIP 缺少必需的 Zip64 结束目录。")
        if (
            int(disk_number) != 0
            or int(central_directory_disk) != 0
            or int(entries_on_disk) != int(entry_count_32)
        ):
            raise ProductLibraryZipArchiveError("附件 ZIP 不支持跨磁盘成员。")
        entry_count = int(entry_count_32)
        central_directory_size = int(central_directory_size_32)
        central_directory_offset = int(central_directory_offset_32)
        central_directory_anchor = eocd_offset

    if entry_count > MAX_PRODUCT_LIBRARY_ZIP_MEMBERS:
        raise ProductLibraryZipArchiveError(
            f"附件 ZIP 成员数量超过 {MAX_PRODUCT_LIBRARY_ZIP_MEMBERS} 个限制。"
        )
    if central_directory_size > MAX_PRODUCT_LIBRARY_ZIP_CENTRAL_DIRECTORY_BYTES:
        raise ProductLibraryZipArchiveError("附件 ZIP 中央目录超过 32MB 限制。")
    if (
        central_directory_offset < 0
        or central_directory_size < 0
        or central_directory_offset + central_directory_size
        != central_directory_anchor
    ):
        raise ProductLibraryZipArchiveError("附件 ZIP 中央目录边界无效。")

    try:
        source.seek(central_directory_offset, os.SEEK_SET)
    except OSError as exc:
        raise ProductLibraryZipArchiveError("附件 ZIP 中央目录读取失败。") from exc
    remaining = central_directory_size
    scanned_entries = 0
    while remaining:
        if remaining < _ZIP_CENTRAL_DIRECTORY_HEADER_SIZE:
            raise ProductLibraryZipArchiveError("附件 ZIP 中央目录被截断。")
        header = source.read(_ZIP_CENTRAL_DIRECTORY_HEADER_SIZE)
        if len(header) != _ZIP_CENTRAL_DIRECTORY_HEADER_SIZE:
            raise ProductLibraryZipArchiveError("附件 ZIP 中央目录被截断。")
        if not header.startswith(_ZIP_CENTRAL_DIRECTORY_SIGNATURE):
            raise ProductLibraryZipArchiveError("附件 ZIP 中央目录成员签名无效。")
        flag_bits = int(struct.unpack_from("<H", header, 8)[0])
        compression_method = int(struct.unpack_from("<H", header, 10)[0])
        filename_size, extra_size, comment_size = struct.unpack_from(
            "<3H", header, 28
        )
        variable_size = int(filename_size) + int(extra_size) + int(comment_size)
        record_size = _ZIP_CENTRAL_DIRECTORY_HEADER_SIZE + variable_size
        if record_size > remaining:
            raise ProductLibraryZipArchiveError("附件 ZIP 中央目录成员边界无效。")
        scanned_entries += 1
        if scanned_entries > MAX_PRODUCT_LIBRARY_ZIP_MEMBERS:
            raise ProductLibraryZipArchiveError(
                f"附件 ZIP 成员数量超过 {MAX_PRODUCT_LIBRARY_ZIP_MEMBERS} 个限制。"
            )
        if flag_bits & 0x61:
            raise ProductLibraryZipArchiveError(
                "附件 ZIP 包含加密或修补成员，无法安全读取。"
            )
        if compression_method not in PRODUCT_LIBRARY_ZIP_SUPPORTED_COMPRESSION_METHODS:
            raise ProductLibraryZipArchiveError(
                f"附件 ZIP 使用不支持的压缩方法：{compression_method}。"
            )
        try:
            source.seek(variable_size, os.SEEK_CUR)
        except OSError as exc:
            raise ProductLibraryZipArchiveError("附件 ZIP 中央目录读取失败。") from exc
        remaining -= record_size
    if scanned_entries != entry_count:
        raise ProductLibraryZipArchiveError("附件 ZIP 成员数量声明不一致。")

    return _ProductLibraryZipPreflight(
        archive_size=archive_size,
        entry_count=entry_count,
        central_directory_size=central_directory_size,
        central_directory_offset=central_directory_offset,
    )


def _validated_product_library_zip_members(
    archive: zipfile.ZipFile,
    preflight: _ProductLibraryZipPreflight,
) -> dict[str, zipfile.ZipInfo]:
    members: dict[str, zipfile.ZipInfo] = {}
    infos = archive.infolist()
    if len(infos) != preflight.entry_count:
        raise ProductLibraryZipArchiveError("附件 ZIP 解析后的成员数量与预检不一致。")
    if int(archive.start_dir) != preflight.central_directory_offset:
        raise ProductLibraryZipArchiveError("附件 ZIP 解析后的中央目录偏移与预检不一致。")
    total_uncompressed = 0
    total_compressed = 0
    for info in infos:
        if info.flag_bits & 0x61:
            raise ProductLibraryZipArchiveError(
                "附件 ZIP 包含加密或修补成员，无法安全读取。"
            )
        if info.compress_type not in PRODUCT_LIBRARY_ZIP_SUPPORTED_COMPRESSION_METHODS:
            raise ProductLibraryZipArchiveError(
                f"附件 ZIP 使用不支持的压缩方法：{info.compress_type}。"
            )
        if int(info.volume) != 0:
            raise ProductLibraryZipArchiveError("附件 ZIP 不支持跨磁盘成员。")
        if info.file_size < 0 or info.compress_size < 0:
            raise ProductLibraryZipArchiveError("附件 ZIP 成员大小无效。")
        if info.file_size > MAX_PRODUCT_LIBRARY_ZIP_MEMBER_BYTES:
            raise ProductLibraryZipArchiveError("附件 ZIP 单成员解压后超过 128MB 限制。")
        total_uncompressed += int(info.file_size)
        if total_uncompressed > MAX_PRODUCT_LIBRARY_ZIP_TOTAL_BYTES:
            raise ProductLibraryZipArchiveError("附件 ZIP 解压总量超过 512MB 限制。")
        total_compressed += int(info.compress_size)
        if total_compressed > MAX_PRODUCT_LIBRARY_ZIP_COMPRESSED_BYTES:
            raise ProductLibraryZipArchiveError("附件 ZIP 压缩数据总量超过 512MB 限制。")
        if total_compressed > preflight.archive_size:
            raise ProductLibraryZipArchiveError("附件 ZIP 压缩数据总量超过归档文件大小。")
        if info.file_size >= PRODUCT_LIBRARY_ZIP_RATIO_CHECK_MIN_BYTES:
            if (
                info.compress_size == 0
                or info.file_size
                > MAX_PRODUCT_LIBRARY_ZIP_COMPRESSION_RATIO * info.compress_size
            ):
                raise ProductLibraryZipArchiveError("附件 ZIP 压缩比异常，疑似 zip bomb。")
        if info.is_dir():
            continue
        normalized_path = unicodedata.normalize(
            "NFC", info.filename.replace("\\", "/")
        )
        path_parts = [part.casefold() for part in normalized_path.split("/")]
        basename = _product_library_zip_basename(normalized_path)
        if (
            not basename
            or basename in {".", ".."}
            or basename.startswith("._")
            or "__macosx" in path_parts
        ):
            continue
        basename_key = _product_library_zip_basename_key(basename)
        if basename_key in members:
            raise ProductLibraryZipArchiveError(
                f"附件 ZIP 存在归一化同名成员：{basename}。"
            )
        members[basename_key] = info
    return members


@contextmanager
def _open_validated_product_library_zip(
    zip_path: Path,
) -> Iterator[tuple[zipfile.ZipFile, dict[str, zipfile.ZipInfo]]]:
    try:
        source = zip_path.open("rb")
    except OSError as exc:
        raise ProductLibraryZipArchiveError("附件 ZIP 无法打开。") from exc
    with source:
        preflight = _product_library_zip_preflight(source)
        try:
            current_size = int(os.fstat(source.fileno()).st_size)
        except OSError as exc:
            raise ProductLibraryZipArchiveError("无法复核附件 ZIP 文件大小。") from exc
        if current_size != preflight.archive_size:
            raise ProductLibraryZipArchiveError("附件 ZIP 在预检期间发生变化。")
        try:
            source.seek(0, os.SEEK_SET)
            archive = zipfile.ZipFile(source, mode="r")
        except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
            raise ProductLibraryZipArchiveError("附件 ZIP 目录解析失败。") from exc
        try:
            members = _validated_product_library_zip_members(archive, preflight)
            yield archive, members
        finally:
            archive.close()


def product_library_zip_members(zip_path: Path) -> dict[str, str]:
    if not zip_path.exists():
        return {}
    with _open_validated_product_library_zip(zip_path) as (_archive, members):
        return {key: info.filename for key, info in members.items()}


class _ProductLibraryZipStaging:
    def __init__(self, archive: zipfile.ZipFile, inbox_dir: Path) -> None:
        self._archive = archive
        self._inbox_dir = inbox_dir
        self._stage_dir: Path | None = None
        self._paths: list[Path] = []
        self._cache: dict[int, Path] = {}
        self._failed: dict[int, ProductLibraryZipArchiveError] = {}
        self._budget = _ProductLibraryZipExtractionBudget(
            limit_bytes=MAX_PRODUCT_LIBRARY_ZIP_TOTAL_BYTES
        )

    def __enter__(self) -> "_ProductLibraryZipStaging":
        try:
            self._inbox_dir.mkdir(parents=True, exist_ok=True)
            self._stage_dir = Path(
                tempfile.mkdtemp(
                    prefix=".product-library-zip-stage-",
                    dir=str(self._inbox_dir),
                )
            )
        except OSError as exc:
            raise ProductLibraryZipArchiveError("附件 ZIP 私有暂存目录创建失败。") from exc
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> bool:
        cleanup_errors: list[OSError] = []
        for temporary_path in reversed(self._paths):
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                cleanup_errors.append(cleanup_error)
        if self._stage_dir is not None:
            try:
                self._stage_dir.rmdir()
            except OSError as cleanup_error:
                cleanup_errors.append(cleanup_error)
        if cleanup_errors:
            raise ProductLibraryZipCleanupError(
                f"附件 ZIP 私有暂存清理失败，共 {len(cleanup_errors)} 处。"
            ) from cleanup_errors[0]
        return False

    @property
    def attempted_bytes(self) -> int:
        return self._budget.attempted_bytes

    def _charge_failed_member_remainder(
        self,
        info: zipfile.ZipInfo,
        attempted_before: int,
    ) -> None:
        attempted_for_member = self._budget.attempted_bytes - attempted_before
        remaining_declared = max(0, int(info.file_size) - attempted_for_member)
        self._budget.consume(remaining_declared)

    def stage(self, info: zipfile.ZipInfo) -> Path:
        cache_key = id(info)
        cached_path = self._cache.get(cache_key)
        if cached_path is not None:
            if not cached_path.is_file():
                error = ProductLibraryZipArchiveError("附件 ZIP 私有暂存文件意外丢失。")
                self._failed[cache_key] = error
                raise error
            return cached_path
        previous_failure = self._failed.get(cache_key)
        if previous_failure is not None:
            raise ProductLibraryZipArchiveError(
                "附件 ZIP 成员此前解压失败，已禁止重试。"
            ) from previous_failure
        if self._stage_dir is None:
            raise ProductLibraryZipArchiveError("附件 ZIP 私有暂存尚未初始化。")
        if info.is_dir() or info.file_size < 0:
            raise ProductLibraryZipArchiveError("附件 ZIP 成员不是可读取文件。")
        if info.file_size > MAX_PRODUCT_LIBRARY_ZIP_MEMBER_BYTES:
            raise ProductLibraryZipArchiveError("附件 ZIP 单成员解压后超过 128MB 限制。")

        raw_suffix = Path(_product_library_zip_basename(info.filename)).suffix
        safe_suffix = re.sub(r"[^A-Za-z0-9._-]", "_", raw_suffix)[:32]
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix="member-",
                suffix=safe_suffix,
                dir=str(self._stage_dir),
            )
        except OSError as exc:
            raise ProductLibraryZipArchiveError("附件 ZIP 私有暂存文件创建失败。") from exc
        temporary_path = Path(temporary_name)
        self._paths.append(temporary_path)
        descriptor_open = True
        attempted_before = self._budget.attempted_bytes
        extraction_started = False
        extracted_size = 0
        try:
            with os.fdopen(descriptor, "wb") as destination:
                descriptor_open = False
                extraction_started = True
                with self._archive.open(info, mode="r") as source:
                    while True:
                        member_remaining = int(info.file_size) - extracted_size
                        if member_remaining <= 0:
                            chunk = source.read(1)
                            if chunk:
                                self._budget.consume(len(chunk))
                                extracted_size += len(chunk)
                                raise ProductLibraryZipArchiveError(
                                    "附件 ZIP 成员实际解压大小超过目录声明。"
                                )
                            break
                        total_remaining = (
                            self._budget.limit_bytes
                            - self._budget.attempted_bytes
                        )
                        if total_remaining <= 0:
                            raise ProductLibraryZipArchiveError(
                                "附件 ZIP 本次实际解压总量超过 512MB 限制。"
                            )
                        read_size = min(
                            PRODUCT_LIBRARY_ZIP_READ_CHUNK_BYTES,
                            member_remaining,
                            total_remaining,
                        )
                        chunk = source.read(read_size)
                        if not chunk:
                            break
                        self._budget.consume(len(chunk))
                        extracted_size += len(chunk)
                        if extracted_size > MAX_PRODUCT_LIBRARY_ZIP_MEMBER_BYTES:
                            raise ProductLibraryZipArchiveError(
                                "附件 ZIP 单成员解压后超过 128MB 限制。"
                            )
                        if extracted_size > int(info.file_size):
                            raise ProductLibraryZipArchiveError(
                                "附件 ZIP 成员实际解压大小超过目录声明。"
                            )
                        destination.write(chunk)
                if extracted_size != int(info.file_size):
                    raise ProductLibraryZipArchiveError(
                        "附件 ZIP 成员实际解压大小与目录声明不一致。"
                    )
                destination.flush()
                os.fsync(destination.fileno())
        except ProductLibraryZipArchiveError as exc:
            if extraction_started:
                try:
                    self._charge_failed_member_remainder(info, attempted_before)
                except ProductLibraryZipArchiveError as budget_error:
                    self._failed[cache_key] = budget_error
                    raise budget_error from exc
            self._failed[cache_key] = exc
            raise
        except Exception as exc:
            if extraction_started:
                try:
                    self._charge_failed_member_remainder(info, attempted_before)
                except ProductLibraryZipArchiveError as budget_error:
                    self._failed[cache_key] = budget_error
                    raise budget_error from exc
            archive_error = ProductLibraryZipArchiveError(
                f"附件 ZIP 成员读取或暂存失败：{_product_library_zip_basename(info.filename)}。"
            )
            self._failed[cache_key] = archive_error
            raise archive_error from exc
        finally:
            if descriptor_open:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        self._cache[cache_key] = temporary_path
        return temporary_path


def import_product_library_from_workbook(
    workbook_path: Path,
    zip_path: Path | None,
    inbox_dir: Path,
    deps: ProductLibraryImportDeps,
) -> tuple[dict[str, object], str]:
    workbook = load_workbook(workbook_path, data_only=True, read_only=True)
    worksheet = workbook.active
    headers = product_library_header_map(worksheet)
    if not any(name in headers for name in ("keycode", "产品编号", "产品编码")):
        raise ValueError("Excel 缺少 keycode / 产品编号 列。")

    zip_member_lookup: dict[str, zipfile.ZipInfo] = {}
    zip_archive: zipfile.ZipFile | None = None
    zip_staging: _ProductLibraryZipStaging | None = None
    archive_stack = ExitStack()
    summary = {
        "rows": 0,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "assets_added": 0,
        "missing_assets": 0,
        "errors": 0,
    }
    logs: list[str] = []
    try:
        if zip_path is not None:
            zip_archive, zip_member_lookup = archive_stack.enter_context(
                _open_validated_product_library_zip(zip_path)
            )
            zip_staging = archive_stack.enter_context(
                _ProductLibraryZipStaging(zip_archive, inbox_dir)
            )
        blank_streak = 0
        for row_number, row in enumerate(worksheet.iter_rows(min_row=2, values_only=True), start=2):
            if not row or not any(str(cell or "").strip() for cell in row):
                blank_streak += 1
                if blank_streak >= BLANK_ROW_STOP:
                    break
                continue
            blank_streak = 0
            summary["rows"] = int(summary["rows"]) + 1
            keycode = product_library_cell(row, headers, "keycode", "产品编号", "产品编码")
            if not keycode:
                summary["skipped"] = int(summary["skipped"]) + 1
                logs.append(f"第 {row_number} 行跳过：缺少 keycode。")
                continue
            name_zh = product_library_cell(row, headers, "中文品名", "品名", "中文名称")
            name_en = product_library_cell(row, headers, "英文品名", "英文名称", "item name")
            barcode_headers = ("产品条码", "条码", "barcode", "apn", "ean")
            barcode = product_library_cell(row, headers, *barcode_headers) if any(name.lower() in headers for name in barcode_headers) else None
            material = product_library_cell(row, headers, "材质", "material")
            price = product_library_cell(row, headers, "售价", "price", "销售价", "报价")
            try:
                lifecycle_status = product_library_category(
                    product_library_cell(
                        row,
                        headers,
                        "产品阶段",
                        "产品分类",
                        "阶段",
                        "状态",
                        "lifecycle_status",
                    )
                )
                category_name = product_library_cell(
                    row,
                    headers,
                    "产品品类",
                    "品类",
                    "product category",
                )
                category = None
                if category_name:
                    if deps.resolve_category is None:
                        raise ValueError("当前产品资料库尚未启用品类维护。")
                    category = deps.resolve_category(deps.ensure_db(), category_name)
                    if category is None:
                        raise ValueError(f"产品品类“{category_name}”不存在，请先在网页中创建。")
                product, created = deps.upsert_product(
                    deps.ensure_db(),
                    keycode=keycode,
                    barcode=barcode,
                    name_zh=name_zh,
                    name_en=name_en,
                    material=material,
                    price=price,
                    lifecycle_status=lifecycle_status,
                    category_id=(int(category["id"]) if category else None),
                    category_source=("manual" if category else ""),
                    user_id=deps.current_user_id(),
                )
                summary["created" if created else "updated"] = int(summary["created" if created else "updated"]) + 1
            except Exception as exc:
                summary["errors"] = int(summary["errors"]) + 1
                logs.append(f"第 {row_number} 行 {keycode} 保存失败：{exc}")
                continue

            asset_columns = [
                ("image", product_library_cell(row, headers, "图片文件名", "图片", "image")),
                (
                    "stp",
                    product_library_cell(
                        row,
                        headers,
                        "3D图文件名",
                        "3D图",
                        "3D文件名",
                        "STP文件名",
                        "STP",
                        "stp",
                        "3D样文件名",
                        "3D样",
                        "CAD文件名",
                        "CAD",
                        "cad",
                        "model3d",
                    ),
                ),
            ]
            for asset_type, filenames_text in asset_columns:
                for filename in product_library_split_filenames(filenames_text):
                    member_info = zip_member_lookup.get(
                        _product_library_zip_basename_key(filename)
                    )
                    if member_info is None or zip_staging is None:
                        summary["missing_assets"] = int(summary["missing_assets"]) + 1
                        logs.append(f"第 {row_number} 行 {keycode} 未找到附件：{filename}")
                        continue
                    source_path = zip_staging.stage(member_info)
                    try:
                        deps.store_asset_file(
                            product_id=int(product["id"]),
                            asset_type=asset_type,
                            original_name=filename,
                            source_path=source_path,
                        )
                        summary["assets_added"] = int(summary["assets_added"]) + 1
                    except Exception as exc:
                        summary["errors"] = int(summary["errors"]) + 1
                        logs.append(f"第 {row_number} 行 {keycode} 附件 {filename} 保存失败：{exc}")
    finally:
        try:
            archive_stack.close()
        finally:
            workbook.close()

    log_text = "\n".join(logs) or "导入完成，没有错误明细。"
    (inbox_dir / "导入日志.txt").write_text(log_text, encoding="utf-8")
    return summary, log_text
