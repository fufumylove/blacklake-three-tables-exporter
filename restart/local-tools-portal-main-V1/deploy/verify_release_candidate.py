#!/usr/bin/env python3
"""Validate the exact file set of an immutable release candidate.

This module deliberately does not consult Git.  A candidate release is an
already-built source tree accompanied by a JSONL manifest whose records carry
the file path, mode, size, and SHA-256 digest.  It is used before upload and
again after upload, so a dirty local worktree cannot alter the delivery set.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

EXPECTED_MANIFEST_KEYS = frozenset({"kind", "mode", "path", "sha256", "size"})
SHA256_HEX_LENGTH = 64
RELEASE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
PRIVATE_OR_TRANSIENT_ROOTS = {
    ".git",
    ".idea",
    ".claude",
    ".workbuddy",
    ".venv",
    ".runtime",
    ".playwright-cli",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".backups",
    "output",
    "outputs",
    "tmp",
}
PRIVATE_OR_TRANSIENT_COMPONENTS = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
PRIVATE_OR_TRANSIENT_FILES = {".ds_store"}
SENSITIVE_PATH_COMPONENTS = {
    ".aws",
    ".docker",
    ".gnupg",
    ".kube",
    ".ssh",
    "credentials",
    "secrets",
}
SENSITIVE_FILE_NAMES = {
    ".env",
    ".envrc",
    ".git-credentials",
    ".htpasswd",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "authorized_keys",
    "credential.json",
    "credentials.json",
    "token.json",
    "tokens.json",
}
SENSITIVE_FILE_SUFFIXES = (
    ".db",
    ".db-shm",
    ".db-wal",
    ".der",
    ".jks",
    ".kdbx",
    ".key",
    ".p12",
    ".pem",
    ".pfx",
    ".sqlite",
    ".sqlite-shm",
    ".sqlite-wal",
    ".sqlite3",
    ".tfstate",
    ".tfvars",
)
SENSITIVE_KEY_FILE_NAMES = {"id_dsa", "id_ecdsa", "id_ed25519", "id_rsa"}
VALIDATED_CANDIDATE_STATUSES = frozenset(
    {
        "locally_validated_no_deploy",
        "linux_preflight_passed_no_deploy",
    }
)


class CandidateValidationError(ValueError):
    """Raised when a candidate cannot be safely used as a release input."""


def is_private_or_transient(relative_path: str) -> bool:
    """Mirror the normal release policy without requiring a local checkout."""

    path = PurePosixPath(relative_path)
    parts = path.parts
    lowered_parts = tuple(part.lower() for part in parts)
    if not parts or path.is_absolute() or ".." in parts:
        return True
    if lowered_parts[0].startswith(".codex-work"):
        return True
    if lowered_parts[0] in PRIVATE_OR_TRANSIENT_ROOTS:
        return True
    if lowered_parts[:2] == ("deploy", "generated"):
        return True
    if any(part in PRIVATE_OR_TRANSIENT_COMPONENTS for part in lowered_parts):
        return True
    lowered_name = lowered_parts[-1]
    if any(part in SENSITIVE_PATH_COMPONENTS for part in lowered_parts):
        return True
    if lowered_name in SENSITIVE_FILE_NAMES or lowered_name in SENSITIVE_KEY_FILE_NAMES:
        return True
    if (
        (lowered_name.endswith(".env") or ".env." in lowered_name)
        and not lowered_name.endswith(".env.example")
    ):
        return True
    if lowered_name.endswith(SENSITIVE_FILE_SUFFIXES):
        return True
    if (
        (lowered_name.startswith("service-account") or lowered_name.startswith("service_account"))
        and lowered_name.endswith(".json")
    ):
        return True
    if lowered_name.startswith("oauth") and lowered_name.endswith(".json"):
        return True
    return (
        lowered_name in PRIVATE_OR_TRANSIENT_FILES
        or lowered_name.startswith("._")
        or lowered_name.startswith("screenlog.")
        or lowered_name.endswith((".pyc", ".pyo", ".log", ".pid"))
    )


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    mode: int
    size: int
    sha256: str


@dataclass(frozen=True)
class CandidateValidation:
    entries: tuple[ManifestEntry, ...]
    manifest_digest_sha256: str


@dataclass(frozen=True)
class DeliveryBinding:
    base_manifest_digest_sha256: str
    base_release_id: str
    candidate_manifest_digest_sha256: str


def _read_regular_file(path: Path, *, label: str) -> bytes:
    try:
        file_stat = path.lstat()
    except OSError as exc:
        raise CandidateValidationError(f"{label}不存在或不可读取：{path}") from exc
    if not stat.S_ISREG(file_stat.st_mode):
        raise CandidateValidationError(f"{label}必须是普通文件：{path}")
    if file_stat.st_nlink != 1:
        raise CandidateValidationError(f"{label}不能是硬链接文件：{path}")
    if stat.S_IMODE(file_stat.st_mode) & 0o022:
        raise CandidateValidationError(f"{label}不能允许组或其他用户写入：{path}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise CandidateValidationError(f"{label}不可读取：{path}") from exc


def _validate_controlled_directory(path: Path, *, label: str) -> None:
    try:
        directory_stat = path.lstat()
    except OSError as exc:
        raise CandidateValidationError(f"{label}不存在或不可读取：{path}") from exc
    if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
        raise CandidateValidationError(f"{label}必须是非链接普通目录：{path}")
    if stat.S_IMODE(directory_stat.st_mode) & 0o022:
        raise CandidateValidationError(f"{label}不能允许组或其他用户写入：{path}")
    getuid = getattr(os, "getuid", None)
    if getuid is not None and directory_stat.st_uid != getuid():
        raise CandidateValidationError(f"{label}必须由当前用户拥有：{path}")


def _validate_relative_path(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        raise CandidateValidationError(f"{label}必须是字符串。")
    if not value or value.strip() != value or "\x00" in value or "\\" in value:
        raise CandidateValidationError(f"{label}不是安全的相对 POSIX 路径：{value!r}")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or path.as_posix() != value
        or not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise CandidateValidationError(f"{label}不是安全的相对 POSIX 路径：{value!r}")
    if is_private_or_transient(value):
        raise CandidateValidationError(f"{label}包含私有或临时路径：{value!r}")
    return value


def _validate_mode(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CandidateValidationError(f"{label}必须是普通文件权限整数。")
    if value < 0 or value > 0o777:
        raise CandidateValidationError(f"{label}超出普通文件权限范围。")
    if value & 0o022:
        raise CandidateValidationError(f"{label}不能允许组或其他用户写入。")
    return value


def _validate_size(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CandidateValidationError(f"{label}必须是非负整数。")
    return value


def _validate_sha256(value: object, *, label: str) -> str:
    if not isinstance(value, str) or len(value) != SHA256_HEX_LENGTH:
        raise CandidateValidationError(f"{label}必须是 64 位 SHA-256 十六进制摘要。")
    try:
        int(value, 16)
    except ValueError as exc:
        raise CandidateValidationError(f"{label}必须是 64 位 SHA-256 十六进制摘要。") from exc
    if value.lower() != value:
        raise CandidateValidationError(f"{label}必须使用小写 SHA-256 十六进制摘要。")
    return value


def load_manifest(manifest_path: Path) -> CandidateValidation:
    """Load a JSONL candidate manifest without trusting its contents."""

    raw_manifest = _read_regular_file(manifest_path, label="候选清单")
    if not raw_manifest:
        raise CandidateValidationError("候选清单不能为空。")
    try:
        manifest_text = raw_manifest.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CandidateValidationError("候选清单必须是 UTF-8 JSONL。") from exc

    entries: list[ManifestEntry] = []
    paths: set[str] = set()
    for line_number, line in enumerate(manifest_text.splitlines(), start=1):
        if not line:
            raise CandidateValidationError(f"候选清单第 {line_number} 行不能为空。")
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CandidateValidationError(
                f"候选清单第 {line_number} 行不是有效 JSON。"
            ) from exc
        if not isinstance(record, dict) or frozenset(record) != EXPECTED_MANIFEST_KEYS:
            raise CandidateValidationError(
                f"候选清单第 {line_number} 行字段必须精确为 "
                f"{sorted(EXPECTED_MANIFEST_KEYS)}。"
            )
        if record["kind"] != "file":
            raise CandidateValidationError(f"候选清单第 {line_number} 行 kind 必须为 file。")
        path = _validate_relative_path(record["path"], label=f"候选清单第 {line_number} 行 path")
        if path in paths:
            raise CandidateValidationError(f"候选清单包含重复路径：{path!r}")
        paths.add(path)
        entries.append(
            ManifestEntry(
                path=path,
                mode=_validate_mode(record["mode"], label=f"候选清单第 {line_number} 行 mode"),
                size=_validate_size(record["size"], label=f"候选清单第 {line_number} 行 size"),
                sha256=_validate_sha256(
                    record["sha256"], label=f"候选清单第 {line_number} 行 sha256"
                ),
            )
        )

    if not entries:
        raise CandidateValidationError("候选清单不能为空。")
    return CandidateValidation(
        entries=tuple(entries),
        manifest_digest_sha256=hashlib.sha256(raw_manifest).hexdigest(),
    )


def _scan_source_tree(
    source_dir: Path,
    *,
    allow_active_base_transients: bool = False,
) -> dict[str, os.stat_result]:
    try:
        source_stat = source_dir.lstat()
    except OSError as exc:
        raise CandidateValidationError(f"候选源码目录不存在或不可读取：{source_dir}") from exc
    if stat.S_ISLNK(source_stat.st_mode) or not stat.S_ISDIR(source_stat.st_mode):
        raise CandidateValidationError(f"候选源码目录必须是非链接普通目录：{source_dir}")
    if stat.S_IMODE(source_stat.st_mode) & 0o022:
        raise CandidateValidationError(f"候选源码目录不能允许组或其他用户写入：{source_dir}")

    source_dir = source_dir.resolve(strict=True)
    source_device = source_stat.st_dev
    files: dict[str, os.stat_result] = {}

    def validate_active_base_venv(item_stat: os.stat_result) -> None:
        """Allow only the active release's exact root virtualenv boundary.

        The virtualenv is never part of a source manifest or candidate upload.
        It is an opaque runtime artifact retained by the active release, so the
        narrow exception must never apply to a nested directory or staging
        source tree.
        """

        if stat.S_ISLNK(item_stat.st_mode) or not stat.S_ISDIR(item_stat.st_mode):
            raise CandidateValidationError("基线 .venv 必须是非链接普通目录。")
        if item_stat.st_dev != source_device or stat.S_IMODE(item_stat.st_mode) & 0o022:
            raise CandidateValidationError("基线 .venv 目录权限或设备不安全。")

    def validate_active_base_pycache(directory: Path, relative: str, item_stat: os.stat_result) -> None:
        """Accept only ordinary bytecode files in an active-base cache directory."""

        if stat.S_ISLNK(item_stat.st_mode) or not stat.S_ISDIR(item_stat.st_mode):
            raise CandidateValidationError(
                f"基线 __pycache__ 必须是非链接普通目录：{relative!r}"
            )
        if item_stat.st_dev != source_device or stat.S_IMODE(item_stat.st_mode) & 0o022:
            raise CandidateValidationError(
                f"基线 __pycache__ 目录权限或设备不安全：{relative!r}"
            )
        try:
            cached_entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError as exc:
            raise CandidateValidationError(
                f"无法遍历基线 __pycache__ 目录：{relative!r}"
            ) from exc
        for cached_entry in cached_entries:
            cached_relative = f"{relative}/{cached_entry.name}"
            try:
                cached_stat = cached_entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise CandidateValidationError(
                    f"无法读取基线 __pycache__ 路径：{cached_relative!r}"
                ) from exc
            if (
                stat.S_ISLNK(cached_stat.st_mode)
                or not stat.S_ISREG(cached_stat.st_mode)
                or cached_stat.st_nlink != 1
                or cached_stat.st_dev != source_device
                or stat.S_IMODE(cached_stat.st_mode) & 0o022
                or not cached_entry.name.endswith(".pyc")
            ):
                raise CandidateValidationError(
                    "基线 __pycache__ 只能包含安全、非链接、非硬链接的普通 .pyc 文件："
                    f"{cached_relative!r}"
                )

    def visit(directory: Path, prefix: PurePosixPath) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as exc:
            raise CandidateValidationError(f"无法遍历候选源码目录：{directory}") from exc
        for directory_entry in entries:
            relative = (prefix / directory_entry.name).as_posix()
            try:
                item_stat = directory_entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise CandidateValidationError(f"无法读取候选源码路径：{relative!r}") from exc
            if allow_active_base_transients and relative == ".venv":
                validate_active_base_venv(item_stat)
                continue
            if allow_active_base_transients and directory_entry.name == "__pycache__":
                validate_active_base_pycache(Path(directory_entry.path), relative, item_stat)
                continue
            _validate_relative_path(relative, label="候选源码路径")
            if stat.S_ISLNK(item_stat.st_mode):
                raise CandidateValidationError(f"候选源码不能包含符号链接：{relative!r}")
            if item_stat.st_dev != source_device:
                raise CandidateValidationError(f"候选源码不能跨设备挂载：{relative!r}")
            item_path = Path(directory_entry.path)
            if stat.S_ISDIR(item_stat.st_mode):
                if stat.S_IMODE(item_stat.st_mode) & 0o022:
                    raise CandidateValidationError(
                        f"候选源码目录不能允许组或其他用户写入：{relative!r}"
                    )
                visit(item_path, PurePosixPath(relative))
            elif stat.S_ISREG(item_stat.st_mode):
                if item_stat.st_nlink != 1:
                    raise CandidateValidationError(f"候选源码不能包含硬链接文件：{relative!r}")
                files[relative] = item_stat
            else:
                raise CandidateValidationError(f"候选源码不能包含特殊文件：{relative!r}")

    visit(source_dir, PurePosixPath())
    return files


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise CandidateValidationError(f"无法计算候选文件摘要：{path}") from exc
    return digest.hexdigest()


def validate_source(
    source_dir: Path,
    manifest_path: Path,
    *,
    allow_active_base_transients: bool = False,
    expected_manifest_sha256: str | None = None,
) -> CandidateValidation:
    """Require a source directory to match the manifest byte-for-byte."""

    if expected_manifest_sha256 is not None:
        expected_manifest_sha256 = _validate_sha256(
            expected_manifest_sha256,
            label="期望清单 SHA-256",
        )
    validation = load_manifest(manifest_path)
    if (
        expected_manifest_sha256 is not None
        and validation.manifest_digest_sha256 != expected_manifest_sha256
    ):
        raise CandidateValidationError("候选清单 SHA-256 未匹配本机交付锚点。")
    actual_files = _scan_source_tree(
        source_dir,
        allow_active_base_transients=allow_active_base_transients,
    )
    expected_paths = {entry.path for entry in validation.entries}
    actual_paths = set(actual_files)
    missing_paths = expected_paths - actual_paths
    extra_paths = actual_paths - expected_paths
    if missing_paths:
        raise CandidateValidationError(
            f"候选源码缺少清单文件（count={len(missing_paths)}）。"
        )
    if extra_paths:
        raise CandidateValidationError(
            f"候选源码包含清单外文件（count={len(extra_paths)}）。"
        )

    resolved_source_dir = source_dir.resolve(strict=True)
    for entry in validation.entries:
        item_stat = actual_files[entry.path]
        actual_mode = stat.S_IMODE(item_stat.st_mode)
        if actual_mode != entry.mode:
            raise CandidateValidationError(
                f"候选文件权限不匹配：{entry.path!r} expected={entry.mode:o} actual={actual_mode:o}"
            )
        if item_stat.st_size != entry.size:
            raise CandidateValidationError(
                f"候选文件大小不匹配：{entry.path!r} expected={entry.size} actual={item_stat.st_size}"
            )
        actual_sha256 = _sha256_file(
            resolved_source_dir.joinpath(*PurePosixPath(entry.path).parts)
        )
        if actual_sha256 != entry.sha256:
            raise CandidateValidationError(f"候选文件 SHA-256 不匹配：{entry.path!r}")
    return validation


def _validate_delta_paths(value: object, *, label: str) -> set[str]:
    if not isinstance(value, list):
        raise CandidateValidationError(f"{label}必须是路径列表。")
    paths = [_validate_relative_path(item, label=label) for item in value]
    if len(paths) != len(set(paths)) or paths != sorted(paths):
        raise CandidateValidationError(f"{label}必须是不重复且排序的路径列表。")
    return set(paths)


def _validate_delta_from_base(
    value: object,
    *,
    base_validation: CandidateValidation,
    candidate_validation: CandidateValidation,
) -> None:
    if not isinstance(value, dict):
        raise CandidateValidationError("候选元数据缺少 delta_from_base。")
    base_entries = {entry.path: entry for entry in base_validation.entries}
    candidate_entries = {entry.path: entry for entry in candidate_validation.entries}
    actual_added = set(candidate_entries) - set(base_entries)
    actual_removed = set(base_entries) - set(candidate_entries)
    actual_changed = {
        path
        for path in set(base_entries) & set(candidate_entries)
        if base_entries[path] != candidate_entries[path]
    }
    expected_by_field = {
        "added_paths": actual_added,
        "changed_paths": actual_changed,
        "removed_paths": actual_removed,
    }
    for field, actual_paths in expected_by_field.items():
        declared_paths = _validate_delta_paths(value.get(field), label=f"delta_from_base.{field}")
        if declared_paths != actual_paths:
            raise CandidateValidationError(
                f"候选元数据的 {field} 与基线清单差异不一致。"
            )


def validate_metadata(
    metadata_path: Path,
    *,
    manifest_name: str,
    validation: CandidateValidation,
) -> DeliveryBinding:
    """Validate the local delivery boundary recorded next to a candidate."""

    _validate_controlled_directory(metadata_path.parent, label="候选证据目录")
    _validate_controlled_directory(metadata_path.parent.parent, label="候选根目录")
    raw_metadata = _read_regular_file(metadata_path, label="候选元数据")
    try:
        metadata = json.loads(raw_metadata.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CandidateValidationError("候选元数据必须是 UTF-8 JSON 对象。") from exc
    if not isinstance(metadata, dict):
        raise CandidateValidationError("候选元数据必须是 JSON 对象。")

    candidate_source = metadata.get("candidate_source")
    if not isinstance(candidate_source, dict):
        raise CandidateValidationError("候选元数据缺少 candidate_source。")
    if candidate_source.get("entries_file") != manifest_name:
        raise CandidateValidationError("候选元数据的 entries_file 与实际清单不一致。")
    if candidate_source.get("entry_count") != len(validation.entries):
        raise CandidateValidationError("候选元数据的 entry_count 与实际清单不一致。")
    if candidate_source.get("entries_digest_sha256") != validation.manifest_digest_sha256:
        raise CandidateValidationError("候选元数据的清单 SHA-256 与实际清单不一致。")

    boundary = metadata.get("delivery_boundary")
    if not isinstance(boundary, dict):
        raise CandidateValidationError("候选元数据缺少 delivery_boundary。")
    if boundary.get("source_directory_only") != "source":
        raise CandidateValidationError("候选元数据未限定 source 为唯一交付目录。")
    if boundary.get("do_not_package_candidate_root") is not True:
        raise CandidateValidationError("候选元数据未禁止打包候选根目录。")

    privacy_gate = metadata.get("privacy_gate")
    if not isinstance(privacy_gate, dict):
        raise CandidateValidationError("候选元数据缺少 privacy_gate。")
    for key in ("credentials_included", "environment_values_included", "runtime_data_included"):
        if privacy_gate.get(key) is not False:
            raise CandidateValidationError(f"候选元数据隐私门禁未关闭：{key}")

    status_value = metadata.get("candidate_status")
    if status_value not in VALIDATED_CANDIDATE_STATUSES:
        raise CandidateValidationError("候选未处于允许交付前校验的已验证状态。")
    base_evidence = metadata.get("base_release_evidence")
    if not isinstance(base_evidence, dict):
        raise CandidateValidationError("候选元数据缺少 base_release_evidence。")
    release_id = base_evidence.get("release_id")
    if (
        not isinstance(release_id, str)
        or not RELEASE_ID_PATTERN.fullmatch(release_id)
        or release_id in {".", ".."}
    ):
        raise CandidateValidationError("候选元数据的基线 release_id 不安全。")
    _validate_size(base_evidence.get("entry_count"), label="候选元数据基线 entry_count")
    _validate_sha256(
        base_evidence.get("manifest_digest_sha256"),
        label="候选元数据基线 manifest_digest_sha256",
    )
    base_entries_file = base_evidence.get("entries_file")
    if base_entries_file != "base-source-manifest.jsonl":
        raise CandidateValidationError("候选元数据的基线 entries_file 不安全或不受支持。")
    base_manifest_path = metadata_path.parent / base_entries_file
    base_validation = load_manifest(base_manifest_path)
    if base_evidence.get("entry_count") != len(base_validation.entries):
        raise CandidateValidationError("候选元数据的基线 entry_count 与实际清单不一致。")
    if base_evidence.get("manifest_digest_sha256") != base_validation.manifest_digest_sha256:
        raise CandidateValidationError("候选元数据的基线清单 SHA-256 与实际清单不一致。")
    _validate_delta_from_base(
        metadata.get("delta_from_base"),
        base_validation=base_validation,
        candidate_validation=validation,
    )
    return DeliveryBinding(
        base_manifest_digest_sha256=base_validation.manifest_digest_sha256,
        base_release_id=release_id,
        candidate_manifest_digest_sha256=validation.manifest_digest_sha256,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="核验候选 source 目录与 JSONL 文件清单严格一致。",
    )
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument(
        "--metadata",
        type=Path,
        help="本机交付时一并核验的候选元数据；远端复验无需传入。",
    )
    parser.add_argument(
        "--allow-active-base-transients",
        action="store_true",
        help=(
            "仅供锁内 active 基线复验：忽略安全的根 .venv，并仅允许安全的 "
            "__pycache__/*.pyc；候选 source 不可使用。"
        ),
    )
    parser.add_argument(
        "--expected-manifest-sha256",
        help="锁内复验时必须匹配的、本机已验证清单 SHA-256。",
    )
    parser.add_argument(
        "--format",
        choices=("summary", "nul", "base-release-id", "delivery-binding"),
        default="summary",
        help="summary 输出审计摘要；nul 输出可直接传给 rsync 的 NUL 路径清单。",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.metadata is not None and args.allow_active_base_transients:
            raise CandidateValidationError("候选本机校验不允许启用 active 基线临时产物例外。")
        validation = validate_source(
            args.source_dir,
            args.manifest,
            allow_active_base_transients=args.allow_active_base_transients,
            expected_manifest_sha256=args.expected_manifest_sha256,
        )
        delivery_binding: DeliveryBinding | None = None
        if args.metadata is not None:
            delivery_binding = validate_metadata(
                args.metadata,
                manifest_name=args.manifest.name,
                validation=validation,
            )
    except (CandidateValidationError, OSError) as exc:
        print(f"candidate verification error: {exc}", file=sys.stderr)
        return 1

    if args.format == "nul":
        payload = b"\0".join(os.fsencode(entry.path) for entry in validation.entries) + b"\0"
        sys.stdout.buffer.write(payload)
    elif args.format == "base-release-id":
        if delivery_binding is None:
            print(
                "candidate verification error: --format base-release-id requires --metadata",
                file=sys.stderr,
            )
            return 1
        print(delivery_binding.base_release_id)
    elif args.format == "delivery-binding":
        if delivery_binding is None:
            print(
                "candidate verification error: --format delivery-binding requires --metadata",
                file=sys.stderr,
            )
            return 1
        print(
            "\t".join(
                (
                    delivery_binding.base_release_id,
                    delivery_binding.candidate_manifest_digest_sha256,
                    delivery_binding.base_manifest_digest_sha256,
                )
            )
        )
    else:
        print(
            "candidate_source=OK "
            f"files={len(validation.entries)} "
            f"manifest_sha256={validation.manifest_digest_sha256}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
