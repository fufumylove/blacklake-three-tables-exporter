"""Single-current-version storage for the Kingdee complete product export."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import shutil
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

from .service import (
    ProductCatalog,
    ProductImportConversionError,
    ProductImportConversionResult,
    PurchaseOrderReferenceIndex,
    convert_bom,
    read_product_catalog,
    read_purchase_order_references,
)


CURRENT_CATALOG_FILENAME = "current_product_list.xlsx"
CURRENT_METADATA_FILENAME = "current_product_list.json"
CURRENT_PURCHASE_ORDER_FILENAME = "current_purchase_orders.xlsx"
CURRENT_PURCHASE_ORDER_METADATA_FILENAME = "current_purchase_orders.json"
CURRENT_METADATA_SCHEMA_VERSION = 2
UPDATE_LOCK_FILENAME = ".source-update.lock"
PENDING_UPDATE_FILENAME = ".source-update.pending.json"
PENDING_UPDATE_SCHEMA_VERSION = 1
SHANGHAI_TIMEZONE = ZoneInfo("Asia/Shanghai")
BARCODE_SEQUENCE_FILENAME = "barcode_sequence.json"
ORPHANED_UPDATE_PATTERNS = (
    ".incoming-catalog-*.xlsx",
    ".incoming-purchase-orders-*.xlsx",
    ".atomic-.source-update.pending.json-*",
    ".atomic-current_product_list.json-*",
    ".atomic-current_purchase_orders.json-*",
)


@dataclass(frozen=True)
class CatalogUpdateRecord:
    source_name: str
    updated_at: str
    item_count: int
    item_count_delta: int | None


@dataclass(frozen=True)
class CurrentCatalogStatus:
    source_name: str
    updated_at: str
    item_count: int
    item_count_delta: int | None
    history: tuple[CatalogUpdateRecord, ...]


@dataclass(frozen=True)
class PurchaseOrderUpdateRecord:
    source_name: str
    updated_at: str
    record_count: int
    reference_count: int
    latest_document_date: str
    record_count_delta: int | None
    reference_count_delta: int | None


@dataclass(frozen=True)
class CurrentPurchaseOrderStatus:
    source_name: str
    updated_at: str
    record_count: int
    reference_count: int
    latest_document_date: str
    record_count_delta: int | None
    reference_count_delta: int | None
    history: tuple[PurchaseOrderUpdateRecord, ...]


def current_catalog_path(state_dir: Path) -> Path:
    return state_dir / CURRENT_CATALOG_FILENAME


def current_purchase_order_path(state_dir: Path) -> Path:
    return state_dir / CURRENT_PURCHASE_ORDER_FILENAME


def _metadata_path(state_dir: Path) -> Path:
    return state_dir / CURRENT_METADATA_FILENAME


def _purchase_order_metadata_path(state_dir: Path) -> Path:
    return state_dir / CURRENT_PURCHASE_ORDER_METADATA_FILENAME


def _pending_update_path(state_dir: Path) -> Path:
    return state_dir / PENDING_UPDATE_FILENAME


def _source_targets(state_dir: Path, kind: str) -> tuple[Path, Path, str]:
    if kind == "catalog":
        return current_catalog_path(state_dir), _metadata_path(state_dir), ".incoming-catalog-"
    if kind == "purchase_orders":
        return (
            current_purchase_order_path(state_dir),
            _purchase_order_metadata_path(state_dir),
            ".incoming-purchase-orders-",
        )
    raise RuntimeError("更新恢复文件包含未知资料类型。")


def _canonical_json_bytes(payload: dict[str, object]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _file_matches_sha256(path: Path, expected: str) -> bool:
    try:
        return path.is_file() and _file_sha256(path) == expected
    except OSError:
        return False


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path: Path) -> None:
    with path.open("rb") as source:
        os.fsync(source.fileno())


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    temporary = path.parent / f".atomic-{path.name}-{secrets.token_hex(8)}"
    try:
        with temporary.open("wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _read_pending_update(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError("更新恢复文件已损坏，请保留现场并联系管理员处理。") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("更新恢复文件格式无效，请保留现场并联系管理员处理。")
    return payload


def _recover_pending_update_unlocked(state_dir: Path) -> bool:
    """Idempotently finish a prepared source update before serving any reader."""

    pending_path = _pending_update_path(state_dir)
    if not pending_path.is_file():
        return False

    payload = _read_pending_update(pending_path)
    if payload.get("schema_version") != PENDING_UPDATE_SCHEMA_VERSION:
        raise RuntimeError("更新恢复文件版本不受支持，请保留现场并联系管理员处理。")
    kind = str(payload.get("kind") or "")
    data_target, metadata_target, staged_prefix = _source_targets(state_dir, kind)
    staged_name = str(payload.get("staged_data_name") or "")
    if (
        not staged_name
        or Path(staged_name).name != staged_name
        or not staged_name.startswith(staged_prefix)
        or not staged_name.endswith(".xlsx")
    ):
        raise RuntimeError("更新恢复文件中的暂存路径无效，请保留现场并联系管理员处理。")
    staged_data = state_dir / staged_name
    expected_data_sha256 = str(payload.get("data_sha256") or "")
    metadata_payload = payload.get("metadata_payload")
    expected_metadata_sha256 = str(payload.get("metadata_sha256") or "")
    if (
        len(expected_data_sha256) != 64
        or not isinstance(metadata_payload, dict)
        or len(expected_metadata_sha256) != 64
    ):
        raise RuntimeError("更新恢复文件缺少完整摘要，请保留现场并联系管理员处理。")
    metadata_bytes = _canonical_json_bytes(metadata_payload)
    if hashlib.sha256(metadata_bytes).hexdigest() != expected_metadata_sha256:
        raise RuntimeError("更新恢复文件的元数据摘要不匹配，请保留现场并联系管理员处理。")

    data_is_current = _file_matches_sha256(data_target, expected_data_sha256)
    if not data_is_current:
        if not _file_matches_sha256(staged_data, expected_data_sha256):
            raise RuntimeError("当前资料和暂存资料均无法完成恢复，请保留现场并联系管理员处理。")
        durable_data_path = staged_data
    else:
        durable_data_path = data_target

    # A journal left by an interrupted process may be visible without its
    # directory entry having reached stable storage. Re-establish durability
    # for the workbook, journal file, and their directory before changing
    # either current source file.
    _fsync_file(durable_data_path)
    _fsync_file(pending_path)
    _fsync_directory(state_dir)

    if not data_is_current:
        os.replace(staged_data, data_target)
        _fsync_directory(state_dir)

    if not _file_matches_sha256(metadata_target, expected_metadata_sha256):
        _atomic_write_bytes(metadata_target, metadata_bytes)

    if not _file_matches_sha256(data_target, expected_data_sha256) or not _file_matches_sha256(
        metadata_target,
        expected_metadata_sha256,
    ):
        raise RuntimeError("资料更新恢复校验失败，请保留现场并联系管理员处理。")

    staged_data.unlink(missing_ok=True)
    pending_path.unlink()
    _fsync_directory(state_dir)
    return True


def _prepare_pending_update_unlocked(
    state_dir: Path,
    *,
    kind: str,
    staged_data: Path,
    metadata_payload: dict[str, object],
) -> None:
    # The journal is useful only if the staged workbook and its directory entry
    # will survive the same host/filesystem crash. Persist both before making
    # the journal authoritative.
    _fsync_file(staged_data)
    _fsync_directory(state_dir)
    data_sha256 = _file_sha256(staged_data)
    metadata_bytes = _canonical_json_bytes(metadata_payload)
    journal = {
        "schema_version": PENDING_UPDATE_SCHEMA_VERSION,
        "transaction_id": secrets.token_hex(16),
        "kind": kind,
        "prepared_at": datetime.now(SHANGHAI_TIMEZONE).isoformat(timespec="seconds"),
        "staged_data_name": staged_data.name,
        "data_sha256": data_sha256,
        "metadata_payload": metadata_payload,
        "metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
    }
    _atomic_write_bytes(_pending_update_path(state_dir), _canonical_json_bytes(journal))


def _orphaned_update_paths(state_dir: Path) -> tuple[Path, ...]:
    paths: set[Path] = set()
    for pattern in ORPHANED_UPDATE_PATTERNS:
        paths.update(path for path in state_dir.glob(pattern) if path.is_file())
    return tuple(sorted(paths))


def _has_orphaned_update_files(state_dir: Path) -> bool:
    return any(_orphaned_update_paths(state_dir))


def _cleanup_orphaned_update_files_unlocked(state_dir: Path) -> None:
    """Remove abandoned staging files while no writer can still own them."""

    if _pending_update_path(state_dir).is_file():
        raise RuntimeError("更新恢复尚未完成，不能清理暂存资料。")
    paths = _orphaned_update_paths(state_dir)
    for path in paths:
        path.unlink(missing_ok=True)
    if paths:
        _fsync_directory(state_dir)


def _pending_update_references_staged_data_unlocked(
    state_dir: Path,
    staged_data: Path,
) -> bool:
    """Fail closed when deciding whether this transaction's stage is recoverable."""

    pending_path = _pending_update_path(state_dir)
    if not pending_path.is_file():
        return False
    try:
        payload = _read_pending_update(pending_path)
    except RuntimeError:
        return True
    return payload.get("staged_data_name") == staged_data.name


@contextmanager
def _source_update_lock(state_dir: Path, *, exclusive: bool) -> Iterator[None]:
    """Keep cross-worker source replacements and history changes serialized."""

    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / UPDATE_LOCK_FILENAME
    with lock_path.open("a+b") as lock_file:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(lock_file.fileno(), operation)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextmanager
def _consistent_source_read(state_dir: Path) -> Iterator[None]:
    """Recover an interrupted update, then hold a shared lock while reading."""

    while True:
        with _source_update_lock(state_dir, exclusive=False):
            if (
                not _pending_update_path(state_dir).is_file()
                and not _has_orphaned_update_files(state_dir)
            ):
                yield
                return
        with _source_update_lock(state_dir, exclusive=True):
            _finish_prepared_update_unlocked(state_dir)
            _cleanup_orphaned_update_files_unlocked(state_dir)


def _read_metadata(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_catalog_history(metadata: dict[str, object]) -> tuple[CatalogUpdateRecord, ...]:
    history: list[CatalogUpdateRecord] = []
    raw_history = metadata.get("history")
    if isinstance(raw_history, list):
        for raw_record in raw_history:
            if not isinstance(raw_record, dict):
                continue
            item_count = _optional_int(raw_record.get("item_count"))
            if item_count is None or item_count < 0:
                continue
            history.append(
                CatalogUpdateRecord(
                    source_name=str(raw_record.get("source_name") or "未知文件"),
                    updated_at=str(raw_record.get("updated_at") or "时间未知"),
                    item_count=item_count,
                    item_count_delta=_optional_int(raw_record.get("item_count_delta")),
                )
            )
    return tuple(history)


def _catalog_history(
    metadata: dict[str, object],
    *,
    current_record: CatalogUpdateRecord,
) -> tuple[CatalogUpdateRecord, ...]:
    history = list(_parse_catalog_history(metadata))
    if not history or history[-1] != current_record:
        history.append(current_record)
    return tuple(history)


def _parse_purchase_order_history(
    metadata: dict[str, object],
) -> tuple[PurchaseOrderUpdateRecord, ...]:
    history: list[PurchaseOrderUpdateRecord] = []
    raw_history = metadata.get("history")
    if isinstance(raw_history, list):
        for raw_record in raw_history:
            if not isinstance(raw_record, dict):
                continue
            record_count = _optional_int(raw_record.get("record_count"))
            reference_count = _optional_int(raw_record.get("reference_count"))
            if (
                record_count is None
                or record_count < 0
                or reference_count is None
                or reference_count < 0
            ):
                continue
            history.append(
                PurchaseOrderUpdateRecord(
                    source_name=str(raw_record.get("source_name") or "未知文件"),
                    updated_at=str(raw_record.get("updated_at") or "时间未知"),
                    record_count=record_count,
                    reference_count=reference_count,
                    latest_document_date=str(raw_record.get("latest_document_date") or "—"),
                    record_count_delta=_optional_int(raw_record.get("record_count_delta")),
                    reference_count_delta=_optional_int(raw_record.get("reference_count_delta")),
                )
            )
    return tuple(history)


def _purchase_order_history(
    metadata: dict[str, object],
    *,
    current_record: PurchaseOrderUpdateRecord,
) -> tuple[PurchaseOrderUpdateRecord, ...]:
    history = list(_parse_purchase_order_history(metadata))
    if not history or history[-1] != current_record:
        history.append(current_record)
    return tuple(history)


def _current_catalog_status_unlocked(state_dir: Path) -> CurrentCatalogStatus | None:
    path = current_catalog_path(state_dir)
    if not path.is_file():
        return None
    try:
        catalog = read_product_catalog(path)
    except Exception:
        return None
    metadata = _read_metadata(_metadata_path(state_dir))
    current_record = CatalogUpdateRecord(
        source_name=str(metadata.get("source_name") or path.name),
        updated_at=str(metadata.get("updated_at") or "已加载"),
        item_count=catalog.item_count,
        item_count_delta=_optional_int(metadata.get("item_count_delta")),
    )
    history = _catalog_history(metadata, current_record=current_record)
    return CurrentCatalogStatus(
        source_name=current_record.source_name,
        updated_at=current_record.updated_at,
        item_count=current_record.item_count,
        item_count_delta=current_record.item_count_delta,
        history=history,
    )


def current_catalog_status(state_dir: Path) -> CurrentCatalogStatus | None:
    with _consistent_source_read(state_dir):
        return _current_catalog_status_unlocked(state_dir)


def load_current_catalog(state_dir: Path) -> ProductCatalog:
    with _consistent_source_read(state_dir):
        path = current_catalog_path(state_dir)
        if not path.is_file():
            raise ValueError("请先上传金蝶引出的完整商品列表。")
        return read_product_catalog(path)


def convert_current_bom(state_dir: Path, source_path: Path) -> ProductImportConversionResult:
    """Read one source version and durably reserve barcode numbers across workers.

    Reservations survive downloads, source replacements and process restarts.
    Failed output writes may leave gaps; reserved numbers are never recycled.
    """
    with _source_update_lock(state_dir, exclusive=True):
        _finish_prepared_update_unlocked(state_dir)
        _cleanup_orphaned_update_files_unlocked(state_dir)
        path = current_catalog_path(state_dir)
        if not path.is_file():
            raise ProductImportConversionError("请先上传包含条码分录的金蝶完整引入模板导出。")
        catalog = read_product_catalog(path)

        def reserve(count: int) -> int:
            ledger = state_dir / BARCODE_SEQUENCE_FILENAME
            saved_next = 1
            if ledger.exists():
                try:
                    payload = json.loads(ledger.read_text(encoding="utf-8"))
                    saved_next = payload["next_sequence"]
                    if payload["schema_version"] != 1 or type(saved_next) is not int or saved_next < 1:
                        raise ValueError("Invalid sequence ledger")
                except (ValueError, TypeError, KeyError) as exc:
                    raise ProductImportConversionError("条码流水号记录损坏，请联系管理员恢复，不能重新从旧号码开始。") from exc
            start = max(saved_next, catalog.next_barcode_sequence or 1)
            _atomic_write_bytes(ledger, _canonical_json_bytes({
                "schema_version": 1,
                "next_sequence": start + count,
            }))
            return start

        def purchases() -> PurchaseOrderReferenceIndex | None:
            purchase_path = current_purchase_order_path(state_dir)
            return read_purchase_order_references(purchase_path) if purchase_path.is_file() else None

        return convert_bom(source_path, catalog, purchase_reference_loader=purchases, reserve_barcodes=reserve)


def _current_purchase_order_status_unlocked(state_dir: Path) -> CurrentPurchaseOrderStatus | None:
    path = current_purchase_order_path(state_dir)
    if not path.is_file():
        return None
    metadata = _read_metadata(_purchase_order_metadata_path(state_dir))
    try:
        record_count = int(metadata["record_count"])
        reference_count = int(metadata["reference_count"])
        latest_document_date = str(metadata["latest_document_date"])
    except Exception:
        try:
            references = read_purchase_order_references(path)
        except Exception:
            return None
        record_count = references.record_count
        reference_count = references.reference_count
        latest_document_date = references.latest_document_date.isoformat()
    current_record = PurchaseOrderUpdateRecord(
        source_name=str(metadata.get("source_name") or path.name),
        updated_at=str(metadata.get("updated_at") or "已加载"),
        record_count=record_count,
        reference_count=reference_count,
        latest_document_date=latest_document_date,
        record_count_delta=_optional_int(metadata.get("record_count_delta")),
        reference_count_delta=_optional_int(metadata.get("reference_count_delta")),
    )
    history = _purchase_order_history(metadata, current_record=current_record)
    return CurrentPurchaseOrderStatus(
        source_name=current_record.source_name,
        updated_at=current_record.updated_at,
        record_count=current_record.record_count,
        reference_count=current_record.reference_count,
        latest_document_date=current_record.latest_document_date,
        record_count_delta=current_record.record_count_delta,
        reference_count_delta=current_record.reference_count_delta,
        history=history,
    )


def current_purchase_order_status(state_dir: Path) -> CurrentPurchaseOrderStatus | None:
    with _consistent_source_read(state_dir):
        return _current_purchase_order_status_unlocked(state_dir)


def _metadata_payload(status: CurrentCatalogStatus | CurrentPurchaseOrderStatus) -> dict[str, object]:
    return {
        "schema_version": CURRENT_METADATA_SCHEMA_VERSION,
        **asdict(status),
    }


def _updated_at_now() -> str:
    return datetime.now(SHANGHAI_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def _catalog_status_for_replacement(
    previous_status: CurrentCatalogStatus | None,
    *,
    preserved_history: tuple[CatalogUpdateRecord, ...],
    source_name: str,
    item_count: int,
) -> CurrentCatalogStatus:
    item_count_delta = None if previous_status is None else item_count - previous_status.item_count
    current_record = CatalogUpdateRecord(
        source_name=source_name,
        updated_at=_updated_at_now(),
        item_count=item_count,
        item_count_delta=item_count_delta,
    )
    history = (previous_status.history if previous_status is not None else preserved_history) + (
        current_record,
    )
    return CurrentCatalogStatus(
        source_name=current_record.source_name,
        updated_at=current_record.updated_at,
        item_count=current_record.item_count,
        item_count_delta=current_record.item_count_delta,
        history=history,
    )


def _purchase_order_status_for_replacement(
    previous_status: CurrentPurchaseOrderStatus | None,
    *,
    preserved_history: tuple[PurchaseOrderUpdateRecord, ...],
    source_name: str,
    record_count: int,
    reference_count: int,
    latest_document_date: str,
) -> CurrentPurchaseOrderStatus:
    record_count_delta = None if previous_status is None else record_count - previous_status.record_count
    reference_count_delta = (
        None if previous_status is None else reference_count - previous_status.reference_count
    )
    current_record = PurchaseOrderUpdateRecord(
        source_name=source_name,
        updated_at=_updated_at_now(),
        record_count=record_count,
        reference_count=reference_count,
        latest_document_date=latest_document_date,
        record_count_delta=record_count_delta,
        reference_count_delta=reference_count_delta,
    )
    history = (previous_status.history if previous_status is not None else preserved_history) + (
        current_record,
    )
    return CurrentPurchaseOrderStatus(
        source_name=current_record.source_name,
        updated_at=current_record.updated_at,
        record_count=current_record.record_count,
        reference_count=current_record.reference_count,
        latest_document_date=current_record.latest_document_date,
        record_count_delta=current_record.record_count_delta,
        reference_count_delta=current_record.reference_count_delta,
        history=history,
    )


def load_current_purchase_order_references(state_dir: Path) -> PurchaseOrderReferenceIndex | None:
    with _consistent_source_read(state_dir):
        path = current_purchase_order_path(state_dir)
        if not path.is_file():
            return None
        return read_purchase_order_references(path)


def _current_purchase_order_status_for_replacement_unlocked(
    state_dir: Path,
) -> CurrentPurchaseOrderStatus | None:
    """Use the actual current workbook as the delta baseline during replacement."""

    path = current_purchase_order_path(state_dir)
    if not path.is_file():
        return None
    try:
        references = read_purchase_order_references(path)
    except Exception:
        return None
    metadata = _read_metadata(_purchase_order_metadata_path(state_dir))
    current_record = PurchaseOrderUpdateRecord(
        source_name=str(metadata.get("source_name") or path.name),
        updated_at=str(metadata.get("updated_at") or "已加载"),
        record_count=references.record_count,
        reference_count=references.reference_count,
        latest_document_date=references.latest_document_date.isoformat(),
        record_count_delta=_optional_int(metadata.get("record_count_delta")),
        reference_count_delta=_optional_int(metadata.get("reference_count_delta")),
    )
    history = _purchase_order_history(metadata, current_record=current_record)
    return CurrentPurchaseOrderStatus(
        source_name=current_record.source_name,
        updated_at=current_record.updated_at,
        record_count=current_record.record_count,
        reference_count=current_record.reference_count,
        latest_document_date=current_record.latest_document_date,
        record_count_delta=current_record.record_count_delta,
        reference_count_delta=current_record.reference_count_delta,
        history=history,
    )


def _finish_prepared_update_unlocked(state_dir: Path) -> None:
    """Retry one transient filesystem error while keeping the journal authoritative."""

    try:
        _recover_pending_update_unlocked(state_dir)
    except OSError:
        _recover_pending_update_unlocked(state_dir)


def replace_current_catalog(state_dir: Path, source_path: Path, source_name: str) -> CurrentCatalogStatus:
    """Validate then atomically replace the only retained catalog revision."""

    state_dir.mkdir(parents=True, exist_ok=True)
    with _source_update_lock(state_dir, exclusive=True):
        _finish_prepared_update_unlocked(state_dir)
        _cleanup_orphaned_update_files_unlocked(state_dir)
        token = secrets.token_hex(8)
        staged_catalog = state_dir / f".incoming-catalog-{token}.xlsx"
        try:
            shutil.copyfile(source_path, staged_catalog)
            catalog = read_product_catalog(staged_catalog)
            metadata = _read_metadata(_metadata_path(state_dir))
            previous_status = _current_catalog_status_unlocked(state_dir)
            status = _catalog_status_for_replacement(
                previous_status,
                preserved_history=_parse_catalog_history(metadata),
                source_name=source_name,
                item_count=catalog.item_count,
            )
            metadata_payload = _metadata_payload(status)
            try:
                _prepare_pending_update_unlocked(
                    state_dir,
                    kind="catalog",
                    staged_data=staged_catalog,
                    metadata_payload=metadata_payload,
                )
            except OSError:
                if not _pending_update_references_staged_data_unlocked(
                    state_dir,
                    staged_catalog,
                ):
                    raise
                # The journal rename may be visible even when its directory
                # fsync was the failing operation. Do not switch the current
                # workbook until that journal entry is confirmed durable.
                _fsync_directory(state_dir)
            _finish_prepared_update_unlocked(state_dir)
            return status
        finally:
            if not _pending_update_references_staged_data_unlocked(
                state_dir,
                staged_catalog,
            ):
                staged_catalog.unlink(missing_ok=True)


def replace_current_purchase_orders(
    state_dir: Path,
    source_path: Path,
    source_name: str,
) -> CurrentPurchaseOrderStatus:
    """Validate then atomically replace the only retained purchase-order export."""

    state_dir.mkdir(parents=True, exist_ok=True)
    with _source_update_lock(state_dir, exclusive=True):
        _finish_prepared_update_unlocked(state_dir)
        _cleanup_orphaned_update_files_unlocked(state_dir)
        token = secrets.token_hex(8)
        staged_orders = state_dir / f".incoming-purchase-orders-{token}.xlsx"
        try:
            shutil.copyfile(source_path, staged_orders)
            references = read_purchase_order_references(staged_orders)
            metadata = _read_metadata(_purchase_order_metadata_path(state_dir))
            previous_status = _current_purchase_order_status_for_replacement_unlocked(state_dir)
            status = _purchase_order_status_for_replacement(
                previous_status,
                preserved_history=_parse_purchase_order_history(metadata),
                source_name=source_name,
                record_count=references.record_count,
                reference_count=references.reference_count,
                latest_document_date=references.latest_document_date.isoformat(),
            )
            metadata_payload = _metadata_payload(status)
            try:
                _prepare_pending_update_unlocked(
                    state_dir,
                    kind="purchase_orders",
                    staged_data=staged_orders,
                    metadata_payload=metadata_payload,
                )
            except OSError:
                if not _pending_update_references_staged_data_unlocked(
                    state_dir,
                    staged_orders,
                ):
                    raise
                _fsync_directory(state_dir)
            _finish_prepared_update_unlocked(state_dir)
            return status
        finally:
            if not _pending_update_references_staged_data_unlocked(
                state_dir,
                staged_orders,
            ):
                staged_orders.unlink(missing_ok=True)
