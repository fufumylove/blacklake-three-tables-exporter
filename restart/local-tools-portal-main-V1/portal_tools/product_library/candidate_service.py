from __future__ import annotations

"""Create a formal product from an image-first candidate, without mutating it.

The promotion operation intentionally owns a second copy of every selected
image.  Candidate blobs remain immutable source material; product deletion or
asset cleanup therefore cannot remove the candidate's image.

Database writes for the product, product assets, candidate link and candidate
status are committed in one SQLite transaction.  File copies are prepared
before that transaction under deterministic, operation-owned paths.  An
append-only-ish operation journal makes a repeated request idempotent and lets
an interrupted request resume without guessing which files it owned.
"""

import fcntl
import hashlib
import json
import mimetypes
import os
import secrets
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Sequence

from portal_tools.product_library.candidate_store import ensure_candidate_store
from product_library_store import DEFAULT_PUBLIC_FIELDS, ensure_store


PROMOTABLE_STAGES = {"sampling", "shipped"}
MAX_SELECTED_ASSETS = 100
_IMAGE_SUFFIXES = {
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}


class CandidatePromotionError(RuntimeError):
    """Base error for a candidate-to-product promotion."""


class CandidatePromotionNotFoundError(CandidatePromotionError):
    """The candidate, selected image, or category does not exist."""


class CandidatePromotionConflictError(CandidatePromotionError):
    """The operation token, keycode, or candidate state conflicts."""


class CandidatePromotionRecoveryError(CandidatePromotionError):
    """Existing state cannot be safely adopted or overwritten."""


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(db_path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        yield connection
    finally:
        connection.close()


@contextmanager
def _operation_lock(product_asset_root: Path) -> Iterator[None]:
    lock_directory = product_asset_root / ".candidate-promotion-locks"
    lock_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_symlink_components(product_asset_root, lock_directory)
    lock_path = lock_directory / "promotion-v1.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_object(value: object) -> dict[str, Any]:
    try:
        result = json.loads(str(value or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        result = {}
    return result if isinstance(result, dict) else {}


def _json_list(value: object) -> list[Any]:
    try:
        result = json.loads(str(value or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        result = []
    return result if isinstance(result, list) else []


def _text(value: object, *, label: str, required: bool = False, limit: int) -> str:
    normalized = " ".join(str(value or "").strip().split())
    if required and not normalized:
        raise ValueError(f"{label}不能为空。")
    if len(normalized) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符。")
    return normalized


def _candidate_id(value: object) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("候选素材 ID 必须是 UUID。") from exc


def _operation_token(value: object) -> str:
    return _text(value, label="操作令牌", required=True, limit=160)


def _stage(value: object) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        normalized = "sampling"
    else:
        normalized = str(value).strip().lower()
    if normalized not in PROMOTABLE_STAGES:
        raise ValueError("正式产品阶段只能是“打样中”或“已出货”。")
    return normalized


def _user_id(value: object | None) -> int | None:
    if value in (None, ""):
        return None
    normalized = int(value)
    if normalized < 1:
        raise ValueError("用户编号无效。")
    return normalized


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _safe_relative_path(value: object, *, label: str) -> PurePosixPath:
    text = str(value or "").strip()
    if not text or "\\" in text:
        raise CandidatePromotionRecoveryError(f"{label}无效。")
    relative = PurePosixPath(text)
    if relative.is_absolute() or any(
        part in {"", ".", ".."} for part in relative.parts
    ):
        raise CandidatePromotionRecoveryError(f"{label}无效。")
    return relative


def _existing_root(path: Path, *, label: str) -> Path:
    value = Path(path)
    if not value.is_absolute():
        raise ValueError(f"{label}必须是绝对路径。")
    try:
        metadata = value.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"{label}不存在。") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(f"{label}必须是非符号链接目录。")
    return value.resolve(strict=True)


def _product_root(path: Path) -> Path:
    value = Path(path)
    if not value.is_absolute():
        raise ValueError("正式产品附件根目录必须是绝对路径。")
    value.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = value.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("正式产品附件根目录必须是非符号链接目录。")
    return value.resolve(strict=True)


def _reject_symlink_components(root: Path, path: Path) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise CandidatePromotionRecoveryError("附件路径越过了授权根目录。") from exc
    current = root
    if current.is_symlink():
        raise CandidatePromotionRecoveryError("附件根目录不能是符号链接。")
    for part in relative.parts:
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode):
            raise CandidatePromotionRecoveryError("附件路径不能经过符号链接。")


def _source_file(root: Path, asset: Mapping[str, Any]) -> Path:
    relative = _safe_relative_path(asset.get("stored_relpath"), label="候选素材路径")
    path = root.joinpath(*relative.parts)
    _reject_symlink_components(root, path)
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise CandidatePromotionRecoveryError("候选素材原图不存在。") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise CandidatePromotionRecoveryError("候选素材原图必须是普通文件。")
    expected_size = int(asset.get("size_bytes") or 0)
    if expected_size < 1 or metadata.st_size != expected_size:
        raise CandidatePromotionRecoveryError("候选素材原图大小与资料库记录不一致。")
    digest, size = _sha256_file(path)
    if digest != str(asset.get("blob_sha256") or "").lower() or size != expected_size:
        raise CandidatePromotionRecoveryError("候选素材原图 SHA-256 校验失败。")
    return path


def _validate_product_file(
    path: Path, *, expected_sha256: str, expected_size: int
) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise CandidatePromotionRecoveryError("正式产品图片副本不存在。") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise CandidatePromotionRecoveryError("正式产品图片副本不是普通文件。")
    if metadata.st_size != expected_size:
        raise CandidatePromotionRecoveryError("正式产品图片副本大小不一致。")
    digest, size = _sha256_file(path)
    if digest != expected_sha256 or size != expected_size:
        raise CandidatePromotionRecoveryError("正式产品图片副本 SHA-256 校验失败。")


def _normalized_asset_ids(value: Sequence[object] | None) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes, bytearray)):
        raise ValueError("选择的候选图片编号必须是列表。")
    result: list[int] = []
    seen: set[int] = set()
    for raw in value:
        asset_id = int(raw)
        if asset_id < 1 or asset_id in seen:
            raise ValueError("选择的候选图片编号无效或重复。")
        seen.add(asset_id)
        result.append(asset_id)
    if not result:
        raise ValueError("至少需要选择一张候选图片。")
    if len(result) > MAX_SELECTED_ASSETS:
        raise ValueError(f"一次最多选择 {MAX_SELECTED_ASSETS} 张候选图片。")
    return result


def _load_candidate_assets(
    connection: sqlite3.Connection,
    *,
    candidate_id: str,
    selected_asset_ids: Sequence[int] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    item = connection.execute(
        "SELECT * FROM candidate_items WHERE id = ?", (candidate_id,)
    ).fetchone()
    if item is None:
        raise CandidatePromotionNotFoundError("候选素材不存在。")
    candidate = dict(item)
    rows = connection.execute(
        """
        SELECT a.id, a.candidate_id, a.blob_sha256, a.asset_role,
               a.original_name, a.sort_order, b.stored_relpath,
               b.mimetype, b.size_bytes, b.width, b.height
        FROM candidate_item_assets a
        JOIN candidate_blobs b ON b.sha256 = a.blob_sha256
        WHERE a.candidate_id = ?
        ORDER BY a.sort_order, a.id
        """,
        (candidate_id,),
    ).fetchall()
    available = {int(row["id"]): dict(row) for row in rows}
    if selected_asset_ids is None:
        selected = [dict(row) for row in rows]
    else:
        missing = [
            asset_id for asset_id in selected_asset_ids if asset_id not in available
        ]
        if missing:
            raise CandidatePromotionNotFoundError("选择的图片不属于这个候选素材。")
        selected = [available[asset_id] for asset_id in selected_asset_ids]
    if not selected:
        raise CandidatePromotionNotFoundError("候选素材没有可用于正式产品的图片。")
    for asset in selected:
        mimetype = str(asset.get("mimetype") or "").strip().lower()
        suffix = PurePosixPath(str(asset.get("stored_relpath") or "")).suffix.lower()
        if not mimetype.startswith("image/") or suffix not in _IMAGE_SUFFIXES:
            raise CandidatePromotionConflictError(
                "正式产品只能选择常见图片格式的候选素材。"
            )
    return candidate, selected


def _resolve_category(connection: sqlite3.Connection, value: object) -> dict[str, Any]:
    if isinstance(value, bool):
        raise ValueError("产品品类无效。")
    if isinstance(value, int):
        row = connection.execute(
            "SELECT * FROM product_categories WHERE id = ? AND is_active = 1", (value,)
        ).fetchone()
        if row is None:
            raise CandidatePromotionNotFoundError("产品品类不存在。")
        return dict(row)
    needle = _text(value, label="产品品类", required=True, limit=120).casefold()
    matches: list[dict[str, Any]] = []
    for row in connection.execute(
        "SELECT * FROM product_categories WHERE is_active = 1 ORDER BY id"
    ).fetchall():
        item = dict(row)
        names = {str(item.get("name") or "").strip().casefold()}
        names.update(
            str(alias or "").strip().casefold()
            for alias in _json_list(item.get("aliases_json"))
            if str(alias or "").strip()
        )
        if needle in names:
            matches.append(item)
    if not matches:
        raise CandidatePromotionNotFoundError("产品品类不存在。")
    if len(matches) > 1:
        raise CandidatePromotionConflictError("产品品类别名存在歧义，请改用品类编号。")
    return matches[0]


def _request_snapshot(
    *,
    candidate: Mapping[str, Any],
    assets: Sequence[Mapping[str, Any]],
    keycode: str,
    name: str,
    name_en: str,
    barcode: str,
    material: str,
    price: str,
    category_id: int,
    stage: str,
    user_id: int | None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "candidate_id": str(candidate["id"]),
        "candidate_content_hash": str(candidate.get("content_hash") or "").lower(),
        "keycode": keycode,
        "name": name,
        "name_en": name_en,
        "barcode": barcode,
        "material": material,
        "price": price,
        "category_id": int(category_id),
        "stage": stage,
        "user_id": user_id,
        "assets": [
            {
                "candidate_asset_id": int(asset["id"]),
                "sha256": str(asset["blob_sha256"]).lower(),
                "size_bytes": int(asset["size_bytes"]),
                "mimetype": str(asset.get("mimetype") or ""),
                "original_name": str(asset.get("original_name") or ""),
            }
            for asset in assets
        ],
    }


def _request_hash(snapshot: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(snapshot).encode("utf-8")).hexdigest()


def _operation_row(connection: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM candidate_promotion_operations WHERE operation_token = ?",
        (token,),
    ).fetchone()


def _start_or_resume_operation(
    db_path: Path,
    *,
    token: str,
    request_hash: str,
    request_json: str,
    candidate_id: str,
    user_id: int | None,
) -> dict[str, Any]:
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = _operation_row(connection, token)
        if row is None:
            now = time.time()
            connection.execute(
                """
                INSERT INTO candidate_promotion_operations (
                    operation_token, request_hash, request_json, candidate_id,
                    status, created_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'started', ?, ?, ?)
                """,
                (token, request_hash, request_json, candidate_id, user_id, now, now),
            )
            row = _operation_row(connection, token)
        if row is None:
            raise RuntimeError("候选转正式产品操作日志创建失败。")
        operation = dict(row)
        if str(operation["request_hash"]) != request_hash:
            raise CandidatePromotionConflictError("这个操作令牌已用于另一组产品资料。")
        if str(operation["candidate_id"]) != candidate_id:
            raise CandidatePromotionConflictError("这个操作令牌已用于其他候选素材。")
        if str(operation["status"]) != "completed" and operation.get(
            "product_id"
        ) not in (None, 0, ""):
            connection.execute(
                """
                UPDATE candidate_promotion_operations
                SET status = 'recovery_required',
                    error_message = ?, updated_at = ?
                WHERE operation_token = ?
                """,
                ("未完成操作异常包含正式产品编号，禁止自动接续。", time.time(), token),
            )
            connection.commit()
            raise CandidatePromotionRecoveryError(
                "未完成操作异常包含正式产品编号，需要人工核对。"
            )
        if str(operation["status"]) == "recovery_required":
            raise CandidatePromotionRecoveryError(
                "该操作检测到无法安全接续的状态，需要人工核对，系统不会覆盖。"
            )
        connection.commit()
        return operation


def _record_files_ready(
    db_path: Path,
    *,
    token: str,
    request_hash: str,
    copied_files: Sequence[Mapping[str, Any]],
) -> None:
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = _operation_row(connection, token)
        if row is None or str(row["request_hash"]) != request_hash:
            raise CandidatePromotionConflictError("操作日志在复制图片期间发生了变化。")
        if str(row["status"]) == "completed":
            connection.commit()
            return
        if str(row["status"]) == "recovery_required":
            raise CandidatePromotionRecoveryError("该操作需要人工恢复。")
        connection.execute(
            """
            UPDATE candidate_promotion_operations
            SET status = 'files_ready', copied_files_json = ?,
                error_message = '', updated_at = ?
            WHERE operation_token = ?
            """,
            (_canonical_json(list(copied_files)), time.time(), token),
        )
        connection.commit()


def _record_failure(
    db_path: Path,
    *,
    token: str,
    request_hash: str,
    error: BaseException,
) -> None:
    try:
        with _connect(db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = _operation_row(connection, token)
            if (
                row is not None
                and str(row["request_hash"]) == request_hash
                and str(row["status"]) != "completed"
            ):
                status_value = (
                    "recovery_required"
                    if isinstance(error, CandidatePromotionRecoveryError)
                    else "failed"
                )
                connection.execute(
                    """
                    UPDATE candidate_promotion_operations
                    SET status = ?, error_message = ?, updated_at = ?
                    WHERE operation_token = ?
                    """,
                    (status_value, str(error)[:1000], time.time(), token),
                )
                connection.commit()
    except Exception:
        # Never obscure the original failure.  A surviving 'started' row is a
        # supported crash-recovery state and will be checked on the next call.
        return


def _destination_records(
    *,
    operation_token: str,
    assets: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    operation_directory = hashlib.sha256(operation_token.encode("utf-8")).hexdigest()[
        :32
    ]
    records: list[dict[str, Any]] = []
    for index, asset in enumerate(assets):
        source_suffix = PurePosixPath(str(asset["stored_relpath"])).suffix.lower()
        guessed_suffix = (
            mimetypes.guess_extension(str(asset.get("mimetype") or "")) or ""
        )
        suffix = (
            source_suffix
            if source_suffix in _IMAGE_SUFFIXES
            else guessed_suffix.lower()
        )
        if suffix == ".jpe":
            suffix = ".jpg"
        if suffix not in _IMAGE_SUFFIXES:
            raise CandidatePromotionConflictError("候选图片格式不支持正式产品复制。")
        digest = str(asset["blob_sha256"]).lower()
        relative = PurePosixPath(
            "candidate-promotions",
            operation_directory,
            f"{index + 1:03d}-{digest}{suffix}",
        )
        records.append(
            {
                "candidate_asset_id": int(asset["id"]),
                "stored_relpath": relative.as_posix(),
                "sha256": digest,
                "size_bytes": int(asset["size_bytes"]),
                "mimetype": str(asset.get("mimetype") or ""),
                "original_name": str(asset.get("original_name") or "")[:255],
                "sort_order": index,
            }
        )
    return records


def _install_copy(
    *,
    source: Path,
    product_root: Path,
    record: Mapping[str, Any],
) -> None:
    relative = _safe_relative_path(record["stored_relpath"], label="正式产品图片路径")
    destination = product_root.joinpath(*relative.parts)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_symlink_components(product_root, destination.parent)
    expected_sha256 = str(record["sha256"])
    expected_size = int(record["size_bytes"])
    try:
        if destination.resolve(strict=False) == source.resolve(strict=True):
            raise CandidatePromotionRecoveryError(
                "候选原图与正式产品图片路径相同，不能共享可删除文件。"
            )
    except OSError as exc:
        raise CandidatePromotionRecoveryError("无法安全解析图片复制路径。") from exc
    if destination.exists() or destination.is_symlink():
        _reject_symlink_components(product_root, destination)
        try:
            if os.path.samefile(source, destination):
                raise CandidatePromotionRecoveryError(
                    "候选原图与正式产品图片共享同一文件，拒绝晋级。"
                )
        except FileNotFoundError as exc:
            raise CandidatePromotionRecoveryError("图片副本在校验期间消失。") from exc
        _validate_product_file(
            destination,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
        return

    temporary = destination.parent / f".{destination.name}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    digest = hashlib.sha256()
    size = 0
    try:
        with source.open("rb") as source_handle, os.fdopen(
            descriptor, "wb", closefd=True
        ) as target:
            descriptor = -1
            while True:
                chunk = source_handle.read(1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            target.flush()
            os.fsync(target.fileno())
        if digest.hexdigest() != expected_sha256 or size != expected_size:
            raise CandidatePromotionRecoveryError("复制期间候选原图内容发生变化。")
        try:
            os.link(temporary, destination)
        except FileExistsError:
            _reject_symlink_components(product_root, destination)
            _validate_product_file(
                destination,
                expected_sha256=expected_sha256,
                expected_size=expected_size,
            )
        else:
            directory_descriptor = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    _validate_product_file(
        destination,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
    )
    if os.path.samefile(source, destination):
        raise CandidatePromotionRecoveryError(
            "候选原图与正式产品图片共享同一文件，拒绝晋级。"
        )


def _new_public_token(connection: sqlite3.Connection) -> str:
    for _ in range(50):
        token = secrets.token_urlsafe(18).rstrip("=")
        if (
            connection.execute(
                "SELECT 1 FROM products WHERE public_token = ?", (token,)
            ).fetchone()
            is None
        ):
            return token
    raise RuntimeError("无法生成唯一的公开资料 token。")


def _product_payload(
    connection: sqlite3.Connection, product_id: int
) -> dict[str, Any] | None:
    row = connection.execute(
        """
        SELECT p.id, p.keycode, p.barcode, p.name_zh, p.name_en, p.material,
               p.price, p.lifecycle_status, p.category_id, p.category_source,
               c.name AS category_name, p.public_token, p.public_fields_json,
               p.is_active, p.created_by_user_id, p.updated_by_user_id,
               p.created_at, p.updated_at
        FROM products p
        LEFT JOIN product_categories c ON c.id = p.category_id
        WHERE p.id = ?
        """,
        (product_id,),
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["id"] = int(result["id"])
    result["is_active"] = bool(result.get("is_active"))
    result["category_id"] = (
        int(result["category_id"]) if result.get("category_id") is not None else None
    )
    result["public_fields"] = _json_list(result.get("public_fields_json"))
    return result


def _completed_payload(
    connection: sqlite3.Connection,
    *,
    operation: Mapping[str, Any],
    product_root: Path,
) -> dict[str, Any]:
    product_id = int(operation.get("product_id") or 0)
    if product_id < 1:
        raise CandidatePromotionRecoveryError("已完成操作缺少正式产品编号。")
    product = _product_payload(connection, product_id)
    if product is None:
        raise CandidatePromotionRecoveryError("已完成操作对应的正式产品不存在。")
    request = _json_object(operation.get("request_json"))
    expected_product = {
        "keycode": request.get("keycode"),
        "barcode": request.get("barcode"),
        "name_zh": request.get("name"),
        "name_en": request.get("name_en"),
        "material": request.get("material"),
        "price": request.get("price"),
        "lifecycle_status": request.get("stage"),
        "category_id": request.get("category_id"),
        "category_source": "manual",
    }
    actual_product = {key: product.get(key) for key in expected_product}
    if actual_product != expected_product:
        raise CandidatePromotionRecoveryError(
            "正式产品资料已变化，拒绝把重试当作原操作成功。"
        )
    candidate_id = str(operation["candidate_id"])
    link = connection.execute(
        """
        SELECT * FROM candidate_product_links
        WHERE candidate_id = ? AND product_id = ? AND link_type = 'promoted'
        """,
        (candidate_id, product_id),
    ).fetchone()
    candidate = connection.execute(
        "SELECT status FROM candidate_items WHERE id = ?", (candidate_id,)
    ).fetchone()
    if link is None or candidate is None or str(candidate["status"]) != "promoted":
        raise CandidatePromotionRecoveryError("候选素材与正式产品的晋级关联不完整。")
    copied_files = _json_list(operation.get("copied_files_json"))
    assets = connection.execute(
        """
        SELECT id, product_id, asset_type, original_name, stored_relpath,
               mimetype, size_bytes, sha256, sort_order, uploaded_by_user_id,
               created_at
        FROM product_assets WHERE product_id = ?
        ORDER BY sort_order, id
        """,
        (product_id,),
    ).fetchall()
    if len(assets) != len(copied_files):
        raise CandidatePromotionRecoveryError("正式产品图片记录数量已变化。")
    expected_asset_snapshots = [
        {
            "stored_relpath": str(item.get("stored_relpath") or ""),
            "sha256": str(item.get("sha256") or ""),
            "size_bytes": int(item.get("size_bytes") or 0),
            "mimetype": str(item.get("mimetype") or ""),
            "original_name": str(item.get("original_name") or ""),
            "sort_order": int(item.get("sort_order") or 0),
        }
        for item in copied_files
    ]
    actual_asset_snapshots = [
        {
            "stored_relpath": str(row["stored_relpath"] or ""),
            "sha256": str(row["sha256"] or ""),
            "size_bytes": int(row["size_bytes"] or 0),
            "mimetype": str(row["mimetype"] or ""),
            "original_name": str(row["original_name"] or ""),
            "sort_order": int(row["sort_order"] or 0),
        }
        for row in assets
    ]
    if actual_asset_snapshots != expected_asset_snapshots:
        raise CandidatePromotionRecoveryError("正式产品图片记录已变化。")
    for record in copied_files:
        relative = _safe_relative_path(
            record.get("stored_relpath"), label="正式产品图片路径"
        )
        path = product_root.joinpath(*relative.parts)
        _reject_symlink_components(product_root, path)
        _validate_product_file(
            path,
            expected_sha256=str(record.get("sha256") or ""),
            expected_size=int(record.get("size_bytes") or 0),
        )
    return {
        "operation_token": str(operation["operation_token"]),
        "status": "completed",
        "candidate_id": candidate_id,
        "product_id": product_id,
        "product": product,
        "assets": [dict(row) for row in assets],
        "candidate_link": dict(link),
        "reused": True,
    }


def _checkpoint(_name: str) -> None:
    """Private deterministic failure seam used by focused transaction tests."""


def ensure_candidate_promotion_store(db_path: Path) -> Path:
    """Install only the additive promotion journal in the product-library DB."""

    path = Path(db_path)
    ensure_store(path)
    ensure_candidate_store(path)
    with _connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_promotion_operations (
                operation_token TEXT PRIMARY KEY COLLATE NOCASE,
                request_hash TEXT NOT NULL,
                request_json TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'started'
                    CHECK(status IN ('started', 'files_ready', 'completed',
                                     'failed', 'recovery_required')),
                product_id INTEGER,
                copied_files_json TEXT NOT NULL DEFAULT '[]',
                result_json TEXT NOT NULL DEFAULT '{}',
                error_message TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_promotion_product
            ON candidate_promotion_operations(product_id) WHERE product_id IS NOT NULL
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_candidate_promotion_candidate
            ON candidate_promotion_operations(candidate_id, created_at)
            """
        )
    return path


def get_candidate_promotion_operation(
    db_path: Path, operation_token: object
) -> dict[str, Any] | None:
    """Return the journal entry without changing product or candidate data."""

    ensure_candidate_promotion_store(Path(db_path))
    token = _operation_token(operation_token)
    with _connect(Path(db_path)) as connection:
        row = _operation_row(connection, token)
    if row is None:
        return None
    result = dict(row)
    result["request"] = _json_object(result.pop("request_json", "{}"))
    result["copied_files"] = _json_list(result.pop("copied_files_json", "[]"))
    result["result"] = _json_object(result.pop("result_json", "{}"))
    return result


def promote_candidate_to_product(
    db_path: Path,
    *,
    candidate_asset_root: Path,
    product_asset_root: Path,
    candidate_id: object,
    operation_token: object,
    keycode: object,
    name: object,
    barcode: object = "",
    material: object = "",
    price: object = "",
    category: object,
    stage: object = "sampling",
    selected_asset_ids: Sequence[object] | None = None,
    name_en: object = "",
    user_id: object | None = None,
) -> dict[str, Any]:
    """Create one formal product from selected candidate images.

    ``operation_token`` is mandatory and identifies the complete request.  A
    retry with the same token and exactly the same request returns the original
    product; reusing the token with different data is rejected.  The function
    never updates an existing keycode and never deletes a candidate blob.
    """

    database = ensure_candidate_promotion_store(Path(db_path))
    source_root = _existing_root(Path(candidate_asset_root), label="候选素材根目录")
    target_root = _product_root(Path(product_asset_root))
    normalized_candidate_id = _candidate_id(candidate_id)
    normalized_token = _operation_token(operation_token)
    normalized_keycode = _text(keycode, label="keycode", required=True, limit=120)
    normalized_name = _text(name, label="产品名称", required=True, limit=240)
    normalized_name_en = _text(name_en, label="英文品名", limit=240)
    normalized_barcode = _text(barcode, label="产品条码", limit=120)
    normalized_material = _text(material, label="材质", limit=240)
    normalized_price = _text(price, label="售价", limit=120)
    normalized_stage = _stage(stage)
    normalized_user_id = _user_id(user_id)
    normalized_asset_ids = _normalized_asset_ids(selected_asset_ids)

    with _operation_lock(target_root):
        with _connect(database) as connection:
            candidate, assets = _load_candidate_assets(
                connection,
                candidate_id=normalized_candidate_id,
                selected_asset_ids=normalized_asset_ids,
            )
            category_row = _resolve_category(connection, category)
        for asset in assets:
            _source_file(source_root, asset)
        snapshot = _request_snapshot(
            candidate=candidate,
            assets=assets,
            keycode=normalized_keycode,
            name=normalized_name,
            name_en=normalized_name_en,
            barcode=normalized_barcode,
            material=normalized_material,
            price=normalized_price,
            category_id=int(category_row["id"]),
            stage=normalized_stage,
            user_id=normalized_user_id,
        )
        request_json = _canonical_json(snapshot)
        digest = _request_hash(snapshot)
        operation = _start_or_resume_operation(
            database,
            token=normalized_token,
            request_hash=digest,
            request_json=request_json,
            candidate_id=normalized_candidate_id,
            user_id=normalized_user_id,
        )
        canonical_token = str(operation["operation_token"])
        if str(operation["status"]) == "completed":
            with _connect(database) as connection:
                return _completed_payload(
                    connection, operation=operation, product_root=target_root
                )

        if str(candidate.get("status") or "") != "active":
            conflict = CandidatePromotionConflictError(
                "候选素材已晋级或归档，不能再次新建产品。"
            )
            _record_failure(
                database, token=canonical_token, request_hash=digest, error=conflict
            )
            raise conflict

        copied_files = _destination_records(
            operation_token=canonical_token,
            assets=assets,
        )
        try:
            for asset, record in zip(assets, copied_files, strict=True):
                source = _source_file(source_root, asset)
                _install_copy(source=source, product_root=target_root, record=record)
            _record_files_ready(
                database,
                token=canonical_token,
                request_hash=digest,
                copied_files=copied_files,
            )
            _checkpoint("after_files_ready")

            with _connect(database) as connection:
                connection.execute("BEGIN IMMEDIATE")
                current_row = _operation_row(connection, canonical_token)
                if current_row is None or str(current_row["request_hash"]) != digest:
                    raise CandidatePromotionConflictError(
                        "操作日志在提交期间发生了变化。"
                    )
                if str(current_row["status"]) == "completed":
                    connection.commit()
                    return _completed_payload(
                        connection,
                        operation=dict(current_row),
                        product_root=target_root,
                    )
                if str(current_row["status"]) == "recovery_required":
                    raise CandidatePromotionRecoveryError("该操作需要人工恢复。")
                current_candidate = connection.execute(
                    "SELECT * FROM candidate_items WHERE id = ?",
                    (normalized_candidate_id,),
                ).fetchone()
                if current_candidate is None:
                    raise CandidatePromotionNotFoundError("候选素材不存在。")
                if str(current_candidate["status"]) != "active":
                    raise CandidatePromotionConflictError(
                        "候选素材已晋级或归档，不能再次新建产品。"
                    )
                if (
                    connection.execute(
                        "SELECT 1 FROM candidate_product_links WHERE candidate_id = ? LIMIT 1",
                        (normalized_candidate_id,),
                    ).fetchone()
                    is not None
                ):
                    raise CandidatePromotionRecoveryError(
                        "候选素材仍为 active 但已存在正式产品关联，需要人工核对。"
                    )
                current_category = connection.execute(
                    "SELECT id FROM product_categories WHERE id = ? AND is_active = 1",
                    (int(category_row["id"]),),
                ).fetchone()
                if current_category is None:
                    raise CandidatePromotionNotFoundError("产品品类不存在或已停用。")
                if (
                    connection.execute(
                        "SELECT 1 FROM products WHERE keycode = ?",
                        (normalized_keycode,),
                    ).fetchone()
                    is not None
                ):
                    raise CandidatePromotionConflictError(
                        "这个 keycode 已经存在，候选晋级不会覆盖或重新启用现有产品。"
                    )
                now = time.time()
                cursor = connection.execute(
                    """
                    INSERT INTO products (
                        keycode, barcode, name_zh, name_en, material, price,
                        lifecycle_status, category_id, category_source,
                        public_token, public_fields_json, is_active,
                        created_by_user_id, updated_by_user_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?, 1, ?, ?, ?, ?)
                    """,
                    (
                        normalized_keycode,
                        normalized_barcode,
                        normalized_name,
                        normalized_name_en,
                        normalized_material,
                        normalized_price,
                        normalized_stage,
                        int(category_row["id"]),
                        _new_public_token(connection),
                        _canonical_json(DEFAULT_PUBLIC_FIELDS),
                        normalized_user_id,
                        normalized_user_id,
                        now,
                        now,
                    ),
                )
                product_id = int(cursor.lastrowid)
                connection.execute(
                    """
                    INSERT INTO product_search_profiles (
                        product_id, index_status, error_message
                    ) VALUES (?, 'pending', '')
                    """,
                    (product_id,),
                )
                _checkpoint("after_product_insert")
                asset_rows: list[dict[str, Any]] = []
                for record in copied_files:
                    asset_cursor = connection.execute(
                        """
                        INSERT INTO product_assets (
                            product_id, asset_type, original_name, stored_relpath,
                            mimetype, size_bytes, sha256, import_batch_id,
                            sort_order, uploaded_by_user_id, created_at
                        ) VALUES (?, 'image', ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                        """,
                        (
                            product_id,
                            record["original_name"],
                            record["stored_relpath"],
                            record["mimetype"],
                            record["size_bytes"],
                            record["sha256"],
                            record["sort_order"],
                            normalized_user_id,
                            now,
                        ),
                    )
                    asset_row = connection.execute(
                        "SELECT * FROM product_assets WHERE id = ?",
                        (int(asset_cursor.lastrowid),),
                    ).fetchone()
                    if asset_row is None:
                        raise RuntimeError("正式产品图片记录创建失败。")
                    asset_rows.append(dict(asset_row))
                link_cursor = connection.execute(
                    """
                    INSERT INTO candidate_product_links (
                        candidate_id, product_id, link_type,
                        created_by_user_id, created_at
                    ) VALUES (?, ?, 'promoted', ?, ?)
                    """,
                    (normalized_candidate_id, product_id, normalized_user_id, now),
                )
                updated = connection.execute(
                    """
                    UPDATE candidate_items
                    SET status = 'promoted', promoted_at = ?,
                        updated_by_user_id = ?, updated_at = ?
                    WHERE id = ? AND status = 'active'
                    """,
                    (now, normalized_user_id, now, normalized_candidate_id),
                )
                if int(updated.rowcount or 0) != 1:
                    raise CandidatePromotionConflictError(
                        "候选素材状态已变化，晋级已取消。"
                    )
                product = _product_payload(connection, product_id)
                link = connection.execute(
                    "SELECT * FROM candidate_product_links WHERE id = ?",
                    (int(link_cursor.lastrowid),),
                ).fetchone()
                if product is None or link is None:
                    raise RuntimeError("候选晋级结果读取失败。")
                result_summary = {
                    "candidate_id": normalized_candidate_id,
                    "product_id": product_id,
                    "asset_ids": [int(row["id"]) for row in asset_rows],
                }
                connection.execute(
                    """
                    UPDATE candidate_promotion_operations
                    SET status = 'completed', product_id = ?,
                        copied_files_json = ?, result_json = ?,
                        error_message = '', updated_at = ?, completed_at = ?
                    WHERE operation_token = ? AND request_hash = ?
                    """,
                    (
                        product_id,
                        _canonical_json(copied_files),
                        _canonical_json(result_summary),
                        now,
                        now,
                        canonical_token,
                        digest,
                    ),
                )
                connection.commit()
                return {
                    "operation_token": canonical_token,
                    "status": "completed",
                    "candidate_id": normalized_candidate_id,
                    "product_id": product_id,
                    "product": product,
                    "assets": asset_rows,
                    "candidate_link": dict(link),
                    "reused": False,
                }
        except sqlite3.IntegrityError as exc:
            error = CandidatePromotionConflictError(
                "候选晋级与现有 keycode、图片或关联记录冲突，未覆盖任何正式产品。"
            )
            _record_failure(
                database, token=canonical_token, request_hash=digest, error=error
            )
            raise error from exc
        except Exception as exc:
            _record_failure(
                database, token=canonical_token, request_hash=digest, error=exc
            )
            raise


# Friendly aliases for callers that use shorter promotion wording.
promote_candidate = promote_candidate_to_product
create_product_from_candidate = promote_candidate_to_product
