from __future__ import annotations

import csv
import fcntl
import hashlib
import os
import shutil
import tempfile
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

from openpyxl import load_workbook

from processors.changxiang_sales_import import (
    CUSTOMER_HEADER_ALIASES,
    CUSTOMER_MAPPING_HEADERS,
    TARGET_HEADER_ALIASES,
    TARGET_MAPPING_HEADERS,
    build_mapping_workbook_bytes,
    clean_text,
    normalize_customer_key,
    normalize_identifier,
)


@dataclass(frozen=True)
class MappingSpec:
    kind: str
    headers: tuple[str, ...]
    key_header: str
    path: Path
    seed_csv_path: Path
    sheet_name: str


@dataclass(frozen=True)
class MappingChange:
    key: str
    old_value: str
    new_value: str


@dataclass(frozen=True)
class MappingUpdatePreview:
    incoming_count: int
    added_count: int
    changed_count: int
    unchanged_count: int
    changes: tuple[MappingChange, ...]
    reverse_conflicts: tuple[str, ...]

    @property
    def requires_confirmation(self) -> bool:
        return self.changed_count > 0 or bool(self.reverse_conflicts)


@dataclass(frozen=True)
class MappingApplyResult:
    preview: MappingUpdatePreview
    total_count: int
    backup_path: Path | None


@dataclass(frozen=True)
class MappingAppendMissingResult:
    incoming_count: int
    added_count: int
    unchanged_count: int
    conflicts: tuple[str, ...]
    total_count: int
    backup_path: Path | None


def customer_mapping_spec(state_dir: Path, seed_dir: Path) -> MappingSpec:
    return MappingSpec(
        kind="customer",
        headers=CUSTOMER_MAPPING_HEADERS,
        key_header="客户名称",
        path=state_dir / "客户信息维护表.xlsx",
        seed_csv_path=seed_dir / "客户信息维护表.csv",
        sheet_name="客户信息维护",
    )


def target_mapping_spec(state_dir: Path, seed_dir: Path) -> MappingSpec:
    return MappingSpec(
        kind="target",
        headers=TARGET_MAPPING_HEADERS,
        key_header="KMART_KEYCODE",
        path=state_dir / "Target编号维护表.xlsx",
        seed_csv_path=seed_dir / "Target编号维护表.csv",
        sheet_name="Target编号维护",
    )


def _normalize_row(spec: MappingSpec, row: dict[str, Any]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for header in spec.headers:
        value = row.get(header)
        if header == "客户名称":
            normalized[header] = clean_text(value)
        else:
            normalized[header] = normalize_identifier(value)
    return normalized


def _mapping_key(spec: MappingSpec, value: Any) -> str:
    if spec.kind == "customer":
        return normalize_customer_key(value)
    return normalize_identifier(value)


def _header_positions(spec: MappingSpec, values: tuple[Any, ...]) -> dict[str, int]:
    available = {
        clean_text(value).casefold(): index
        for index, value in enumerate(values)
        if clean_text(value)
    }
    aliases = CUSTOMER_HEADER_ALIASES if spec.kind == "customer" else TARGET_HEADER_ALIASES
    positions: dict[str, int] = {}
    for header in spec.headers:
        for option in aliases[header]:
            if option.casefold() in available:
                positions[header] = available[option.casefold()]
                break
    return positions


def _seed_rows(spec: MappingSpec) -> list[dict[str, str]]:
    if not spec.seed_csv_path.exists():
        return []
    with spec.seed_csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows: list[dict[str, str]] = []
        for raw in reader:
            row = _normalize_row(spec, raw)
            if row.get(spec.key_header) and all(row.get(header) for header in spec.headers):
                rows.append(row)
        return rows


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def save_mapping_rows(spec: MappingSpec, rows: Iterable[dict[str, Any]]) -> None:
    normalized_rows = [_normalize_row(spec, row) for row in rows]
    payload = build_mapping_workbook_bytes(
        spec.headers,
        normalized_rows,
        sheet_name=spec.sheet_name,
    )
    _atomic_write(spec.path, payload)


def ensure_mapping_path(spec: MappingSpec) -> Path:
    spec.path.parent.mkdir(parents=True, exist_ok=True)
    if not spec.path.exists():
        save_mapping_rows(spec, _seed_rows(spec))
    return spec.path


def load_mapping_rows(spec: MappingSpec) -> list[dict[str, str]]:
    path = ensure_mapping_path(spec)
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        worksheet = workbook.active
        values_iterator = worksheet.iter_rows(values_only=True)
        first_row = next(values_iterator, ())
        header_positions = _header_positions(spec, first_row)
        missing = [header for header in spec.headers if header not in header_positions]
        if missing:
            raise KeyError(f"当前维护表缺少必要列：{'、'.join(missing)}")
        rows: list[dict[str, str]] = []
        for values in values_iterator:
            row = _normalize_row(
                spec,
                {
                    header: values[header_positions[header]]
                    if header_positions[header] < len(values)
                    else None
                    for header in spec.headers
                },
            )
            if not row.get(spec.key_header):
                continue
            if not all(row.get(header) for header in spec.headers):
                continue
            rows.append(row)
        return rows
    finally:
        workbook.close()


def mapping_digest(spec: MappingSpec) -> str:
    path = ensure_mapping_path(spec)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mapping_stats(spec: MappingSpec) -> dict[str, object]:
    rows = load_mapping_rows(spec)
    updated_at = datetime.fromtimestamp(spec.path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    return {
        "total": len(rows),
        "updated_at": updated_at,
    }


def _row_value(spec: MappingSpec, row: dict[str, str]) -> str:
    return " / ".join(row.get(header, "") for header in spec.headers if header != spec.key_header)


def preview_mapping_update(
    spec: MappingSpec,
    current_rows: Iterable[dict[str, Any]],
    incoming_rows: Iterable[dict[str, Any]],
) -> MappingUpdatePreview:
    current = {
        _mapping_key(spec, row[spec.key_header]): row
        for raw in current_rows
        if (row := _normalize_row(spec, raw)).get(spec.key_header)
    }
    incoming = [_normalize_row(spec, row) for row in incoming_rows]
    added_count = 0
    unchanged_count = 0
    changes: list[MappingChange] = []
    merged = dict(current)

    for row in incoming:
        key = row.get(spec.key_header, "")
        identity = _mapping_key(spec, key)
        previous = current.get(identity)
        if previous is None:
            added_count += 1
        elif previous == row:
            unchanged_count += 1
        else:
            changes.append(
                MappingChange(
                    key=key,
                    old_value=_row_value(spec, previous),
                    new_value=_row_value(spec, row),
                )
            )
        merged[identity] = row

    reverse: dict[str, list[str]] = {}
    for identity, row in merged.items():
        value = _row_value(spec, row)
        reverse.setdefault(value, []).append(row[spec.key_header] or identity)
    reverse_conflicts = tuple(
        f"{value} 同时对应：{'、'.join(sorted(keys))}"
        for value, keys in sorted(reverse.items())
        if value and len(keys) > 1
    )
    return MappingUpdatePreview(
        incoming_count=len(incoming),
        added_count=added_count,
        changed_count=len(changes),
        unchanged_count=unchanged_count,
        changes=tuple(changes),
        reverse_conflicts=reverse_conflicts,
    )


@contextmanager
def mapping_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".mapping-update.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def apply_mapping_update(
    spec: MappingSpec,
    incoming_rows: Iterable[dict[str, Any]],
    *,
    expected_digest: str = "",
) -> MappingApplyResult:
    incoming = [_normalize_row(spec, row) for row in incoming_rows]
    with mapping_lock(spec.path.parent):
        current_digest = mapping_digest(spec)
        if expected_digest and current_digest != expected_digest:
            raise RuntimeError("维护表已被其他用户更新，请重新预览本次覆盖内容。")
        current_rows = load_mapping_rows(spec)
        preview = preview_mapping_update(spec, current_rows, incoming)
        by_key = {_mapping_key(spec, row[spec.key_header]): row for row in current_rows}
        ordered_keys = [_mapping_key(spec, row[spec.key_header]) for row in current_rows]
        for row in incoming:
            identity = _mapping_key(spec, row[spec.key_header])
            if identity not in by_key:
                ordered_keys.append(identity)
            by_key[identity] = row

        backup_path: Path | None = None
        if preview.added_count or preview.changed_count:
            if spec.path.exists():
                backup_dir = spec.path.parent / "backups" / spec.kind
                backup_dir.mkdir(parents=True, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                backup_path = backup_dir / f"{spec.path.stem}_{timestamp}.xlsx"
                shutil.copy2(spec.path, backup_path)
            save_mapping_rows(spec, [by_key[identity] for identity in ordered_keys])

        return MappingApplyResult(
            preview=preview,
            total_count=len(by_key),
            backup_path=backup_path,
        )


def append_missing_mapping_rows(
    spec: MappingSpec,
    incoming_rows: Iterable[dict[str, Any]],
) -> MappingAppendMissingResult:
    """Atomically append only unambiguous missing mappings.

    Existing keys are never overwritten. A new key is also skipped when its
    value already belongs to another key, matching the maintenance page's
    reverse-conflict rule. Safe additions are still persisted when other rows
    conflict, so a valid Target export can keep enriching the mapping table.
    """

    incoming = [
        row
        for raw in incoming_rows
        if (row := _normalize_row(spec, raw)).get(spec.key_header)
        and all(row.get(header) for header in spec.headers)
    ]
    grouped: OrderedDict[str, list[dict[str, str]]] = OrderedDict()
    for row in incoming:
        grouped.setdefault(_mapping_key(spec, row[spec.key_header]), []).append(row)

    with mapping_lock(spec.path.parent):
        current_rows = load_mapping_rows(spec)
        by_key = {_mapping_key(spec, row[spec.key_header]): row for row in current_rows}
        ordered_keys = [_mapping_key(spec, row[spec.key_header]) for row in current_rows]
        reverse: dict[str, set[str]] = {}
        for identity, row in by_key.items():
            reverse.setdefault(_row_value(spec, row), set()).add(identity)

        added_count = 0
        unchanged_count = 0
        conflicts: list[str] = []
        for identity, candidates in grouped.items():
            unique_candidates = {
                tuple(candidate.get(header, "") for header in spec.headers): candidate
                for candidate in candidates
            }
            display_key = candidates[0].get(spec.key_header, identity)
            if len(unique_candidates) != 1:
                values = sorted({_row_value(spec, candidate) for candidate in unique_candidates.values()})
                conflicts.append(f"{display_key} 在源文件中对应多个编号：{'、'.join(values)}")
                continue

            incoming_row = next(iter(unique_candidates.values()))
            incoming_value = _row_value(spec, incoming_row)
            previous = by_key.get(identity)
            if previous is not None:
                if previous == incoming_row:
                    unchanged_count += 1
                else:
                    conflicts.append(
                        f"{display_key} 当前为 {_row_value(spec, previous)}，源文件为 {incoming_value}"
                    )
                continue

            reverse_owners = reverse.get(incoming_value, set())
            if reverse_owners:
                owner_keys = sorted(by_key[owner][spec.key_header] for owner in reverse_owners)
                conflicts.append(
                    f"{incoming_value} 已对应 {'、'.join(owner_keys)}，未再关联 {display_key}"
                )
                continue

            by_key[identity] = incoming_row
            ordered_keys.append(identity)
            reverse.setdefault(incoming_value, set()).add(identity)
            added_count += 1

        backup_path: Path | None = None
        if added_count:
            if spec.path.exists():
                backup_dir = spec.path.parent / "backups" / spec.kind
                backup_dir.mkdir(parents=True, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                backup_path = backup_dir / f"{spec.path.stem}_{timestamp}.xlsx"
                shutil.copy2(spec.path, backup_path)
            save_mapping_rows(spec, [by_key[identity] for identity in ordered_keys])

        return MappingAppendMissingResult(
            incoming_count=len(incoming),
            added_count=added_count,
            unchanged_count=unchanged_count,
            conflicts=tuple(conflicts),
            total_count=len(by_key),
            backup_path=backup_path,
        )
