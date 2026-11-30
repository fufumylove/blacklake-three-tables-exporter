"""Fail-closed upload service for the candidate-image intake inbox.

Uploads saved here are intentionally *not* classified candidates.  The service
only writes ``candidate_intake_*`` tables and ``intake_root/blobs``.  A later,
explicit workflow may classify a whole batch and record the resulting candidate
IDs; this module never invokes that workflow or wakes the matcher.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import stat
import tempfile
import unicodedata
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from PIL import Image, UnidentifiedImageError

from portal_tools.product_library import candidate_intake_store
from portal_tools.product_library.candidate_intake_store import (
    MAX_CANDIDATE_INTAKE_NOTE_LENGTH,
    CandidateIntakeConflictError,
    CandidateIntakeStoreError,
)
from portal_tools.product_library.manifest_importer import (
    IMAGE_FORMATS,
    IMAGE_MIMETYPES,
    MAX_IMAGE_PIXELS,
)


MAX_CANDIDATE_UPLOAD_FILES = 100
MAX_CANDIDATE_UPLOAD_FILE_BYTES = 20 * 1024 * 1024
MAX_CANDIDATE_UPLOAD_TOTAL_BYTES = 100 * 1024 * 1024
MAX_CANDIDATE_UPLOAD_REQUEST_BYTES = MAX_CANDIDATE_UPLOAD_TOTAL_BYTES + (
    2 * 1024 * 1024
)
MAX_CANDIDATE_UPLOAD_NOTE_LENGTH = MAX_CANDIDATE_INTAKE_NOTE_LENGTH
MAX_CANDIDATE_UPLOAD_IMAGE_PIXELS = MAX_IMAGE_PIXELS
_READ_CHUNK_BYTES = 1024 * 1024
_FORMAT_SUFFIX = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "GIF": ".gif",
    "BMP": ".bmp",
    "TIFF": ".tiff",
}


class CandidateUploadError(RuntimeError):
    """One candidate-intake upload request failed safely."""


class CandidateUploadConflictError(CandidateUploadError):
    """An operation token was replayed with different content."""


@dataclass(frozen=True)
class _StagedUpload:
    original_name: str
    path: Path
    source_suffix: str
    suffix: str
    mimetype: str
    size_bytes: int
    sha256: str
    width: int
    height: int

    @property
    def stored_relpath(self) -> str:
        return f"blobs/{self.sha256[:2]}/{self.sha256}{self.suffix}"


def _limit(value: object, *, label: str, hard_maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise CandidateUploadError(f"{label}必须是正整数。")
    if value > hard_maximum:
        raise CandidateUploadError(f"{label}不能超过底层安全上限。")
    return value


def _operation_token(value: object) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CandidateUploadError("operation_token 必须是 UUID。") from exc


def _user_id(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise CandidateUploadError("用户 ID 必须是正整数。")
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise CandidateUploadError("用户 ID 必须是正整数。") from exc
    if normalized < 1:
        raise CandidateUploadError("用户 ID 必须是正整数。")
    return normalized


def _normalized_note(value: object) -> str:
    note = unicodedata.normalize("NFC", str(value or ""))
    note = note.replace("\r\n", "\n").replace("\r", "\n")
    note = "".join(
        character
        for character in note
        if character in {"\n", "\t"}
        or unicodedata.category(character) not in {"Cc", "Cf"}
    ).strip()
    if len(note) > MAX_CANDIDATE_UPLOAD_NOTE_LENGTH:
        raise CandidateUploadError(
            f"批次备注不能超过 {MAX_CANDIDATE_UPLOAD_NOTE_LENGTH} 个字符。"
        )
    return note


def _safe_original_name(value: object, *, index: int) -> str:
    raw = unicodedata.normalize("NFKC", str(value or ""))
    raw = raw.replace("\\", "/").replace("\x00", "")
    basename = raw.rsplit("/", 1)[-1].strip()
    basename = "".join(
        character
        for character in basename
        if unicodedata.category(character) not in {"Cc", "Cf"}
    ).strip()
    if not basename or basename in {".", ".."}:
        raise CandidateUploadError(f"第 {index} 个待整理图片文件名为空或不安全。")
    if len(basename) > 255:
        suffix = Path(basename).suffix
        stem = basename[: -len(suffix)] if suffix else basename
        basename = f"{stem[: max(1, 255 - len(suffix))]}{suffix}" if suffix else stem[:255]
    if "/" in basename or "\\" in basename or basename in {".", ".."}:
        raise CandidateUploadError(f"第 {index} 个待整理图片文件名不安全。")
    return basename


def _upload_stream(upload: object, *, index: int) -> BinaryIO:
    stream = getattr(upload, "stream", upload)
    if not callable(getattr(stream, "read", None)):
        raise CandidateUploadError(f"第 {index} 个待整理图片不是可读取的上传文件。")
    return stream


def _trusted_temp_parent(value: str | os.PathLike[str] | None) -> Path | None:
    if value is None:
        return None
    raw = Path(value)
    try:
        metadata = os.lstat(raw)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise CandidateUploadError(
                "待整理上传 temp_root 必须是已存在的非符号链接目录。"
            )
        resolved = raw.resolve(strict=True)
    except CandidateUploadError:
        raise
    except OSError as exc:
        raise CandidateUploadError("待整理上传 temp_root 不存在或无法读取。") from exc
    return resolved


def _safe_read_staged(path: Path, *, expected_size: int, index: int) -> bytes:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or int(metadata.st_nlink) != 1
            or int(metadata.st_size) != expected_size
        ):
            raise CandidateUploadError(f"第 {index} 个待整理图片临时文件不安全。")
        chunks: list[bytes] = []
        read_size = 0
        while True:
            chunk = os.read(descriptor, _READ_CHUNK_BYTES)
            if not chunk:
                break
            read_size += len(chunk)
            if read_size > expected_size:
                raise CandidateUploadError(f"第 {index} 个待整理图片临时文件发生变化。")
            chunks.append(chunk)
        if read_size != expected_size:
            raise CandidateUploadError(f"第 {index} 个待整理图片临时文件发生变化。")
        return b"".join(chunks)
    except CandidateUploadError:
        raise
    except OSError as exc:
        raise CandidateUploadError(f"第 {index} 个待整理图片临时文件不可读。") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _verify_raster(
    content: bytes, *, source_suffix: str, index: int, original_name: str
) -> tuple[str, str, int, int]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as image:
                image_format = str(image.format or "").upper()
                width, height = int(image.width), int(image.height)
                if width < 1 or height < 1:
                    raise CandidateUploadError(
                        f"第 {index} 个待整理图片尺寸无效：{original_name}。"
                    )
                if width * height > MAX_IMAGE_PIXELS:
                    raise CandidateUploadError(
                        f"第 {index} 个待整理图片超过 4000 万像素限制。"
                    )
                if image_format not in IMAGE_FORMATS.get(source_suffix, set()):
                    raise CandidateUploadError(
                        f"第 {index} 个文件后缀与真实图片格式不一致：{original_name}。"
                    )
                image.verify()
    except CandidateUploadError:
        raise
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise CandidateUploadError(
            f"第 {index} 个文件不是可验证的栅格图片：{original_name}。"
        ) from exc
    suffix = _FORMAT_SUFFIX.get(image_format)
    if suffix is None:
        raise CandidateUploadError(
            f"第 {index} 个文件不是支持的栅格图片格式：{original_name}。"
        )
    return suffix, IMAGE_MIMETYPES[suffix], width, height


def _stage_upload(
    upload: object,
    *,
    index: int,
    source_root: Path,
    bytes_before: int,
    max_file_bytes: int,
    max_total_bytes: int,
) -> tuple[_StagedUpload, int]:
    original_name = _safe_original_name(getattr(upload, "filename", ""), index=index)
    stream = _upload_stream(upload, index=index)
    source_suffix = Path(original_name).suffix.casefold()
    if source_suffix not in IMAGE_FORMATS:
        raise CandidateUploadError(
            f"第 {index} 个文件不是支持的栅格图片后缀：{original_name}。"
        )
    name_digest = hashlib.sha256(original_name.encode("utf-8")).hexdigest()[:12]
    target = source_root / f"{index:04d}-{name_digest}{source_suffix}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(target, flags, 0o600)
    digest = hashlib.sha256()
    file_size = 0
    try:
        with os.fdopen(descriptor, "wb") as destination:
            while True:
                try:
                    chunk = stream.read(_READ_CHUNK_BYTES)
                except Exception as exc:
                    raise CandidateUploadError(
                        f"第 {index} 个待整理图片读取失败。"
                    ) from exc
                if chunk in (b"", None):
                    break
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise CandidateUploadError(
                        f"第 {index} 个待整理图片上传流返回了非二进制内容。"
                    )
                data = bytes(chunk)
                if not data:
                    break
                file_size += len(data)
                if file_size > max_file_bytes:
                    raise CandidateUploadError(
                        f"第 {index} 个待整理图片超过单文件大小限制。"
                    )
                if bytes_before + file_size > max_total_bytes:
                    raise CandidateUploadError("待整理图片总大小超过本次上传限制。")
                digest.update(data)
                destination.write(data)
            destination.flush()
            os.fsync(destination.fileno())
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    if file_size < 1:
        try:
            target.unlink()
        except OSError:
            pass
        raise CandidateUploadError(f"第 {index} 个待整理图片为空文件。")
    content = _safe_read_staged(target, expected_size=file_size, index=index)
    sha256 = digest.hexdigest()
    if hashlib.sha256(content).hexdigest() != sha256:
        raise CandidateUploadError(f"第 {index} 个待整理图片内容在校验时发生变化。")
    suffix, mimetype, width, height = _verify_raster(
        content,
        source_suffix=source_suffix,
        index=index,
        original_name=original_name,
    )
    return (
        _StagedUpload(
            original_name=original_name,
            path=target,
            source_suffix=source_suffix,
            suffix=suffix,
            mimetype=mimetype,
            size_bytes=file_size,
            sha256=sha256,
            width=width,
            height=height,
        ),
        bytes_before + file_size,
    )


def _payload_hash(
    uploads: Sequence[_StagedUpload], *, note: str, user_id: int | None
) -> str:
    payload = {
        "schema_version": 1,
        "note": note,
        "user_id": user_id,
        "items": [
            {
                "sort_order": index,
                "original_name": upload.original_name,
                "sha256": upload.sha256,
            }
            for index, upload in enumerate(uploads)
        ],
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _ensure_private_directory(path: Path, *, label: str) -> Path:
    try:
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            try:
                path.mkdir(mode=0o700, parents=True, exist_ok=False)
            except FileExistsError:
                pass
            metadata = os.lstat(path)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise CandidateUploadError(f"{label}必须是非符号链接目录。")
        if metadata.st_mode & 0o022:
            raise CandidateUploadError(f"{label}不能允许组或其他用户写入。")
        return path.resolve(strict=True)
    except CandidateUploadError:
        raise
    except OSError as exc:
        raise CandidateUploadError(f"{label}不可用。") from exc


def _intake_root(value: str | os.PathLike[str]) -> Path:
    resolved = _ensure_private_directory(Path(value), label="待整理上传目录")
    if resolved == Path(resolved.anchor):
        raise CandidateUploadError("待整理上传目录不能是文件系统根目录。")
    return resolved


def _fsync_directory(path: Path) -> None:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_DIRECTORY", 0),
        )
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        if descriptor is not None:
            os.close(descriptor)


@contextmanager
def _intake_write_lock(root: Path) -> Iterator[None]:
    lock_root = _ensure_private_directory(root / ".locks", label="待整理上传锁目录")
    lock_path = lock_root / "candidate-intake-v1.lock"
    descriptor: int | None = None
    try:
        descriptor = os.open(
            lock_path,
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or int(metadata.st_nlink) != 1:
            raise CandidateUploadError("待整理上传锁文件不安全。")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    except CandidateUploadError:
        raise
    except OSError as exc:
        raise CandidateUploadError("无法获取待整理上传写锁。") from exc
    finally:
        if descriptor is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(descriptor)


def _verify_blob_file(path: Path, upload: _StagedUpload) -> None:
    descriptor: int | None = None
    try:
        before = os.lstat(path)
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            raise CandidateUploadError("待整理 blob 目标不是普通文件。")
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or int(opened.st_nlink) != 1
            or int(opened.st_size) != upload.size_bytes
            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise CandidateUploadError("待整理 blob 文件状态不一致。")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, _READ_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
        if digest.hexdigest() != upload.sha256:
            raise CandidateUploadError("待整理 blob 内容哈希不一致。")
    except CandidateUploadError:
        raise
    except OSError as exc:
        raise CandidateUploadError("待整理 blob 文件不可安全读取。") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _materialize_blob(root: Path, upload: _StagedUpload) -> tuple[Path, bool]:
    blob_root = _ensure_private_directory(root / "blobs", label="待整理 blob 目录")
    parent = _ensure_private_directory(
        blob_root / upload.sha256[:2], label="待整理 blob 分片目录"
    )
    target = parent / f"{upload.sha256}{upload.suffix}"
    if target.exists() or target.is_symlink():
        _verify_blob_file(target, upload)
        return target, False

    temporary = parent / f".{upload.sha256}.{uuid.uuid4()}.tmp"
    source_descriptor: int | None = None
    target_descriptor: int | None = None
    linked = False
    try:
        source_descriptor = os.open(
            upload.path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        source_metadata = os.fstat(source_descriptor)
        if (
            not stat.S_ISREG(source_metadata.st_mode)
            or int(source_metadata.st_nlink) != 1
            or int(source_metadata.st_size) != upload.size_bytes
        ):
            raise CandidateUploadError("待整理图片临时来源不安全。")
        target_descriptor = os.open(
            temporary,
            os.O_CREAT
            | os.O_EXCL
            | os.O_WRONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        digest = hashlib.sha256()
        copied = 0
        while True:
            chunk = os.read(source_descriptor, _READ_CHUNK_BYTES)
            if not chunk:
                break
            copied += len(chunk)
            if copied > upload.size_bytes:
                raise CandidateUploadError("待整理图片临时来源在复制时发生变化。")
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(target_descriptor, view)
                if written < 1:
                    raise OSError("short write")
                view = view[written:]
        if copied != upload.size_bytes or digest.hexdigest() != upload.sha256:
            raise CandidateUploadError("待整理图片临时来源在复制时发生变化。")
        os.fsync(target_descriptor)
        os.close(target_descriptor)
        target_descriptor = None
        try:
            os.link(temporary, target, follow_symlinks=False)
            linked = True
        except FileExistsError:
            linked = False
        temporary.unlink()
        _fsync_directory(parent)
        _verify_blob_file(target, upload)
        return target, linked
    except BaseException:
        if target_descriptor is not None:
            try:
                os.close(target_descriptor)
            except OSError:
                pass
        try:
            temporary.unlink()
        except OSError:
            pass
        if linked:
            try:
                target.unlink()
                _fsync_directory(parent)
            except OSError:
                pass
        raise
    finally:
        if source_descriptor is not None:
            os.close(source_descriptor)


def _blob_metadata(upload: _StagedUpload) -> dict[str, Any]:
    return {
        "sha256": upload.sha256,
        "stored_relpath": upload.stored_relpath,
        "suffix": upload.suffix,
        "mimetype": upload.mimetype,
        "size_bytes": upload.size_bytes,
        "width": upload.width,
        "height": upload.height,
    }


def _item_metadata(upload: _StagedUpload, *, sort_order: int) -> dict[str, Any]:
    return {
        "blob_sha256": upload.sha256,
        "original_name": upload.original_name,
        "sort_order": sort_order,
    }


def _compensate_created_blobs(
    *,
    db_path: Path,
    created: Sequence[tuple[_StagedUpload, Path]],
) -> list[str]:
    errors: list[str] = []
    for upload, path in reversed(created):
        try:
            if candidate_intake_store.candidate_intake_blob_is_referenced(
                db_path, upload.sha256
            ):
                continue
        except CandidateIntakeStoreError:
            pass
        try:
            _verify_blob_file(path, upload)
            path.unlink()
            _fsync_directory(path.parent)
            try:
                path.parent.rmdir()
            except OSError:
                pass
        except (CandidateUploadError, OSError) as exc:
            errors.append(str(exc))
    return errors


def _existing_items_are_safe(root: Path, batch: Mapping[str, object]) -> None:
    values = batch.get("items")
    if not isinstance(values, list) or not values:
        raise CandidateUploadError("幂等批次没有可验证的待整理图片。")
    for item in values:
        if (
            not isinstance(item, Mapping)
            or candidate_intake_store.safe_candidate_intake_source_path(root, item) is None
        ):
            raise CandidateUploadError("幂等批次引用的待整理图片缺失或已损坏。")


def _result(
    batch: Mapping[str, Any],
    *,
    operation_token: str,
    payload_hash: str,
    created_blob_count: int,
    asset_count: int,
) -> dict[str, Any]:
    created = int(batch.get("created") or 0)
    reused = int(batch.get("reused") or 0)
    items = [dict(item) for item in batch.get("items") or []]
    candidate_ids = list(batch.get("candidate_ids") or [])
    result = dict(batch)
    result.update(
        {
            "batch_id": str(batch["id"]),
            "operation_token": operation_token,
            "payload_hash": payload_hash,
            "created": created,
            "reused": reused,
            "created_batch_count": created,
            "reused_batch_count": reused,
            "asset_count": asset_count,
            "item_count": asset_count,
            "created_blob_count": created_blob_count,
            "reused_blob_count": asset_count - created_blob_count,
            "candidate_ids": candidate_ids,
            "items": items,
            "batch": dict(batch),
            "replay": bool(reused),
        }
    )
    return result


def save_candidate_intake_uploads(
    uploads: Sequence[object],
    *,
    db_path: str | os.PathLike[str],
    intake_root: str | os.PathLike[str],
    note: object,
    operation_token: object,
    user_id: int | None = None,
    temp_root: str | os.PathLike[str] | None = None,
    max_files: int = MAX_CANDIDATE_UPLOAD_FILES,
    max_file_bytes: int = MAX_CANDIDATE_UPLOAD_FILE_BYTES,
    max_total_bytes: int = MAX_CANDIDATE_UPLOAD_TOTAL_BYTES,
    log_saved_upload: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """Validate and atomically save one logical pending intake batch."""

    if isinstance(uploads, (str, bytes, bytearray)) or not isinstance(uploads, Sequence):
        raise CandidateUploadError("待整理图片必须以文件序列提交。")
    upload_list = list(uploads)
    if not upload_list or not any(
        str(getattr(upload, "filename", "") or "").strip() for upload in upload_list
    ):
        raise CandidateUploadError("请先上传至少一张待整理图片。")
    normalized_token = _operation_token(operation_token)
    normalized_note = _normalized_note(note)
    normalized_user_id = _user_id(user_id)
    file_limit = _limit(
        max_files,
        label="待整理图片文件数限制",
        hard_maximum=MAX_CANDIDATE_UPLOAD_FILES,
    )
    single_limit = _limit(
        max_file_bytes,
        label="待整理图片单文件大小限制",
        hard_maximum=MAX_CANDIDATE_UPLOAD_FILE_BYTES,
    )
    total_limit = _limit(
        max_total_bytes,
        label="待整理图片总大小限制",
        hard_maximum=MAX_CANDIDATE_UPLOAD_TOTAL_BYTES,
    )
    if len(upload_list) > file_limit:
        raise CandidateUploadError(f"待整理图片文件数超过 {file_limit} 个限制。")
    if log_saved_upload is not None and not callable(log_saved_upload):
        raise CandidateUploadError("待整理上传审计回调不可调用。")

    trusted_parent = _trusted_temp_parent(temp_root)
    try:
        with tempfile.TemporaryDirectory(
            prefix="candidate-intake-upload-",
            dir=str(trusted_parent) if trusted_parent is not None else None,
        ) as temporary_name:
            staging_root = Path(temporary_name)
            metadata = os.lstat(staging_root)
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                raise CandidateUploadError("待整理上传临时目录不安全。")
            os.chmod(staging_root, 0o700)
            staging_root = staging_root.resolve(strict=True)
            if trusted_parent is not None and staging_root.parent != trusted_parent:
                raise CandidateUploadError("待整理上传临时目录越过了 temp_root。")
            source_root = staging_root / "source"
            source_root.mkdir(mode=0o700)

            staged: list[_StagedUpload] = []
            total_bytes = 0
            for index, upload in enumerate(upload_list, start=1):
                item, total_bytes = _stage_upload(
                    upload,
                    index=index,
                    source_root=source_root,
                    bytes_before=total_bytes,
                    max_file_bytes=single_limit,
                    max_total_bytes=total_limit,
                )
                staged.append(item)

            digests = [item.sha256 for item in staged]
            if len(set(digests)) != len(digests):
                raise CandidateUploadError(
                    "同一请求包含内容完全重复的待整理图片；本次未保存任何内容。"
                )
            payload_hash = _payload_hash(
                staged, note=normalized_note, user_id=normalized_user_id
            )
            resolved_intake_root = _intake_root(intake_root)
            if (
                staging_root == resolved_intake_root
                or staging_root in resolved_intake_root.parents
                or resolved_intake_root in staging_root.parents
            ):
                raise CandidateUploadError("待整理上传临时目录必须与永久目录隔离。")

            blobs = [_blob_metadata(item) for item in staged]
            items = [
                _item_metadata(item, sort_order=index)
                for index, item in enumerate(staged)
            ]
            db = Path(db_path)
            created_files: list[tuple[_StagedUpload, Path]] = []
            with _intake_write_lock(resolved_intake_root):
                candidate_intake_store.ensure_candidate_intake_store(db)
                existing = candidate_intake_store.get_candidate_intake_batch_by_operation_token(
                    db, normalized_token
                )
                if existing is not None:
                    if str(existing.get("payload_hash") or "") != payload_hash:
                        raise CandidateUploadConflictError(
                            "operation_token 已用于另一组待整理上传内容。"
                        )
                    _existing_items_are_safe(resolved_intake_root, existing)
                else:
                    try:
                        for item in staged:
                            path, created = _materialize_blob(resolved_intake_root, item)
                            if created:
                                created_files.append((item, path))
                    except BaseException:
                        compensation_errors = _compensate_created_blobs(
                            db_path=db, created=created_files
                        )
                        if compensation_errors:
                            raise CandidateUploadError(
                                "待整理 blob 写入失败且补偿未完全成功。"
                            )
                        raise

                try:
                    batch = candidate_intake_store.save_candidate_intake_batch(
                        db,
                        batch_id=str(uuid.uuid4()),
                        operation_token=normalized_token,
                        payload_hash=payload_hash,
                        note=normalized_note,
                        user_id=normalized_user_id,
                        blobs=blobs,
                        items=items,
                    )
                except BaseException:
                    compensation_errors = _compensate_created_blobs(
                        db_path=db, created=created_files
                    )
                    if compensation_errors:
                        raise CandidateUploadError(
                            "待整理批次保存失败且 blob 补偿未完全成功。"
                        )
                    raise

            result = _result(
                batch,
                operation_token=normalized_token,
                payload_hash=payload_hash,
                created_blob_count=len(created_files),
                asset_count=len(staged),
            )
            if log_saved_upload is not None and result["created"]:
                for item in staged:
                    try:
                        log_saved_upload(
                            item.path,
                            field_name="待整理候选图片",
                            original_name=item.original_name,
                        )
                    except Exception:
                        pass
            return result
    except CandidateUploadError:
        raise
    except CandidateIntakeConflictError as exc:
        raise CandidateUploadConflictError(str(exc)) from exc
    except CandidateIntakeStoreError as exc:
        raise CandidateUploadError(str(exc)) from exc
    except Exception as exc:
        raise CandidateUploadError(f"待整理上传处理失败：{exc}") from exc


def import_candidate_uploads(*_args: object, **_kwargs: object) -> dict[str, Any]:
    """Fail-closed compatibility shim for the retired direct-import service."""

    raise CandidateUploadError(
        "直接创建已分类候选的上传接口已停用；请改用待整理上传区。"
    )


save_candidate_uploads = save_candidate_intake_uploads
upload_candidate_images = save_candidate_intake_uploads


__all__ = [
    "CandidateUploadConflictError",
    "CandidateUploadError",
    "MAX_CANDIDATE_UPLOAD_FILES",
    "MAX_CANDIDATE_UPLOAD_FILE_BYTES",
    "MAX_CANDIDATE_UPLOAD_IMAGE_PIXELS",
    "MAX_CANDIDATE_UPLOAD_NOTE_LENGTH",
    "MAX_CANDIDATE_UPLOAD_REQUEST_BYTES",
    "MAX_CANDIDATE_UPLOAD_TOTAL_BYTES",
    "import_candidate_uploads",
    "save_candidate_intake_uploads",
    "save_candidate_uploads",
    "upload_candidate_images",
]
