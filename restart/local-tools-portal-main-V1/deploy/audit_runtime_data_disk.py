#!/usr/bin/env python3
"""Read-only audit for the portal's already-mounted runtime data disk.

The production migration is complete: the data partition must be mounted
directly at ``/var/lib/local-tools-portal``.  The former staging path
``/mnt/local-tools-portal-data`` is forbidden.  This tool only reads host
state; it never formats, partitions, mounts, copies, deletes, edits fstab, or
controls a service.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from portal_tools.q8_data.storage_guard import (
    GIB,
    STOP_FREE_BYTES,
    STOP_USED_RATIO,
    StorageHeadroom,
    storage_headroom,
)

CAPACITY_TOLERANCE_BYTES = 64 * 1024**2
CANONICAL_RUNTIME_DIR = Path("/var/lib/local-tools-portal")
CANONICAL_CHANGXIANG_DIR = CANONICAL_RUNTIME_DIR / "changxiang_mirror"
FORBIDDEN_STAGING_DIR = Path("/mnt/local-tools-portal-data")
DEFAULT_CODE_DIR = Path("/opt/local-tools-portal")
COPY_PROGRAMS = frozenset({"cp", "dd", "rclone", "rsync", "tar"})
COPY_COMMAND_PATTERN = re.compile(
    r"(?:^|[\s/])(cp|dd|rclone|rsync|tar)(?:\s|$)"
)
BLOCKED_DEDICATED_PATHS = frozenset(
    {
        Path("/"),
        Path("/boot"),
        Path("/etc"),
        Path("/home"),
        Path("/opt"),
        Path("/usr"),
        Path("/var"),
        Path("/var/lib"),
    }
)
ALLOWED_FILESYSTEMS = frozenset({"ext4", "xfs"})


class AuditFailure(RuntimeError):
    """Raised when the audit cannot prove a required fact safely."""


@dataclass(frozen=True, slots=True)
class BlockDevice:
    path: str
    name: str
    device_type: str
    parent_path: str
    major_minor: str
    size_bytes: int
    read_only: bool
    filesystem: str
    uuid: str
    label: str
    mount_points: tuple[str, ...]
    child_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AuditCheck:
    name: str
    status: str
    message: str


@dataclass(frozen=True, slots=True)
class CopyProcess:
    pid: int
    program: str


@dataclass(frozen=True, slots=True)
class AuditRequest:
    device: str
    confirm_device: str
    expected_uuid: str
    expected_label: str
    expected_filesystem: str
    runtime_dir: Path
    forbidden_staging_dir: Path
    code_dir: Path
    env_file: Path
    fstab_file: Path
    service_name: str


@dataclass(frozen=True, slots=True)
class HostFacts:
    devices: tuple[BlockDevice, ...]
    root_major_minor: str
    process_rows: tuple[str, ...]
    service_state: str
    storage: StorageHeadroom
    code_mount_source: str
    configured_runtime: str
    fstab_text: str
    runtime_entry_count: int
    changxiang_is_dir: bool
    changxiang_entry_count: int
    forbidden_entry_count: int


class CommandRunner:
    """Minimal command runner limited to read-only inspection commands."""

    def run(
        self,
        command: Sequence[str],
        *,
        accepted_returncodes: Iterable[int] = (0,),
    ) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(
            list(command),
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode not in set(accepted_returncodes):
            executable = Path(command[0]).name if command else "command"
            raise AuditFailure(
                f"read-only command failed: {executable} "
                f"(exit={completed.returncode})"
            )
        return completed


def _normalized_path(raw_path: str | Path) -> str:
    return os.path.realpath(os.path.abspath(os.fspath(raw_path)))


def _absolute_path(raw_path: str | Path) -> Path:
    return Path(os.path.abspath(os.fspath(raw_path)))


def _normalize_mount_points(raw_value: object) -> tuple[str, ...]:
    if isinstance(raw_value, list):
        values = raw_value
    elif raw_value:
        values = [raw_value]
    else:
        values = []
    return tuple(
        sorted(
            {
                os.path.abspath(str(item))
                for item in values
                if str(item or "").strip()
            }
        )
    )


def flatten_lsblk(payload: dict[str, Any]) -> tuple[BlockDevice, ...]:
    """Flatten util-linux ``lsblk --json`` output deterministically."""

    flattened: list[BlockDevice] = []

    def visit(node: dict[str, Any], inherited_parent: str = "") -> None:
        raw_path = str(node.get("path") or "").strip()
        name = str(node.get("name") or "").strip()
        path = raw_path or (f"/dev/{name}" if name else "")
        if not path:
            raise AuditFailure("lsblk returned a block node without a path")
        children = [
            child
            for child in list(node.get("children") or [])
            if isinstance(child, dict)
        ]
        child_paths = tuple(
            str(child.get("path") or f"/dev/{child.get('name') or ''}").strip()
            for child in children
        )
        raw_parent = str(node.get("pkname") or inherited_parent or "").strip()
        if raw_parent and not raw_parent.startswith("/"):
            raw_parent = f"/dev/{raw_parent}"
        try:
            size_bytes = int(node.get("size") or 0)
        except (TypeError, ValueError) as exc:
            raise AuditFailure(f"lsblk returned an invalid size for {path}") from exc
        read_only = str(node.get("ro") or "0").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        flattened.append(
            BlockDevice(
                path=_normalized_path(path),
                name=name,
                device_type=str(node.get("type") or "").strip().lower(),
                parent_path=_normalized_path(raw_parent) if raw_parent else "",
                major_minor=str(node.get("maj:min") or "").strip(),
                size_bytes=size_bytes,
                read_only=read_only,
                filesystem=str(node.get("fstype") or "").strip().lower(),
                uuid=str(node.get("uuid") or "").strip().lower(),
                label=str(node.get("label") or "").strip(),
                mount_points=_normalize_mount_points(
                    node.get("mountpoints", node.get("mountpoint"))
                ),
                child_paths=tuple(
                    _normalized_path(child_path)
                    for child_path in child_paths
                    if child_path and not child_path.endswith("/dev/")
                ),
            )
        )
        for child in children:
            visit(child, path)

    for root in list(payload.get("blockdevices") or []):
        if not isinstance(root, dict):
            raise AuditFailure("lsblk returned a non-object block node")
        visit(root)
    if not flattened:
        raise AuditFailure("lsblk returned no block devices")
    return tuple(flattened)


def directory_entry_count(path: Path, *, ignore_metadata: bool = False) -> int:
    """Count directory entries without reading their contents."""

    if not path.exists():
        return 0
    if not path.is_dir():
        raise AuditFailure(f"expected a directory: {path}")
    ignored = {"lost+found", ".portal-data-disk.json"} if ignore_metadata else set()
    try:
        return sum(1 for entry in os.scandir(path) if entry.name not in ignored)
    except OSError as exc:
        raise AuditFailure(f"cannot inspect directory: {path}") from exc


def _read_env_value(path: Path, key: str) -> str:
    if not path.is_file():
        return ""
    matches: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise AuditFailure(f"cannot read environment file: {path}") from exc
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        name, raw_value = line.split("=", 1)
        if name.strip() == key:
            matches.append(raw_value.strip().strip("'\""))
    if len(matches) > 1:
        raise AuditFailure(f"{path} 中 {key} 出现多次")
    return matches[0] if matches else ""


def collect_host_facts(
    request: AuditRequest,
    *,
    runner: CommandRunner | None = None,
) -> HostFacts:
    """Collect only read-only host facts needed by the gate."""

    runner = runner or CommandRunner()
    columns = (
        "NAME,PATH,TYPE,PKNAME,MAJ:MIN,SIZE,RO,FSTYPE,UUID,LABEL,"
        "MOUNTPOINTS"
    )
    lsblk_result = runner.run(
        ["lsblk", "--bytes", "--json", "--paths", "--output", columns]
    )
    try:
        lsblk_payload = json.loads(lsblk_result.stdout)
    except json.JSONDecodeError as exc:
        raise AuditFailure("lsblk did not return valid JSON") from exc
    root_major_minor = runner.run(
        ["findmnt", "--noheadings", "--output", "MAJ:MIN", "/"]
    ).stdout.strip()
    if not root_major_minor:
        raise AuditFailure("findmnt could not identify the root filesystem")
    code_mount_source = runner.run(
        [
            "findmnt",
            "--noheadings",
            "--output",
            "SOURCE",
            "--target",
            os.fspath(request.code_dir),
        ]
    ).stdout.strip()
    if not code_mount_source:
        raise AuditFailure("findmnt could not identify the code filesystem")
    process_rows = tuple(
        row
        for row in runner.run(
            ["ps", "-eo", "pid=,comm=,args="],
        ).stdout.splitlines()
        if row.strip()
    )
    service_result = runner.run(
        ["systemctl", "is-active", request.service_name],
        accepted_returncodes=(0, 3, 4),
    )
    service_state = service_result.stdout.strip().lower() or "unknown"
    try:
        current_storage = storage_headroom(request.runtime_dir)
    except OSError as exc:
        raise AuditFailure(
            f"cannot inspect runtime filesystem: {request.runtime_dir}"
        ) from exc
    try:
        fstab_text = request.fstab_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise AuditFailure(f"cannot read fstab: {request.fstab_file}") from exc
    changxiang_dir = request.runtime_dir / "changxiang_mirror"
    return HostFacts(
        devices=flatten_lsblk(lsblk_payload),
        root_major_minor=root_major_minor,
        process_rows=process_rows,
        service_state=service_state,
        storage=current_storage,
        code_mount_source=code_mount_source,
        configured_runtime=_read_env_value(
            request.env_file,
            "PORTAL_RUNTIME_DIR",
        ),
        fstab_text=fstab_text,
        runtime_entry_count=directory_entry_count(
            request.runtime_dir,
            ignore_metadata=True,
        ),
        changxiang_is_dir=changxiang_dir.is_dir(),
        changxiang_entry_count=directory_entry_count(
            changxiang_dir,
            ignore_metadata=True,
        ),
        forbidden_entry_count=directory_entry_count(
            request.forbidden_staging_dir
        ),
    )


def select_exact_device(
    devices: Sequence[BlockDevice],
    *,
    device: str,
    confirm_device: str,
) -> BlockDevice:
    if os.path.normpath(device) != os.path.normpath(confirm_device):
        raise AuditFailure("--device 与 --confirm-device 不完全一致")
    selected_path = _normalized_path(device)
    matches = [item for item in devices if item.path == selected_path]
    if len(matches) != 1:
        raise AuditFailure(
            f"精确设备无法唯一解析：{selected_path}（匹配 {len(matches)} 个）"
        )
    return matches[0]


def _root_ancestry(
    devices: Sequence[BlockDevice],
    root_major_minor: str,
) -> frozenset[str]:
    by_path = {item.path: item for item in devices}
    roots = [item for item in devices if item.major_minor == root_major_minor]
    if len(roots) != 1:
        raise AuditFailure(
            "无法唯一识别系统根盘；为避免误伤，数据盘审计失败关闭"
        )
    ancestry: set[str] = set()
    current: BlockDevice | None = roots[0]
    while current is not None and current.path not in ancestry:
        ancestry.add(current.path)
        current = by_path.get(current.parent_path)
    return frozenset(ancestry)


def _observed_capacity(
    *,
    name: str,
    label: str,
    size_bytes: int,
) -> AuditCheck:
    return AuditCheck(
        name,
        "pass" if size_bytes > 0 else "block",
        f"{label}：{size_bytes / GIB:.1f} GiB"
        if size_bytes > 0
        else f"无法读取{label}",
    )


def validate_runtime_layout(request: AuditRequest) -> list[AuditCheck]:
    checks: list[AuditCheck] = []
    runtime_dir = _absolute_path(request.runtime_dir)
    forbidden_dir = _absolute_path(request.forbidden_staging_dir)
    code_dir = _absolute_path(request.code_dir)
    code_target = code_dir
    if runtime_dir != CANONICAL_RUNTIME_DIR:
        checks.append(
            AuditCheck(
                "canonical_runtime",
                "block",
                f"PORTAL_RUNTIME_DIR 必须为 {CANONICAL_RUNTIME_DIR}",
            )
        )
    else:
        checks.append(
            AuditCheck(
                "canonical_runtime",
                "pass",
                f"runtime 固定为 {CANONICAL_RUNTIME_DIR}",
            )
        )
    if forbidden_dir != FORBIDDEN_STAGING_DIR:
        checks.append(
            AuditCheck(
                "forbidden_staging_identity",
                "block",
                f"旧 staging 路径必须固定审计为 {FORBIDDEN_STAGING_DIR}",
            )
        )
    else:
        checks.append(
            AuditCheck(
                "forbidden_staging_identity",
                "pass",
                f"旧 staging 路径固定为 {FORBIDDEN_STAGING_DIR}",
            )
        )
    for label, candidate in (
        ("runtime_dir", runtime_dir),
        ("forbidden_staging_dir", forbidden_dir),
    ):
        if not candidate.is_absolute() or candidate in BLOCKED_DEDICATED_PATHS:
            checks.append(
                AuditCheck(
                    f"{label}_safety",
                    "block",
                    f"{label} 不是专用安全目录：{candidate}",
                )
            )
        elif candidate.is_symlink():
            checks.append(
                AuditCheck(
                    f"{label}_safety",
                    "block",
                    f"{label} 不允许是符号链接：{candidate}",
                )
            )
        else:
            checks.append(
                AuditCheck(
                    f"{label}_safety",
                    "pass",
                    f"{label} 为专用绝对路径",
                )
            )
    if not code_dir.is_absolute() or code_dir in BLOCKED_DEDICATED_PATHS:
        checks.append(
            AuditCheck(
                "code_dir_safety",
                "block",
                f"code_dir 不是专用安全目录：{code_dir}",
            )
        )
    elif code_dir.is_symlink():
        try:
            code_target = code_dir.resolve(strict=True)
        except OSError:
            checks.append(
                AuditCheck(
                    "code_dir_safety",
                    "block",
                    f"code_dir 发布链接无法解析：{code_dir}",
                )
            )
        else:
            target_is_safe = (
                code_target.is_absolute()
                and code_target.is_dir()
                and code_target not in BLOCKED_DEDICATED_PATHS
            )
            checks.append(
                AuditCheck(
                    "code_dir_safety",
                    "pass" if target_is_safe else "block",
                    (
                        "code_dir 为可解析的受控发布链接，目标是专用目录"
                        if target_is_safe
                        else f"code_dir 发布链接目标不安全：{code_target}"
                    ),
                )
            )
    else:
        checks.append(
            AuditCheck(
                "code_dir_safety",
                "pass",
                "code_dir 为专用绝对路径",
            )
        )
    try:
        code_target.relative_to(runtime_dir)
    except ValueError:
        checks.append(
            AuditCheck(
                "code_outside_data_disk",
                "pass",
                "程序目录位于 runtime 数据目录之外",
            )
        )
    else:
        checks.append(
            AuditCheck(
                "code_outside_data_disk",
                "block",
                "程序目录不得放在 runtime 数据盘之下",
            )
        )
    return checks


def _parent_disk(
    devices: Sequence[BlockDevice],
    selected: BlockDevice,
) -> BlockDevice | None:
    matches = [item for item in devices if item.path == selected.parent_path]
    return matches[0] if len(matches) == 1 else None


def validate_device(
    devices: Sequence[BlockDevice],
    root_major_minor: str,
    request: AuditRequest,
    *,
    storage: StorageHeadroom,
) -> tuple[BlockDevice, BlockDevice | None, list[AuditCheck]]:
    selected = select_exact_device(
        devices,
        device=request.device,
        confirm_device=request.confirm_device,
    )
    parent = _parent_disk(devices, selected)
    checks: list[AuditCheck] = []
    root_paths = _root_ancestry(devices, root_major_minor)
    if selected.path in root_paths or (
        parent is not None and parent.path in root_paths
    ):
        checks.append(
            AuditCheck(
                "not_system_disk",
                "block",
                "所选分区或其父盘属于系统根盘祖先链",
            )
        )
    else:
        checks.append(
            AuditCheck(
                "not_system_disk",
                "pass",
                "所选分区及其父盘均不属于系统根盘",
            )
        )
    if selected.device_type != "part" or selected.child_paths:
        checks.append(
            AuditCheck(
                "exact_leaf_partition",
                "block",
                "必须明确选择无子设备的叶子分区（当前应为 /dev/vdb1）",
            )
        )
    else:
        checks.append(
            AuditCheck(
                "exact_leaf_partition",
                "pass",
                f"精确叶子分区：{selected.path}",
            )
        )
    if parent is None or parent.device_type != "disk":
        checks.append(
            AuditCheck(
                "single_parent_disk",
                "block",
                "无法唯一证明所选分区属于一个独立父数据盘",
            )
        )
    else:
        checks.append(
            AuditCheck(
                "single_parent_disk",
                "pass",
                f"父数据盘：{parent.path}",
            )
        )
    checks.append(
        AuditCheck(
            "device_writable",
            "block" if selected.read_only else "pass",
            "数据分区处于只读状态"
            if selected.read_only
            else "数据分区块层可写",
        )
    )
    expected_uuid = request.expected_uuid.strip().lower()
    checks.append(
        AuditCheck(
            "device_uuid",
            "pass" if expected_uuid and selected.uuid == expected_uuid else "block",
            f"UUID 已匹配：{selected.uuid}"
            if expected_uuid and selected.uuid == expected_uuid
            else "设备 UUID 与显式确认值不一致",
        )
    )
    expected_filesystem = request.expected_filesystem.strip().lower()
    filesystem_ok = (
        expected_filesystem in ALLOWED_FILESYSTEMS
        and selected.filesystem == expected_filesystem
    )
    checks.append(
        AuditCheck(
            "filesystem",
            "pass" if filesystem_ok else "block",
            f"复用现有文件系统：{selected.filesystem}"
            if filesystem_ok
            else "文件系统与显式确认值不一致",
        )
    )
    checks.append(
        AuditCheck(
            "filesystem_label",
            "pass" if selected.label == request.expected_label else "block",
            f"label 已匹配：{selected.label}"
            if selected.label == request.expected_label
            else "文件系统 label 不一致",
        )
    )
    expected_mount = os.path.abspath(os.fspath(request.runtime_dir))
    checks.append(
        AuditCheck(
            "single_canonical_mount",
            "pass" if selected.mount_points == (expected_mount,) else "block",
            f"数据分区只挂载于 {expected_mount}"
            if selected.mount_points == (expected_mount,)
            else "数据分区未唯一直接挂载到 canonical runtime",
        )
    )
    parent_size = parent.size_bytes if parent is not None else 0
    checks.extend(
        (
            _observed_capacity(
                name="cloud_block_device_capacity",
                label="云盘在操作系统中的父块设备层",
                size_bytes=parent_size,
            ),
            _observed_capacity(
                name="gpt_partition_capacity",
                label="GPT 数据分区层",
                size_bytes=selected.size_bytes,
            ),
            _observed_capacity(
                name="filesystem_capacity",
                label=f"{expected_filesystem or '数据'} 文件系统层",
                size_bytes=storage.total_bytes,
            ),
        )
    )
    layers_consistent = bool(
        parent_size > 0
        and selected.size_bytes > 0
        and storage.total_bytes > 0
        and selected.size_bytes
        <= parent_size + CAPACITY_TOLERANCE_BYTES
        and storage.total_bytes
        <= selected.size_bytes + CAPACITY_TOLERANCE_BYTES
    )
    checks.append(
        AuditCheck(
            "capacity_layers_consistent",
            "pass" if layers_consistent else "block",
            "父块设备、GPT 分区、文件系统容量层级一致"
            if layers_consistent
            else "父块设备、GPT 分区、文件系统容量层级不一致",
        )
    )
    return selected, parent, checks


def find_active_copy_processes(
    process_rows: Sequence[str],
    *,
    watched_paths: Sequence[Path],
    current_pid: int | None = None,
) -> tuple[CopyProcess, ...]:
    current_pid = os.getpid() if current_pid is None else current_pid
    normalized_paths = tuple(
        os.path.abspath(os.fspath(item))
        for item in watched_paths
        if os.fspath(item)
    )
    matches: list[CopyProcess] = []
    for raw_row in process_rows:
        pieces = raw_row.strip().split(None, 2)
        if len(pieces) < 3:
            continue
        try:
            pid = int(pieces[0])
        except ValueError:
            continue
        if pid == current_pid:
            continue
        program = Path(pieces[1]).name
        arguments = pieces[2]
        if not any(path in arguments for path in normalized_paths):
            continue
        if (
            program not in COPY_PROGRAMS
            and not COPY_COMMAND_PATTERN.search(arguments)
        ):
            continue
        matches.append(CopyProcess(pid=pid, program=program))
    return tuple(sorted(matches, key=lambda item: item.pid))


def _fstab_entries(text: str) -> tuple[tuple[str, str, str, str], ...]:
    entries: list[tuple[str, str, str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) < 4:
            continue
        entries.append((fields[0], fields[1], fields[2].lower(), fields[3]))
    return tuple(entries)


def validate_fstab(
    request: AuditRequest,
    *,
    selected: BlockDevice,
    fstab_text: str,
) -> list[AuditCheck]:
    entries = _fstab_entries(fstab_text)
    runtime_text = os.path.abspath(os.fspath(request.runtime_dir))
    forbidden_text = os.path.abspath(
        os.fspath(request.forbidden_staging_dir)
    )
    expected_source = f"uuid={request.expected_uuid.strip().lower()}"
    runtime_entries = [
        item for item in entries if os.path.abspath(item[1]) == runtime_text
    ]
    exact = [
        item
        for item in runtime_entries
        if item[0].strip().lower() == expected_source
        and item[2] == request.expected_filesystem.strip().lower()
        and "bind" not in {
            option.strip().lower()
            for option in item[3].split(",")
        }
        and "rbind" not in {
            option.strip().lower()
            for option in item[3].split(",")
        }
    ]
    checks = [
        AuditCheck(
            "single_uuid_fstab_mount",
            "pass" if len(runtime_entries) == 1 and len(exact) == 1 else "block",
            "fstab 仅含一条 UUID 直挂 canonical runtime 的记录"
            if len(runtime_entries) == 1 and len(exact) == 1
            else "fstab 未唯一使用已核实 UUID 直挂 canonical runtime",
        )
    ]
    selected_sources = {
        selected.path.lower(),
        expected_source,
    }
    duplicate_entries = [
        item
        for item in entries
        if (
            os.path.abspath(item[1]) == forbidden_text
            or (
                item[0].strip().lower() in selected_sources
                and os.path.abspath(item[1]) != runtime_text
            )
        )
    ]
    checks.append(
        AuditCheck(
            "no_staging_or_duplicate_fstab_mount",
            "pass" if not duplicate_entries else "block",
            "fstab 不含旧 staging 或同盘第二挂载"
            if not duplicate_entries
            else "fstab 仍包含旧 staging 或同盘第二挂载",
        )
    )
    return checks


def _mount_source_is_selected(
    source: str,
    *,
    selected: BlockDevice,
    expected_uuid: str,
) -> bool:
    normalized = source.strip().lower()
    if normalized == f"uuid={expected_uuid.strip().lower()}":
        return True
    if normalized.startswith("/dev/"):
        return _normalized_path(normalized) == selected.path
    return False


def audit_current_state(
    request: AuditRequest,
    facts: HostFacts,
) -> tuple[
    BlockDevice,
    BlockDevice | None,
    list[AuditCheck],
    tuple[CopyProcess, ...],
]:
    selected, parent, checks = validate_device(
        facts.devices,
        facts.root_major_minor,
        request,
        storage=facts.storage,
    )
    checks.extend(validate_runtime_layout(request))
    configured_runtime = os.path.abspath(facts.configured_runtime or "/")
    expected_runtime = os.path.abspath(os.fspath(request.runtime_dir))
    checks.append(
        AuditCheck(
            "service_runtime_env",
            "pass" if configured_runtime == expected_runtime else "block",
            "服务环境指向 canonical PORTAL_RUNTIME_DIR"
            if configured_runtime == expected_runtime
            else "服务环境未指向 canonical PORTAL_RUNTIME_DIR",
        )
    )
    checks.append(
        AuditCheck(
            "service_active",
            "pass" if facts.service_state == "active" else "block",
            "服务状态为 active"
            if facts.service_state == "active"
            else f"服务状态无法证明为 active：{facts.service_state}",
        )
    )
    checks.append(
        AuditCheck(
            "runtime_data_visible",
            "pass" if facts.runtime_entry_count > 0 else "block",
            "canonical runtime 中业务数据可见"
            if facts.runtime_entry_count > 0
            else "canonical runtime 中没有可见业务数据",
        )
    )
    checks.append(
        AuditCheck(
            "full_history_storage_headroom",
            "block" if facts.storage.stop_required else "pass",
            (
                "达到安全停批条件；当前批次完成原子落盘后，不得启动下一批："
                + ", ".join(facts.storage.stop_reasons)
            )
            if facts.storage.stop_required
            else (
                "存储守卫允许启动下一批："
                f"used={facts.storage.used_percent:.2f}%（<90%），"
                f"free={facts.storage.free_bytes / GIB:.2f} GiB（>=10 GiB）"
            ),
        )
    )
    changxiang_ok = (
        request.runtime_dir / "changxiang_mirror"
        == CANONICAL_CHANGXIANG_DIR
        and facts.changxiang_is_dir
        and facts.changxiang_entry_count > 0
    )
    checks.append(
        AuditCheck(
            "canonical_changxiang_data",
            "pass" if changxiang_ok else "block",
            f"畅想数据位于且可见于 {CANONICAL_CHANGXIANG_DIR}"
            if changxiang_ok
            else f"无法证明畅想数据仅位于 {CANONICAL_CHANGXIANG_DIR}",
        )
    )
    mounted_forbidden = any(
        os.path.abspath(mount_point)
        == os.path.abspath(os.fspath(request.forbidden_staging_dir))
        for device in facts.devices
        for mount_point in device.mount_points
    )
    checks.append(
        AuditCheck(
            "staging_path_not_mounted",
            "pass" if not mounted_forbidden else "block",
            f"{FORBIDDEN_STAGING_DIR} 未被挂载"
            if not mounted_forbidden
            else f"{FORBIDDEN_STAGING_DIR} 仍被挂载",
        )
    )
    checks.append(
        AuditCheck(
            "staging_path_has_no_duplicate_data",
            "pass" if facts.forbidden_entry_count == 0 else "block",
            "旧 staging 路径不存在第二份业务数据"
            if facts.forbidden_entry_count == 0
            else "旧 staging 路径仍含数据，禁止形成第二份业务 runtime",
        )
    )
    code_on_selected = _mount_source_is_selected(
        facts.code_mount_source,
        selected=selected,
        expected_uuid=request.expected_uuid,
    )
    checks.append(
        AuditCheck(
            "code_on_system_disk",
            "pass" if not code_on_selected else "block",
            f"程序目录使用独立挂载源：{facts.code_mount_source}"
            if not code_on_selected
            else "程序目录落在数据分区上；代码必须保留在系统盘",
        )
    )
    checks.extend(
        validate_fstab(
            request,
            selected=selected,
            fstab_text=facts.fstab_text,
        )
    )
    copy_processes = find_active_copy_processes(
        facts.process_rows,
        watched_paths=(
            request.runtime_dir,
            request.forbidden_staging_dir,
        ),
    )
    checks.append(
        AuditCheck(
            "no_active_copy",
            "pass" if not copy_processes else "block",
            "未检测到涉及 runtime/旧 staging 的复制进程"
            if not copy_processes
            else f"检测到 {len(copy_processes)} 个涉及数据目录的复制进程",
        )
    )
    return selected, parent, checks, copy_processes


def canonical_fstab_entry(
    *,
    filesystem_uuid: str,
    mount_point: Path = CANONICAL_RUNTIME_DIR,
    filesystem: str = "ext4",
) -> str:
    """Return the only supported permanent mount shape for review."""

    normalized_uuid = filesystem_uuid.strip().lower()
    if not normalized_uuid or any(char.isspace() for char in normalized_uuid):
        raise AuditFailure("UUID 不能为空或包含空白")
    normalized_mount = _absolute_path(mount_point)
    if normalized_mount != CANONICAL_RUNTIME_DIR:
        raise AuditFailure("只支持 UUID 直接挂载 canonical runtime")
    normalized_filesystem = filesystem.strip().lower()
    if normalized_filesystem not in ALLOWED_FILESYSTEMS:
        raise AuditFailure("不支持的文件系统")
    pass_number = "2" if normalized_filesystem == "ext4" else "0"
    return (
        f"UUID={normalized_uuid} {normalized_mount} {normalized_filesystem} "
        f"defaults,nofail,nodev,nosuid,x-systemd.device-timeout=30s 0 "
        f"{pass_number} # local-tools-portal-data"
    )


def operator_plan(request: AuditRequest) -> tuple[str, ...]:
    return (
        "数据盘已经直接挂载到 /var/lib/local-tools-portal；不得回退使用旧 /mnt staging。",
        "程序与 release 继续留在系统盘；畅想持久数据只放在 "
        "/var/lib/local-tools-portal/changxiang_mirror。",
        "每个全历史导入批次开始前重新读取数据盘空间；used>=90% 或 free<10GiB "
        "任一满足时，完成当前原子落盘后安全停止且不得启动下一批。",
        "父块设备、GPT 分区、文件系统容量层级、UUID、fstab、服务环境和单一"
        "挂载全部通过，才允许启动或恢复下一批。",
        "当前数据盘已有文件系统和业务数据，严禁格式化、重建分区、清空目录或"
        "建立第二份可写 runtime。",
        "本脚本只报告状态，不执行任何磁盘、挂载、复制、服务或配置变更。",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "只读审计已挂载的 portal 数据盘，并为畅想全历史导入设置容量门禁。"
        )
    )
    parser.add_argument("--device", required=True)
    parser.add_argument("--confirm-device", required=True)
    parser.add_argument("--expected-uuid", required=True)
    parser.add_argument("--expected-label", required=True)
    parser.add_argument(
        "--expected-filesystem",
        choices=tuple(sorted(ALLOWED_FILESYSTEMS)),
        default="ext4",
    )
    parser.add_argument(
        "--runtime-dir",
        type=Path,
        default=CANONICAL_RUNTIME_DIR,
    )
    parser.add_argument(
        "--forbidden-staging-dir",
        type=Path,
        default=FORBIDDEN_STAGING_DIR,
    )
    parser.add_argument(
        "--code-dir",
        type=Path,
        default=DEFAULT_CODE_DIR,
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path("/etc/local-tools-portal.env"),
    )
    parser.add_argument(
        "--fstab-file",
        type=Path,
        default=Path("/etc/fstab"),
    )
    parser.add_argument("--service-name", default="local-tools-portal")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner: CommandRunner | None = None,
) -> int:
    args = _parser().parse_args(argv)
    request = AuditRequest(
        device=args.device,
        confirm_device=args.confirm_device,
        expected_uuid=args.expected_uuid,
        expected_label=args.expected_label,
        expected_filesystem=args.expected_filesystem,
        runtime_dir=args.runtime_dir,
        forbidden_staging_dir=args.forbidden_staging_dir,
        code_dir=args.code_dir,
        env_file=args.env_file,
        fstab_file=args.fstab_file,
        service_name=args.service_name,
    )
    try:
        facts = collect_host_facts(request, runner=runner)
        selected, parent, checks, copy_processes = audit_current_state(
            request,
            facts,
        )
        blocked = [check for check in checks if check.status == "block"]
        payload = {
            "ok": not blocked,
            "read_only": True,
            "purpose": "full-history-import-preflight",
            "full_history_import_allowed": not blocked,
            "storage_policy": {
                "stop_used_ratio": STOP_USED_RATIO,
                "stop_free_bytes": STOP_FREE_BYTES,
                "rule": "used>=90% OR free<10GiB",
            },
            "device": {
                "path": selected.path,
                "parent_path": parent.path if parent else "",
                "type": selected.device_type,
                "size_gib": round(selected.size_bytes / GIB, 2),
                "filesystem_size_gib": round(
                    facts.storage.total_bytes / GIB, 2
                ),
                "filesystem_used_gib": round(
                    facts.storage.used_bytes / GIB, 2
                ),
                "filesystem_free_gib": round(
                    facts.storage.free_bytes / GIB, 2
                ),
                "filesystem_used_percent": round(
                    facts.storage.used_percent, 2
                ),
                "filesystem": selected.filesystem,
                "uuid": selected.uuid,
                "label": selected.label,
                "mount_points": list(selected.mount_points),
            },
            "service_state": facts.service_state,
            "code_mount_source": facts.code_mount_source,
            "active_copy_processes": [
                asdict(process) for process in copy_processes
            ],
            "checks": [asdict(check) for check in checks],
            "canonical_fstab_entry_for_review": canonical_fstab_entry(
                filesystem_uuid=request.expected_uuid,
                mount_point=request.runtime_dir,
                filesystem=request.expected_filesystem,
            ),
            "operator_plan": list(operator_plan(request)),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if not blocked else 2
    except AuditFailure as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "read_only": True,
                    "full_history_import_allowed": False,
                    "error": str(exc),
                },
                ensure_ascii=False,
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
