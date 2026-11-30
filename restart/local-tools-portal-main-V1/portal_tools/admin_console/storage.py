from __future__ import annotations

import copy
import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence


_GIB = 1024 * 1024 * 1024
_BLOCK_BYTES = 512


@dataclass(frozen=True)
class StoragePaths:
    """Explicit, read-only inputs used by :class:`StorageMonitor`.

    No path is created by this module. Optional paths may be absent on a local
    workstation; an absent optional component is reported as unavailable but
    does not make the complete snapshot fail.
    """

    runtime_dir: Path
    filesystem_path: Path | None = None
    system_filesystem_path: Path | None = None
    product_library_dir: Path | None = None
    product_assets_dir: Path | None = None
    product_inbox_dir: Path | None = None
    changxiang_image_cache_dir: Path | None = None
    upload_archive_dir: Path | None = None
    generated_archive_dir: Path | None = None
    backup_dirs: tuple[Path, ...] = ()
    release_temp_dirs: tuple[Path, ...] = ()
    code_dirs: tuple[Path, ...] = ()
    log_dirs: tuple[Path, ...] = ()
    runtime_categories: tuple[tuple[str, str, tuple[Path, ...], str], ...] = ()


@dataclass(frozen=True)
class _ScanResult:
    size_bytes: int
    file_count: int
    directory_count: int
    status: str
    errors: tuple[str, ...]
    paths: tuple[str, ...]
    existing_roots: int
    missing_roots: int
    entries: tuple["_ScanEntry", ...] = ()

    @property
    def had_read_error(self) -> bool:
        return any(
            not error.startswith("missing:") and not error.startswith("different_filesystem:")
            for error in self.errors
        )


@dataclass(frozen=True)
class _ScanEntry:
    root_path: str
    path: str
    depth: int
    size_bytes: int
    logical_size_bytes: int
    file_count: int
    directory_count: int
    shared_inode_count: int
    modified_at: float
    signals: tuple[str, ...] = ()


def format_storage_bytes(value: object) -> str:
    try:
        size = max(float(value or 0), 0.0)
    except (TypeError, ValueError):
        size = 0.0
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    unit_index = 0
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    if unit_index == 0:
        return f"{int(size)} {units[unit_index]}"
    return f"{size:.1f} {units[unit_index]}"


def storage_deployment_parent(code_dir: Path) -> Path:
    """Return the directory that owns deployment siblings and backups.

    Atomic releases keep the active code below ``<app>.releases/<release>``.
    Backup and staging directories remain beside ``<app>.releases`` rather
    than inside it, so storage discovery must step over that release layer.
    """

    parent = Path(code_dir).parent
    if parent.name.endswith(".releases"):
        return parent.parent
    return parent


def _allocated_bytes(file_stat: os.stat_result) -> int:
    """Return allocated blocks, not the file's logical length."""

    blocks = getattr(file_stat, "st_blocks", None)
    if blocks is None:
        # st_blocks is available on the Linux/macOS deployment targets. The
        # fallback keeps the scanner useful on platforms that do not expose it.
        return max(int(getattr(file_stat, "st_size", 0) or 0), 0)
    return max(int(blocks), 0) * _BLOCK_BYTES


def _inode_key(file_stat: os.stat_result, path: Path) -> tuple[object, ...]:
    inode = int(getattr(file_stat, "st_ino", 0) or 0)
    device = int(getattr(file_stat, "st_dev", 0) or 0)
    if inode:
        return (device, inode)
    return ("path", os.fspath(path.absolute()))


def _nearest_existing_path(path: Path) -> Path:
    target = Path(path).expanduser()
    while True:
        try:
            target.lstat()
            return target
        except FileNotFoundError:
            parent = target.parent
            if parent == target:
                return target
            target = parent
        except OSError:
            parent = target.parent
            if parent == target:
                return target
            target = parent


def _friendly_path_hint(paths: Sequence[Path], fallback: str) -> str:
    names: list[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        name = path.name.strip() or "根目录"
        if name not in names:
            names.append(name)
    return "、".join(names[:3]) or fallback


def _scan_paths(
    paths: Iterable[Path],
    *,
    seen_inodes: set[tuple[object, ...]] | None = None,
    expected_device: int | None = None,
    collect_entries: bool = False,
) -> _ScanResult:
    roots = tuple(Path(path).expanduser() for path in paths if path is not None)
    shared_seen = seen_inodes if seen_inodes is not None else set()
    size_bytes = 0
    file_count = 0
    directory_count = 0
    existing_roots = 0
    missing_roots = 0
    errors: list[str] = []
    entry_states: dict[tuple[Path, Path], dict[str, object]] = {}

    def entry_state(root: Path, entry_path: Path, depth: int) -> dict[str, object]:
        key = (root, entry_path)
        state = entry_states.get(key)
        if state is None:
            state = {
                "root_path": root,
                "path": entry_path,
                "depth": depth,
                "size_bytes": 0,
                "logical_size_bytes": 0,
                "file_count": 0,
                "directory_count": 0,
                "shared_inode_count": 0,
                "modified_at": 0.0,
                "logical_seen": set(),
                "signals": set(),
            }
            entry_states[key] = state
        return state

    def update_entry(
        state: dict[str, object],
        path: Path,
        file_stat: os.stat_result,
        *,
        globally_unique: bool,
    ) -> None:
        inode_key = _inode_key(file_stat, path)
        logical_seen = state["logical_seen"]
        assert isinstance(logical_seen, set)
        if inode_key not in logical_seen:
            logical_seen.add(inode_key)
            state["logical_size_bytes"] = int(state["logical_size_bytes"]) + _allocated_bytes(
                file_stat
            )
        if globally_unique:
            state["size_bytes"] = int(state["size_bytes"]) + _allocated_bytes(file_stat)
        else:
            state["shared_inode_count"] = int(state["shared_inode_count"]) + 1
        if stat.S_ISDIR(file_stat.st_mode):
            state["directory_count"] = int(state["directory_count"]) + 1
        elif stat.S_ISREG(file_stat.st_mode):
            state["file_count"] = int(state["file_count"]) + 1
        state["modified_at"] = max(
            float(state["modified_at"]),
            float(getattr(file_stat, "st_mtime", 0.0) or 0.0),
        )
        signals = state["signals"]
        assert isinstance(signals, set)
        lowered_name = path.name.lower()
        if lowered_name.startswith("data-migration-"):
            signals.add("migration")
        if lowered_name.startswith("changxiang_mirror"):
            signals.add("changxiang")
        if lowered_name == "code":
            signals.add("code")
        if lowered_name.startswith(("predeploy-", "release-", "staging-")):
            signals.add("deployment")
        if any(token in lowered_name for token in ("service", "supervisor", "tls", "mailbox")):
            signals.add("service_config")

    def consume(
        path: Path,
        file_stat: os.stat_result,
        *,
        root: Path | None = None,
        child: Path | None = None,
    ) -> bool:
        nonlocal size_bytes, file_count, directory_count
        if stat.S_ISLNK(file_stat.st_mode):
            return False
        if expected_device is not None and int(file_stat.st_dev) != expected_device:
            errors.append(f"different_filesystem:{path}")
            return False
        inode_key = _inode_key(file_stat, path)
        globally_unique = inode_key not in shared_seen
        if collect_entries and root is not None:
            update_entry(
                entry_state(root, root, 0),
                path,
                file_stat,
                globally_unique=globally_unique,
            )
            if child is not None:
                update_entry(
                    entry_state(root, child, 1),
                    path,
                    file_stat,
                    globally_unique=globally_unique,
                )
        if not globally_unique:
            return False
        shared_seen.add(inode_key)
        size_bytes += _allocated_bytes(file_stat)
        if stat.S_ISDIR(file_stat.st_mode):
            directory_count += 1
            return True
        if stat.S_ISREG(file_stat.st_mode):
            file_count += 1
        return False

    for root in roots:
        try:
            root_stat = root.lstat()
        except FileNotFoundError:
            missing_roots += 1
            errors.append(f"missing:{root}")
            continue
        except OSError as exc:
            errors.append(f"root_error:{root}:{type(exc).__name__}")
            continue

        if stat.S_ISLNK(root_stat.st_mode):
            errors.append(f"symlink_skipped:{root}")
            continue
        if expected_device is not None and int(root_stat.st_dev) != expected_device:
            errors.append(f"different_filesystem:{root}")
            continue

        existing_roots += 1
        should_descend = consume(root, root_stat, root=root)
        if not should_descend:
            continue

        stack: list[tuple[Path, Path | None]] = [(root, None)]
        while stack:
            current, current_child = stack.pop()
            try:
                with os.scandir(current) as entries:
                    scanned_entries = entries
                    if current == root:
                        # Backup batches are direct children of the configured
                        # roots. Sorting only this shallow layer makes hard-link
                        # attribution stable without materializing large trees.
                        # The traversal stack is LIFO, so enqueue the shallow
                        # children in reverse lexical order to visit the oldest
                        # timestamp/name first and keep hard-link attribution
                        # deterministic.
                        scanned_entries = iter(
                            sorted(entries, key=lambda item: item.name, reverse=True)
                        )
                    for entry in scanned_entries:
                        entry_path = Path(entry.path)
                        entry_child = entry_path if current == root else current_child
                        try:
                            entry_stat = entry.stat(follow_symlinks=False)
                        except OSError as exc:
                            errors.append(f"stat_error:{entry_path}:{type(exc).__name__}")
                            continue
                        if stat.S_ISLNK(entry_stat.st_mode):
                            continue
                        if consume(
                            entry_path,
                            entry_stat,
                            root=root,
                            child=entry_child,
                        ):
                            stack.append((entry_path, entry_child))
            except OSError as exc:
                errors.append(f"scan_error:{current}:{type(exc).__name__}")

    read_errors = [
        error
        for error in errors
        if not error.startswith("missing:") and not error.startswith("different_filesystem:")
    ]
    if read_errors:
        status = "partial" if existing_roots else "unavailable"
    elif existing_roots:
        status = "partial" if missing_roots else "ok"
    else:
        status = "unavailable"
    detailed_entries: tuple[_ScanEntry, ...] = ()
    if collect_entries:
        detailed_entries = tuple(
            _ScanEntry(
                root_path=str(state["root_path"]),
                path=str(state["path"]),
                depth=int(state["depth"]),
                size_bytes=max(int(state["size_bytes"]), 0),
                logical_size_bytes=max(int(state["logical_size_bytes"]), 0),
                file_count=max(int(state["file_count"]), 0),
                directory_count=max(int(state["directory_count"]), 0),
                shared_inode_count=max(int(state["shared_inode_count"]), 0),
                modified_at=max(float(state["modified_at"]), 0.0),
                signals=tuple(sorted(str(signal) for signal in state["signals"])),
            )
            for state in sorted(
                entry_states.values(),
                key=lambda item: (
                    int(item["depth"]),
                    str(item["root_path"]),
                    -int(item["size_bytes"]),
                    str(item["path"]),
                ),
            )
        )
    return _ScanResult(
        size_bytes=max(size_bytes, 0),
        file_count=file_count,
        directory_count=directory_count,
        status=status,
        errors=tuple(errors),
        paths=tuple(str(path) for path in roots),
        existing_roots=existing_roots,
        missing_roots=missing_roots,
        entries=detailed_entries,
    )


def _path_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _scan_result_from_state(state: Mapping[str, object]) -> _ScanResult:
    errors = tuple(str(error) for error in state.get("errors", ()))
    existing_roots = int(state.get("existing_roots", 0) or 0)
    missing_roots = int(state.get("missing_roots", 0) or 0)
    read_errors = [
        error
        for error in errors
        if not error.startswith("missing:") and not error.startswith("different_filesystem:")
    ]
    if read_errors:
        status = "partial" if existing_roots else "unavailable"
    elif existing_roots:
        status = "partial" if missing_roots else "ok"
    else:
        status = "unavailable"
    return _ScanResult(
        size_bytes=max(int(state.get("size_bytes", 0) or 0), 0),
        file_count=max(int(state.get("file_count", 0) or 0), 0),
        directory_count=max(int(state.get("directory_count", 0) or 0), 0),
        status=status,
        errors=errors,
        paths=tuple(str(path) for path in state.get("paths", ())),
        existing_roots=existing_roots,
        missing_roots=missing_roots,
    )


def _scan_runtime_tree(
    runtime_dir: Path,
    *,
    legacy_roots: Mapping[str, Sequence[Path]],
    category_roots: Mapping[str, Sequence[Path]],
    seen_inodes: set[tuple[object, ...]],
    expected_device: int | None,
) -> tuple[_ScanResult, dict[str, _ScanResult], dict[str, _ScanResult]]:
    """Scan runtime once while building both legacy and UI breakdowns.

    Legacy measurements may overlap (for example product assets are inside the
    product library), while UI categories are exclusive and use first-match
    attribution. This keeps every displayed category additive without walking
    large runtime trees two or three times in a synchronous web request.
    """

    runtime_root = Path(os.path.abspath(os.fspath(Path(runtime_dir).expanduser())))

    def normalize_roots(raw_roots: Mapping[str, Sequence[Path]]) -> dict[str, tuple[Path, ...]]:
        return {
            str(key): tuple(
                Path(os.path.abspath(os.fspath(Path(path).expanduser())))
                for path in paths
                if path is not None
            )
            for key, paths in raw_roots.items()
        }

    normalized_legacy = normalize_roots(legacy_roots)
    normalized_categories = normalize_roots(category_roots)

    def new_state(paths: Sequence[Path]) -> dict[str, object]:
        return {
            "size_bytes": 0,
            "file_count": 0,
            "directory_count": 0,
            "errors": [],
            "paths": tuple(paths),
            "existing_roots": 0,
            "missing_roots": 0,
            "seen": set(),
        }

    total_state = new_state((runtime_root,))
    legacy_states = {key: new_state(paths) for key, paths in normalized_legacy.items()}
    category_states = {key: new_state(paths) for key, paths in normalized_categories.items()}

    def inspect_configured_roots(states: Mapping[str, dict[str, object]]) -> None:
        for state in states.values():
            errors = state["errors"]
            assert isinstance(errors, list)
            for root in state["paths"]:
                assert isinstance(root, Path)
                if not _path_within(root, runtime_root):
                    errors.append(f"outside_runtime:{root}")
                    continue
                try:
                    root_stat = root.lstat()
                except FileNotFoundError:
                    state["missing_roots"] = int(state["missing_roots"]) + 1
                    errors.append(f"missing:{root}")
                    continue
                except OSError as exc:
                    errors.append(f"root_error:{root}:{type(exc).__name__}")
                    continue
                if stat.S_ISLNK(root_stat.st_mode):
                    errors.append(f"symlink_skipped:{root}")
                    continue
                if expected_device is not None and int(root_stat.st_dev) != expected_device:
                    errors.append(f"different_filesystem:{root}")
                    continue
                state["existing_roots"] = int(state["existing_roots"]) + 1

    inspect_configured_roots(legacy_states)
    inspect_configured_roots(category_states)

    def matching_keys(path: Path, roots: Mapping[str, tuple[Path, ...]]) -> list[str]:
        return [
            key
            for key, candidates in roots.items()
            if any(_path_within(path, candidate) for candidate in candidates)
        ]

    def consume_state(state: dict[str, object], path: Path, file_stat: os.stat_result) -> bool:
        if stat.S_ISLNK(file_stat.st_mode):
            return False
        if expected_device is not None and int(file_stat.st_dev) != expected_device:
            errors = state["errors"]
            assert isinstance(errors, list)
            errors.append(f"different_filesystem:{path}")
            return False
        inode_key = _inode_key(file_stat, path)
        state_seen = state["seen"]
        assert isinstance(state_seen, set)
        if inode_key in state_seen:
            return False
        state_seen.add(inode_key)
        state["size_bytes"] = int(state["size_bytes"]) + _allocated_bytes(file_stat)
        if stat.S_ISDIR(file_stat.st_mode):
            state["directory_count"] = int(state["directory_count"]) + 1
            return True
        if stat.S_ISREG(file_stat.st_mode):
            state["file_count"] = int(state["file_count"]) + 1
        return False

    try:
        root_stat = runtime_root.lstat()
    except FileNotFoundError:
        total_state["missing_roots"] = 1
        total_state["errors"].append(f"missing:{runtime_root}")
        return (
            _scan_result_from_state(total_state),
            {key: _scan_result_from_state(state) for key, state in legacy_states.items()},
            {key: _scan_result_from_state(state) for key, state in category_states.items()},
        )
    except OSError as exc:
        total_state["errors"].append(f"root_error:{runtime_root}:{type(exc).__name__}")
        return (
            _scan_result_from_state(total_state),
            {key: _scan_result_from_state(state) for key, state in legacy_states.items()},
            {key: _scan_result_from_state(state) for key, state in category_states.items()},
        )

    if stat.S_ISLNK(root_stat.st_mode):
        total_state["errors"].append(f"symlink_skipped:{runtime_root}")
        return (
            _scan_result_from_state(total_state),
            {key: _scan_result_from_state(state) for key, state in legacy_states.items()},
            {key: _scan_result_from_state(state) for key, state in category_states.items()},
        )
    if expected_device is not None and int(root_stat.st_dev) != expected_device:
        total_state["errors"].append(f"different_filesystem:{runtime_root}")
        return (
            _scan_result_from_state(total_state),
            {key: _scan_result_from_state(state) for key, state in legacy_states.items()},
            {key: _scan_result_from_state(state) for key, state in category_states.items()},
        )

    total_state["existing_roots"] = 1
    total_state["seen"] = seen_inodes
    category_seen: set[tuple[object, ...]] = set()

    def consume(path: Path, file_stat: os.stat_result) -> bool:
        should_descend = consume_state(total_state, path, file_stat)
        for key in matching_keys(path, normalized_legacy):
            consume_state(legacy_states[key], path, file_stat)
        category_matches = matching_keys(path, normalized_categories)
        category_inode = _inode_key(file_stat, path)
        if category_matches and category_inode not in category_seen:
            category_seen.add(category_inode)
            consume_state(category_states[category_matches[0]], path, file_stat)
        return should_descend

    if not consume(runtime_root, root_stat):
        return (
            _scan_result_from_state(total_state),
            {key: _scan_result_from_state(state) for key, state in legacy_states.items()},
            {key: _scan_result_from_state(state) for key, state in category_states.items()},
        )

    stack = [runtime_root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    entry_path = Path(entry.path)
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        total_state["errors"].append(f"stat_error:{entry_path}:{type(exc).__name__}")
                        for key in matching_keys(entry_path, normalized_legacy):
                            legacy_states[key]["errors"].append(
                                f"stat_error:{entry_path}:{type(exc).__name__}"
                            )
                        category_matches = matching_keys(entry_path, normalized_categories)
                        if category_matches:
                            category_states[category_matches[0]]["errors"].append(
                                f"stat_error:{entry_path}:{type(exc).__name__}"
                            )
                        continue
                    if stat.S_ISLNK(entry_stat.st_mode):
                        continue
                    if consume(entry_path, entry_stat):
                        stack.append(entry_path)
        except OSError as exc:
            total_state["errors"].append(f"scan_error:{current}:{type(exc).__name__}")
            for key in matching_keys(current, normalized_legacy):
                legacy_states[key]["errors"].append(f"scan_error:{current}:{type(exc).__name__}")
            category_matches = matching_keys(current, normalized_categories)
            if category_matches:
                category_states[category_matches[0]]["errors"].append(
                    f"scan_error:{current}:{type(exc).__name__}"
                )

    return (
        _scan_result_from_state(total_state),
        {key: _scan_result_from_state(state) for key, state in legacy_states.items()},
        {key: _scan_result_from_state(state) for key, state in category_states.items()},
    )


def _scan_tone(status: str) -> str:
    if status == "ok":
        return "ok"
    if status == "partial":
        return "warn"
    return "muted"


def _scan_status_label(status: str) -> str:
    return {
        "ok": "扫描完整",
        "partial": "部分目录不可用",
        "unavailable": "暂不可用",
    }.get(status, "状态未知")


def _timestamp_label(value: float) -> str:
    if value <= 0:
        return "时间未知"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))


def _backup_kind(entry: _ScanEntry) -> tuple[str, str, str]:
    path = Path(entry.path)
    root = Path(entry.root_path)
    lowered_name = path.name.lower()
    signals = set(entry.signals)
    if "migration" in signals or lowered_name.startswith("data-migration-"):
        return (
            "migration",
            "数据迁移回滚",
            "数据盘切换时保留的短期回滚副本，迁移验收后才可单独确认是否清理。",
        )
    if "changxiang" in signals and "code" in signals:
        return (
            "changxiang_bundle",
            "畅想镜像与代码整包",
            "旧畅想镜像数据与当时代码的整包快照，不是当前运行目录。",
        )
    if "changxiang" in signals:
        return (
            "changxiang",
            "畅想镜像备份",
            "旧畅想镜像或局部功能备份，不是当前数据盘中的运行数据。",
        )
    if "service_config" in signals or any(
        token in lowered_name for token in ("service", "supervisor", "tls", "mailbox")
    ):
        return (
            "service_config",
            "服务与配置备份",
            "服务、证书、邮箱或守护进程配置的变更前副本。",
        )
    if root.parent == Path("/opt") or "deployment" in signals:
        return (
            "deployment",
            "程序发布前备份",
            "工具代码、模板、静态文件或发布前局部副本。",
        )
    return (
        "general",
        "工作台历史备份",
        "人工或旧发布流程保留的历史副本，当前不会自动删除。",
    )


def _backup_inventory(
    result: _ScanResult,
    *,
    scanned_at: float,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    root_entries = [entry for entry in result.entries if entry.depth == 0]
    child_entries = [entry for entry in result.entries if entry.depth == 1]
    child_counts: dict[str, int] = {}
    for entry in child_entries:
        child_counts[entry.root_path] = child_counts.get(entry.root_path, 0) + 1

    roots: list[dict[str, object]] = []
    for entry in sorted(root_entries, key=lambda item: (-item.size_bytes, item.path)):
        root_path = Path(entry.path)
        roots.append(
            {
                "name": root_path.name or "根目录",
                "size_bytes": entry.size_bytes,
                "size_label": format_storage_bytes(entry.size_bytes),
                "file_count": entry.file_count,
                "directory_count": entry.directory_count,
                "modified_at": entry.modified_at,
                "modified_at_label": _timestamp_label(entry.modified_at),
                "child_count": child_counts.get(entry.path, 0),
                "path_hint": root_path.name or "根目录",
            }
        )

    inventory: list[dict[str, object]] = []
    for entry in sorted(
        child_entries,
        key=lambda item: (-item.size_bytes, -item.modified_at, item.path),
    ):
        path = Path(entry.path)
        root = Path(entry.root_path)
        kind, kind_label, kind_note = _backup_kind(entry)
        shared_bytes = max(entry.logical_size_bytes - entry.size_bytes, 0)
        uses_hardlinks = shared_bytes > 0 or entry.shared_inode_count > 0
        age_days = (
            max(int((scanned_at - entry.modified_at) // 86400), 0)
            if entry.modified_at > 0
            else None
        )
        note = kind_note
        if uses_hardlinks:
            note = (
                f"{kind_note} 含硬链接共享内容：本行显示实际新增占用，"
                "逻辑大小仅用于理解快照完整度，不能再次相加。"
            )
        inventory.append(
            {
                "name": path.name or "根目录内容",
                "root_name": root.name or "根目录",
                "kind": kind,
                "kind_label": kind_label,
                "size_bytes": entry.size_bytes,
                "size_label": format_storage_bytes(entry.size_bytes),
                "logical_size_bytes": entry.logical_size_bytes,
                "logical_size_label": format_storage_bytes(entry.logical_size_bytes),
                "shared_bytes": shared_bytes,
                "shared_label": format_storage_bytes(shared_bytes),
                "uses_hardlinks": uses_hardlinks,
                "file_count": entry.file_count,
                "directory_count": entry.directory_count,
                "shared_inode_count": entry.shared_inode_count,
                "modified_at": entry.modified_at,
                "modified_at_label": _timestamp_label(entry.modified_at),
                "age_days": age_days,
                "path_hint": f"{root.name}/{path.name}",
                "note": note,
                "tone": "watch" if kind in {"migration", "changxiang_bundle", "changxiang"} else "muted",
            }
        )
    return roots, inventory


def _component(
    *,
    key: str,
    label: str,
    result: _ScanResult,
    total_bytes: int,
    description: str,
    paths: Sequence[Path],
    included: bool = False,
) -> dict[str, object]:
    size = max(int(result.size_bytes), 0)
    percent = round((size / total_bytes) * 100, 1) if total_bytes else 0.0
    return {
        "key": key,
        "label": label,
        "size_bytes": size,
        "size_label": format_storage_bytes(size),
        "percent": percent,
        "description": description,
        "path_hint": _friendly_path_hint(paths, label) if paths else "",
        "tone": _scan_tone(result.status),
        "status": result.status,
        "status_label": _scan_status_label(result.status),
        "included": bool(included),
        "file_count": int(result.file_count),
        "directory_count": int(result.directory_count),
        "paths": list(result.paths),
        "errors": list(result.errors),
    }


def _empty_scan(size_bytes: int = 0) -> _ScanResult:
    return _ScanResult(
        size_bytes=max(int(size_bytes), 0),
        file_count=0,
        directory_count=0,
        status="ok",
        errors=(),
        paths=(),
        existing_roots=0,
        missing_roots=0,
    )


def _capacity_status(*, used_percent: float, free_percent: float, free_bytes: int) -> tuple[str, str, str]:
    if used_percent >= 90 or free_percent <= 5 or free_bytes < 2 * _GIB:
        return "critical", "容量严重不足", "critical"
    if used_percent >= 80 or free_percent <= 10 or free_bytes < 5 * _GIB:
        return "warning", "容量需要处理", "warning"
    if used_percent >= 70:
        return "notice", "容量需要关注", "watch"
    return "healthy", "容量健康", "ok"


def _filesystem_capacity(configured_path: Path) -> dict[str, object]:
    target = _nearest_existing_path(Path(configured_path))
    filesystem_error = ""
    try:
        filesystem_stat = os.statvfs(target)
        fragment_size = int(
            getattr(filesystem_stat, "f_frsize", 0)
            or getattr(filesystem_stat, "f_bsize", 0)
            or 1
        )
        total_bytes = max(int(filesystem_stat.f_blocks) * fragment_size, 0)
        available_bytes = max(int(filesystem_stat.f_bavail) * fragment_size, 0)
        free_including_reserved = max(int(filesystem_stat.f_bfree) * fragment_size, 0)
        used_bytes = max(total_bytes - free_including_reserved, 0)
        reserved_bytes = max(free_including_reserved - available_bytes, 0)
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        total_bytes = 0
        available_bytes = 0
        used_bytes = 0
        reserved_bytes = 0
        filesystem_error = type(exc).__name__

    try:
        device = int(target.stat().st_dev)
    except OSError:
        device = None

    used_percent = round((used_bytes / total_bytes) * 100, 1) if total_bytes else 0.0
    free_percent = round((available_bytes / total_bytes) * 100, 1) if total_bytes else 0.0
    reserved_percent = round((reserved_bytes / total_bytes) * 100, 1) if total_bytes else 0.0
    if total_bytes:
        capacity_status, capacity_status_label, capacity_status_tone = _capacity_status(
            used_percent=used_percent,
            free_percent=free_percent,
            free_bytes=available_bytes,
        )
    else:
        capacity_status, capacity_status_label, capacity_status_tone = (
            "unavailable",
            "容量数据不可用",
            "muted",
        )
    return {
        "target": target,
        "device": device,
        "filesystem_error": filesystem_error,
        "total_bytes": total_bytes,
        "used_bytes": used_bytes,
        "free_bytes": available_bytes,
        "reserved_bytes": reserved_bytes,
        "used_percent": used_percent,
        "free_percent": free_percent,
        "reserved_percent": reserved_percent,
        "total_label": format_storage_bytes(total_bytes),
        "used_label": format_storage_bytes(used_bytes),
        "free_label": format_storage_bytes(available_bytes),
        "reserved_label": format_storage_bytes(reserved_bytes),
        "capacity_status": capacity_status,
        "capacity_status_label": capacity_status_label,
        "capacity_status_tone": capacity_status_tone,
    }


def _capacity_warning(volume_label: str, capacity_status: str) -> str:
    if capacity_status == "critical":
        return f"{volume_label}可用空间严重不足，请暂停非必要大文件任务并尽快处理。"
    if capacity_status == "warning":
        return f"{volume_label}可用空间偏低，请检查近期增长来源。"
    if capacity_status == "notice":
        return f"{volume_label}使用率已超过 70%，建议关注近期增长来源。"
    if capacity_status == "unavailable":
        return f"{volume_label}容量暂时无法读取，请检查挂载状态。"
    return ""


def _overall_capacity_status(
    system_capacity: Mapping[str, object],
    data_capacity: Mapping[str, object],
    *,
    storage_split: bool,
) -> tuple[str, str, str]:
    if not storage_split:
        return (
            str(data_capacity["capacity_status"]),
            str(data_capacity["capacity_status_label"]),
            str(data_capacity["capacity_status_tone"]),
        )
    capacities = (("系统盘", system_capacity), ("数据盘", data_capacity))
    if any(capacity["capacity_status"] == "unavailable" for _label, capacity in capacities):
        return "unavailable", "双盘容量数据不完整", "muted"
    priority = {"healthy": 0, "notice": 1, "warning": 2, "critical": 3}
    worst_priority = max(priority.get(str(capacity["capacity_status"]), 4) for _label, capacity in capacities)
    worst = [
        (label, capacity)
        for label, capacity in capacities
        if priority.get(str(capacity["capacity_status"]), 4) == worst_priority
    ]
    if worst_priority == 0:
        return "healthy", "双盘容量健康", "ok"
    labels = "、".join(label for label, _capacity in worst)
    sample = worst[0][1]
    return (
        str(sample["capacity_status"]),
        f"{labels}{sample['capacity_status_label']}",
        str(sample["capacity_status_tone"]),
    )


class StorageMonitor:
    """Build cached, read-only snapshots of portal and system storage."""

    def __init__(self, paths: StoragePaths, cache_seconds: float = 300) -> None:
        self.paths = paths
        self.cache_seconds = max(float(cache_seconds), 0.0)
        self._lock = threading.Lock()
        self._cache: dict[str, object] | None = None
        self._cache_monotonic = 0.0

    def background_snapshot(self, force: bool = False) -> dict[str, object]:
        from .storage_background import background_snapshot
        return background_snapshot(self, force=force)

    def snapshot(self, force: bool = False) -> dict[str, object]:
        requested_at = time.monotonic()
        cached = self._cached_snapshot(requested_at, force=force)
        if cached is not None:
            return cached

        with self._lock:
            # A concurrent caller may have completed the expensive scan while
            # this caller was waiting. Coalesce both ordinary and forced reads.
            if force and self._cache is not None and self._cache_monotonic >= requested_at:
                return copy.deepcopy(self._cache)
            if not force:
                cached = self._cached_snapshot(time.monotonic(), force=False)
                if cached is not None:
                    return cached
            snapshot = self._build_snapshot()
            self._cache = copy.deepcopy(snapshot)
            self._cache_monotonic = time.monotonic()
            return copy.deepcopy(snapshot)

    def _cached_snapshot(self, now: float, *, force: bool) -> dict[str, object] | None:
        if force or self._cache is None:
            return None
        if now - self._cache_monotonic > self.cache_seconds:
            return None
        return copy.deepcopy(self._cache)

    def _build_snapshot(self) -> dict[str, object]:
        configured_target = Path(self.paths.filesystem_path or self.paths.runtime_dir)
        data_capacity = _filesystem_capacity(configured_target)
        system_configured_target = (
            Path(self.paths.system_filesystem_path)
            if self.paths.system_filesystem_path is not None
            else Path(self.paths.code_dirs[0])
            if self.paths.code_dirs
            else configured_target
        )
        system_capacity = _filesystem_capacity(system_configured_target)
        target = Path(data_capacity["target"])
        target_device = data_capacity["device"]
        system_device = system_capacity["device"]
        storage_split = bool(
            target_device is not None
            and system_device is not None
            and int(target_device) != int(system_device)
        )
        if not storage_split:
            # A single filesystem must use one coherent capacity sample.
            # Calling statvfs twice can observe a one-block change between the
            # data and system reads, which would make the additive component
            # rows differ from the headline used-space value.
            system_capacity = data_capacity
        total_bytes = int(data_capacity["total_bytes"])
        available_bytes = int(data_capacity["free_bytes"])
        used_bytes = int(data_capacity["used_bytes"])
        reserved_bytes = int(data_capacity["reserved_bytes"])
        used_percent = float(data_capacity["used_percent"])
        free_percent = float(data_capacity["free_percent"])
        reserved_percent = float(data_capacity["reserved_percent"])
        filesystem_error = str(data_capacity["filesystem_error"])

        runtime_specs = (
            (
                "product_library",
                "产品资料库",
                self.paths.product_library_dir,
                "产品资料库全部数据，已包含在工作台业务数据中。",
            ),
            (
                "product_assets",
                "产品附件",
                self.paths.product_assets_dir,
                "产品图片、CAD 和 3D 样等附件，已包含在产品资料库中。",
            ),
            (
                "product_inbox",
                "原始资料",
                self.paths.product_inbox_dir,
                "设计同事上传的原始资料批次，已包含在产品资料库中。",
            ),
            (
                "changxiang_images",
                "业务图片缓存",
                self.paths.changxiang_image_cache_dir,
                "业务图片缓存，已包含在工作台业务数据中。",
            ),
            (
                "upload_archive",
                "上传文件归档",
                self.paths.upload_archive_dir,
                "站点通用上传历史，已包含在工作台业务数据中。",
            ),
            (
                "generated_archive",
                "生成结果归档",
                self.paths.generated_archive_dir,
                "站点通用生成结果，已包含在工作台业务数据中。",
            ),
        )
        legacy_roots = {
            key: (Path(optional_path),) if optional_path is not None else ()
            for key, _label, optional_path, _description in runtime_specs
        }
        category_roots = {
            key: tuple(Path(path) for path in raw_paths)
            for key, _label, raw_paths, _description in self.paths.runtime_categories
        }
        runtime_seen: set[tuple[object, ...]] = set()
        runtime_result, runtime_results, runtime_category_results = _scan_runtime_tree(
            Path(self.paths.runtime_dir),
            legacy_roots=legacy_roots,
            category_roots=category_roots,
            seen_inodes=runtime_seen,
            expected_device=int(target_device) if target_device is not None else None,
        )
        backup_paths = tuple(Path(path) for path in self.paths.backup_dirs)
        temp_paths = tuple(Path(path) for path in self.paths.release_temp_dirs)
        code_paths = tuple(Path(path) for path in self.paths.code_dirs)
        log_paths = tuple(Path(path) for path in self.paths.log_dirs)
        system_seen = runtime_seen if not storage_split else set()
        expected_system_device = int(system_device) if system_device is not None else None
        backup_result = _scan_paths(
            backup_paths,
            seen_inodes=system_seen,
            expected_device=expected_system_device,
            collect_entries=True,
        )
        temp_result = _scan_paths(
            temp_paths,
            seen_inodes=system_seen,
            expected_device=expected_system_device,
        )
        code_result = _scan_paths(
            code_paths,
            seen_inodes=system_seen,
            expected_device=expected_system_device,
        )
        log_result = _scan_paths(
            log_paths,
            seen_inodes=system_seen,
            expected_device=expected_system_device,
        )

        system_components: list[dict[str, object]] = []
        if not storage_split:
            system_components.append(
                _component(
                    key="runtime",
                    label="工作台业务数据",
                    result=runtime_result,
                    total_bytes=int(system_capacity["used_bytes"]),
                    description="工作台数据库、上传、生成结果和业务缓存的实际磁盘块占用。",
                    paths=(Path(self.paths.runtime_dir),),
                )
            )
        system_components.extend(
            [
                _component(
                    key="backups",
                    label="历史备份",
                    result=backup_result,
                    total_bytes=int(system_capacity["used_bytes"]),
                    description="部署与回滚备份；跨目录硬链接只计一次。",
                    paths=backup_paths,
                ),
                _component(
                    key="release_temp",
                    label="发布临时文件",
                    result=temp_result,
                    total_bytes=int(system_capacity["used_bytes"]),
                    description="明确配置的发布 staging、测试缓存和传输包。",
                    paths=temp_paths,
                ),
                _component(
                    key="application_code",
                    label="工作台代码",
                    result=code_result,
                    total_bytes=int(system_capacity["used_bytes"]),
                    description="当前应用代码及明确纳入统计的依赖。",
                    paths=code_paths,
                ),
                _component(
                    key="system_logs",
                    label="系统日志",
                    result=log_result,
                    total_bytes=int(system_capacity["used_bytes"]),
                    description="明确配置的工作台相关系统日志。",
                    paths=log_paths,
                ),
            ]
        )
        known_system_bytes = sum(int(component["size_bytes"]) for component in system_components)
        other_system_bytes = max(int(system_capacity["used_bytes"]) - known_system_bytes, 0)
        system_components.append(
            _component(
                key="other_system",
                label="其他系统与依赖",
                result=_empty_scan(other_system_bytes),
                total_bytes=int(system_capacity["used_bytes"]),
                description="磁盘已用空间扣除上述互不重复目录后的其余占用。",
                paths=(),
            )
        )

        runtime_components: list[dict[str, object]] = []
        for key, label, optional_path, description in runtime_specs:
            paths = (Path(optional_path),) if optional_path is not None else ()
            result = runtime_results[key]
            runtime_components.append(
                _component(
                    key=key,
                    label=label,
                    result=result,
                    total_bytes=runtime_result.size_bytes,
                    description=description,
                    paths=paths,
                    included=True,
                )
            )

        runtime_component_results: list[_ScanResult] = []
        if self.paths.runtime_categories:
            runtime_components = []
            for key, label, raw_paths, description in self.paths.runtime_categories:
                category_paths = tuple(Path(path) for path in raw_paths)
                category_result = runtime_category_results[key]
                runtime_component_results.append(category_result)
                runtime_components.append(
                    _component(
                        key=key,
                        label=label,
                        result=category_result,
                        total_bytes=runtime_result.size_bytes,
                        description=description,
                        paths=category_paths,
                        included=True,
                    )
                )
            categorized_runtime_bytes = sum(int(item["size_bytes"]) for item in runtime_components)
            other_runtime_bytes = max(runtime_result.size_bytes - categorized_runtime_bytes, 0)
            if other_runtime_bytes:
                runtime_components.append(
                    _component(
                        key="other_runtime",
                        label="其他业务数据",
                        result=_empty_scan(other_runtime_bytes),
                        total_bytes=runtime_result.size_bytes,
                        description="runtime 根目录文件及未单列的小型业务模块。",
                        paths=(),
                        included=True,
                    )
                )

        required_read_error = runtime_result.had_read_error
        optional_read_error = any(
            result.had_read_error
            for result in (backup_result, temp_result, code_result, log_result)
        )
        runtime_detail_error = any(result.had_read_error for result in runtime_results.values()) or any(
            result.had_read_error for result in runtime_component_results
        )
        system_filesystem_error = str(system_capacity["filesystem_error"])
        if filesystem_error and runtime_result.status == "unavailable":
            scan_status = "unavailable"
        elif (
            filesystem_error
            or system_filesystem_error
            or runtime_result.status == "unavailable"
            or required_read_error
            or optional_read_error
            or runtime_detail_error
        ):
            scan_status = "partial"
        else:
            scan_status = "ok"

        capacity_status = str(data_capacity["capacity_status"])
        capacity_status_label = str(data_capacity["capacity_status_label"])
        capacity_status_tone = str(data_capacity["capacity_status_tone"])
        overall_capacity_status, overall_capacity_status_label, overall_capacity_status_tone = (
            _overall_capacity_status(
                system_capacity,
                data_capacity,
                storage_split=storage_split,
            )
        )
        system_warning = _capacity_warning("系统盘", str(system_capacity["capacity_status"]))
        data_warning = _capacity_warning("数据盘" if storage_split else "服务器磁盘", capacity_status)
        warning = " ".join(item for item in (system_warning, data_warning) if item)
        if scan_status != "ok":
            scan_warning = "部分目录暂时无法完整读取，分类数字可能低于实际占用。"
            warning = f"{warning} {scan_warning}".strip()

        product_result = runtime_results["product_library"]
        product_assets_result = runtime_results["product_assets"]
        product_inbox_result = runtime_results["product_inbox"]
        changxiang_images_result = runtime_results["changxiang_images"]
        upload_result = runtime_results["upload_archive"]
        generated_result = runtime_results["generated_archive"]
        scanned_at = time.time()
        backup_roots, backup_entries = _backup_inventory(
            backup_result,
            scanned_at=scanned_at,
        )
        return {
            # Legacy keys retained while the page and existing callers migrate.
            "target_path": str(target),
            "runtime_path": str(self.paths.runtime_dir),
            "product_library_path": str(self.paths.product_library_dir or ""),
            "changxiang_image_cache_path": str(self.paths.changxiang_image_cache_dir or ""),
            "total_bytes": total_bytes,
            "used_bytes": used_bytes,
            "free_bytes": available_bytes,
            "used_percent": used_percent,
            "free_percent": free_percent,
            "total_label": format_storage_bytes(total_bytes),
            "used_label": format_storage_bytes(used_bytes),
            "free_label": format_storage_bytes(available_bytes),
            "runtime_total_bytes": runtime_result.size_bytes,
            "runtime_total_label": format_storage_bytes(runtime_result.size_bytes),
            "product_total_bytes": product_result.size_bytes,
            "product_total_label": format_storage_bytes(product_result.size_bytes),
            "product_assets_bytes": product_assets_result.size_bytes,
            "product_assets_label": format_storage_bytes(product_assets_result.size_bytes),
            "product_inbox_bytes": product_inbox_result.size_bytes,
            "product_inbox_label": format_storage_bytes(product_inbox_result.size_bytes),
            "changxiang_image_cache_bytes": changxiang_images_result.size_bytes,
            "changxiang_image_cache_label": format_storage_bytes(changxiang_images_result.size_bytes),
            "upload_archive_bytes": upload_result.size_bytes,
            "upload_archive_label": format_storage_bytes(upload_result.size_bytes),
            "generated_archive_bytes": generated_result.size_bytes,
            "generated_archive_label": format_storage_bytes(generated_result.size_bytes),
            # Explicit system/data volume capacity for split-disk deployments.
            "storage_split": storage_split,
            "system_total_bytes": int(system_capacity["total_bytes"]),
            "system_total_label": str(system_capacity["total_label"]),
            "system_used_bytes": int(system_capacity["used_bytes"]),
            "system_used_label": str(system_capacity["used_label"]),
            "system_free_bytes": int(system_capacity["free_bytes"]),
            "system_free_label": str(system_capacity["free_label"]),
            "system_used_percent": float(system_capacity["used_percent"]),
            "system_free_percent": float(system_capacity["free_percent"]),
            "system_reserved_bytes": int(system_capacity["reserved_bytes"]),
            "system_reserved_label": str(system_capacity["reserved_label"]),
            "system_reserved_percent": float(system_capacity["reserved_percent"]),
            "system_capacity_status": str(system_capacity["capacity_status"]),
            "system_capacity_status_label": str(system_capacity["capacity_status_label"]),
            "system_capacity_status_tone": str(system_capacity["capacity_status_tone"]),
            "system_warning": system_warning,
            "data_total_bytes": total_bytes,
            "data_total_label": str(data_capacity["total_label"]),
            "data_used_bytes": used_bytes,
            "data_used_label": str(data_capacity["used_label"]),
            "data_free_bytes": available_bytes,
            "data_free_label": str(data_capacity["free_label"]),
            "data_used_percent": used_percent,
            "data_free_percent": free_percent,
            "data_reserved_bytes": reserved_bytes,
            "data_reserved_label": str(data_capacity["reserved_label"]),
            "data_reserved_percent": reserved_percent,
            "data_capacity_status": capacity_status,
            "data_capacity_status_label": capacity_status_label,
            "data_capacity_status_tone": capacity_status_tone,
            "data_warning": data_warning,
            "overall_capacity_status": overall_capacity_status,
            "overall_capacity_status_label": overall_capacity_status_label,
            "overall_capacity_status_tone": overall_capacity_status_tone,
            # New reconciled capacity and component model.
            "reserved_bytes": reserved_bytes,
            "reserved_label": format_storage_bytes(reserved_bytes),
            "reserved_percent": reserved_percent,
            "known_system_bytes": known_system_bytes,
            "known_system_label": format_storage_bytes(known_system_bytes),
            "other_system_bytes": other_system_bytes,
            "other_system_label": format_storage_bytes(other_system_bytes),
            "system_components": system_components,
            "runtime_components": runtime_components,
            "backup_total_bytes": backup_result.size_bytes,
            "backup_total_label": format_storage_bytes(backup_result.size_bytes),
            "backup_root_count": len(backup_roots),
            "backup_entry_count": len(backup_entries),
            "backup_file_count": backup_result.file_count,
            "backup_directory_count": backup_result.directory_count,
            "backup_roots": backup_roots,
            "backup_entries": backup_entries,
            "scan_status": scan_status,
            "scan_status_label": _scan_status_label(scan_status),
            "status_tone": _scan_tone(scan_status),
            "capacity_status": capacity_status,
            "capacity_status_label": capacity_status_label,
            "capacity_status_tone": capacity_status_tone,
            "warning": warning,
            "scanned_at": scanned_at,
            "checked_at": scanned_at,
            "checked_at_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(scanned_at)),
            "scan_details": {
                "filesystem_error": filesystem_error,
                "target_device": target_device,
                "system_filesystem_error": system_filesystem_error,
                "system_target_device": system_device,
                "accounted_system_bytes": sum(int(component["size_bytes"]) for component in system_components),
            },
        }


_SAFE_SNAPSHOT_KEYS = {
    "total_bytes",
    "used_bytes",
    "free_bytes",
    "used_percent",
    "free_percent",
    "total_label",
    "used_label",
    "free_label",
    "runtime_total_bytes",
    "runtime_total_label",
    "product_total_bytes",
    "product_total_label",
    "product_assets_bytes",
    "product_assets_label",
    "product_inbox_bytes",
    "product_inbox_label",
    "changxiang_image_cache_bytes",
    "changxiang_image_cache_label",
    "upload_archive_bytes",
    "upload_archive_label",
    "generated_archive_bytes",
    "generated_archive_label",
    "storage_split",
    "system_total_bytes",
    "system_total_label",
    "system_used_bytes",
    "system_used_label",
    "system_free_bytes",
    "system_free_label",
    "system_used_percent",
    "system_free_percent",
    "system_reserved_bytes",
    "system_reserved_label",
    "system_reserved_percent",
    "system_capacity_status",
    "system_capacity_status_label",
    "system_capacity_status_tone",
    "system_warning",
    "data_total_bytes",
    "data_total_label",
    "data_used_bytes",
    "data_used_label",
    "data_free_bytes",
    "data_free_label",
    "data_used_percent",
    "data_free_percent",
    "data_reserved_bytes",
    "data_reserved_label",
    "data_reserved_percent",
    "data_capacity_status",
    "data_capacity_status_label",
    "data_capacity_status_tone",
    "data_warning",
    "overall_capacity_status",
    "overall_capacity_status_label",
    "overall_capacity_status_tone",
    "reserved_bytes",
    "reserved_label",
    "reserved_percent",
    "known_system_bytes",
    "known_system_label",
    "other_system_bytes",
    "other_system_label",
    "system_components",
    "runtime_components",
    "backup_total_bytes",
    "backup_total_label",
    "backup_root_count",
    "backup_entry_count",
    "backup_file_count",
    "backup_directory_count",
    "backup_roots",
    "backup_entries",
    "scan_status",
    "scan_status_label",
    "status_tone",
    "capacity_status",
    "capacity_status_label",
    "capacity_status_tone",
    "warning",
    "scanned_at",
    "checked_at",
    "checked_at_label",
}

_SAFE_COMPONENT_KEYS = {
    "key",
    "label",
    "size_bytes",
    "size_label",
    "percent",
    "description",
    "path_hint",
    "tone",
    "status",
    "status_label",
    "included",
    "file_count",
    "directory_count",
}

_DETAIL_SNAPSHOT_KEYS = {
    "target_path",
    "runtime_path",
    "product_library_path",
    "changxiang_image_cache_path",
    "scan_details",
}

_DETAIL_COMPONENT_KEYS = {"paths", "errors"}

_SAFE_BACKUP_ROOT_KEYS = {
    "name",
    "size_bytes",
    "size_label",
    "file_count",
    "directory_count",
    "modified_at",
    "modified_at_label",
    "child_count",
    "path_hint",
}

_SAFE_BACKUP_ENTRY_KEYS = {
    "name",
    "root_name",
    "kind",
    "kind_label",
    "size_bytes",
    "size_label",
    "logical_size_bytes",
    "logical_size_label",
    "shared_bytes",
    "shared_label",
    "uses_hardlinks",
    "file_count",
    "directory_count",
    "shared_inode_count",
    "modified_at",
    "modified_at_label",
    "age_days",
    "path_hint",
    "note",
    "tone",
}


def sanitize_storage_snapshot(
    snapshot: Mapping[str, object],
    include_details: bool = False,
) -> dict[str, object]:
    """Return an API-safe copy of a snapshot.

    The default form is an allow-list and omits absolute paths, per-directory
    scan errors and filesystem device details. Admin-only server rendering may
    request ``include_details=True`` when those diagnostics are explicitly
    needed.
    """

    sanitized: dict[str, object] = {}
    allowed_snapshot_keys = set(_SAFE_SNAPSHOT_KEYS) | {"refreshing", "has_snapshot", "refresh_error"}
    if include_details:
        allowed_snapshot_keys.update(_DETAIL_SNAPSHOT_KEYS)
    for key in allowed_snapshot_keys:
        if key not in snapshot:
            continue
        value = snapshot[key]
        if key in {"system_components", "runtime_components"}:
            components: list[dict[str, object]] = []
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
                for raw_component in value:
                    if not isinstance(raw_component, Mapping):
                        continue
                    allowed_component_keys = set(_SAFE_COMPONENT_KEYS)
                    if include_details:
                        allowed_component_keys.update(_DETAIL_COMPONENT_KEYS)
                    components.append(
                        {
                            component_key: copy.deepcopy(raw_component[component_key])
                            for component_key in allowed_component_keys
                            if component_key in raw_component
                        }
                    )
            sanitized[key] = components
        elif key in {"backup_roots", "backup_entries"}:
            items: list[dict[str, object]] = []
            allowed_item_keys = (
                _SAFE_BACKUP_ROOT_KEYS if key == "backup_roots" else _SAFE_BACKUP_ENTRY_KEYS
            )
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
                for raw_item in value:
                    if not isinstance(raw_item, Mapping):
                        continue
                    items.append(
                        {
                            item_key: copy.deepcopy(raw_item[item_key])
                            for item_key in allowed_item_keys
                            if item_key in raw_item
                        }
                    )
            sanitized[key] = items
        else:
            sanitized[key] = copy.deepcopy(value)
    return sanitized


__all__ = [
    "StorageMonitor",
    "StoragePaths",
    "format_storage_bytes",
    "sanitize_storage_snapshot",
    "storage_deployment_parent",
]
