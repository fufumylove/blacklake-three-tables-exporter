"""Fail-closed garbage collection for packaging preview caches."""
from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .preview_cache import (
    PREVIEW_CACHE_SCHEMA,
    PreviewCacheKey,
    parse_preview_cache_name,
    preview_cache_maintenance_lock,
)


CurrentGenerationResolver = Callable[[PreviewCacheKey], bool | None]

_KNOWN_LEGACY_CACHE_RE = re.compile(
    r"^[1-9]\d*-(?:"
    r"[0-9a-f]{14,64}"
    r"|p[1-9]\d*-[0-9a-f]{14,64}"
    r"|p[1-9]\d*-[1-9]\d*dpi-[0-9a-f]{14,64}"
    r"|p[1-9]\d*-thumb-[1-9]\d*-[0-9a-f]{14,64}"
    r")\.png$"
)
_FAILURE_MARKER_RE = re.compile(
    r"^\.compact-batch-[1-9]\d*-[1-9]\d*-[0-9a-f]{24}\.failed$"
)
_MARKER_STAGING_RE = re.compile(
    r"^\.\.compact-batch-[1-9]\d*-[1-9]\d*-[0-9a-f]{24}\.failed\."
    r"[A-Za-z0-9_-]+\.tmp$"
)
_BATCH_STAGING_RE = re.compile(
    r"^\.compact-thumbnail-batch\.[A-Za-z0-9_-]+\.render"
    r"(?:-[1-9]\d*\.png)?$"
)
_SINGLE_STAGING_RE = re.compile(
    r"^\.[1-9]\d*-p[1-9]\d*-(?:req[1-9]\d*dpi|thumb-[1-9]\d*)-"
    + re.escape(PREVIEW_CACHE_SCHEMA)
    + r"-[0-9a-f]{20}\.[A-Za-z0-9_-]+\.render(?:\.png)?$"
)


@dataclass(frozen=True, slots=True)
class PreviewCacheGcPolicy:
    """Conservative limits for the standalone collector."""

    stale_after_seconds: int = 30 * 24 * 60 * 60
    soft_max_bytes: int = 2 * 1024 * 1024 * 1024
    capacity_min_age_seconds: int = 60 * 60
    transient_min_age_seconds: int = 60 * 60
    max_entries: int = 100_000
    max_deletions: int = 10_000

    def __post_init__(self) -> None:
        for field_name in (
            "stale_after_seconds",
            "soft_max_bytes",
            "capacity_min_age_seconds",
            "transient_min_age_seconds",
            "max_entries",
            "max_deletions",
        ):
            if int(getattr(self, field_name)) <= 0:
                raise ValueError(f"{field_name} must be positive")


@dataclass(slots=True)
class PreviewCacheGcResult:
    """Bounded, non-sensitive telemetry for one collection attempt."""

    lock_acquired: bool = False
    dry_run: bool = False
    scanned_entries: int = 0
    scan_truncated: bool = False
    managed_files: int = 0
    managed_bytes: int = 0
    current_files: int = 0
    current_bytes: int = 0
    stale_files: int = 0
    stale_bytes: int = 0
    legacy_files: int = 0
    unknown_files: int = 0
    unsafe_files: int = 0
    recent_files: int = 0
    transient_files: int = 0
    eligible_files: int = 0
    eligible_bytes: int = 0
    deleted_files: int = 0
    deleted_bytes: int = 0
    deleted_stale_pngs: int = 0
    deleted_failure_markers: int = 0
    deleted_staging_files: int = 0
    resolver_errors: int = 0
    filesystem_errors: int = 0
    actual_remaining_managed_bytes: int = 0
    projected_remaining_managed_bytes: int = 0
    over_soft_cap_bytes: int = 0

    def as_payload(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class _FileCandidate:
    name: str
    kind: str
    size: int
    mtime_ns: int
    identity: tuple[int, int, int, int, int, int]
    cache_key: PreviewCacheKey | None = None


def _candidate_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        int(metadata.st_dev),
        int(metadata.st_ino),
        int(metadata.st_size),
        int(metadata.st_mtime_ns),
        int(metadata.st_mode),
        int(metadata.st_nlink),
    )


def _candidate_kind(name: str) -> tuple[str, PreviewCacheKey | None] | None:
    cache_key = parse_preview_cache_name(name)
    if cache_key is not None:
        return "canonical_png", cache_key
    if _KNOWN_LEGACY_CACHE_RE.fullmatch(name):
        return "legacy_png", None
    if _FAILURE_MARKER_RE.fullmatch(name):
        return "failure_marker", None
    if (
        _MARKER_STAGING_RE.fullmatch(name)
        or _BATCH_STAGING_RE.fullmatch(name)
        or _SINGLE_STAGING_RE.fullmatch(name)
    ):
        return "staging", None
    return None


def _open_verified_candidate(root_descriptor: int, candidate: _FileCandidate) -> int | None:
    """Open the exact scanned inode, rejecting links and pathname replacement."""

    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor: int | None = None
    try:
        descriptor = os.open(candidate.name, flags, dir_fd=root_descriptor)
        opened = os.fstat(descriptor)
        linked = os.stat(
            candidate.name,
            dir_fd=root_descriptor,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(linked.st_mode)
            or opened.st_nlink != 1
            or linked.st_nlink != 1
            or _candidate_identity(opened) != candidate.identity
            or _candidate_identity(linked) != candidate.identity
        ):
            os.close(descriptor)
            return None
        return descriptor
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        return None


def _unlink_verified_candidate(root_descriptor: int, candidate: _FileCandidate) -> bool:
    descriptor = _open_verified_candidate(root_descriptor, candidate)
    if descriptor is None:
        return False
    try:
        final_link = os.stat(
            candidate.name,
            dir_fd=root_descriptor,
            follow_symlinks=False,
        )
        if _candidate_identity(final_link) != candidate.identity:
            return False
        os.unlink(candidate.name, dir_fd=root_descriptor)
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _directory_descriptor(preview_dir: Path) -> int:
    linked = os.stat(preview_dir, follow_symlinks=False)
    if not stat.S_ISDIR(linked.st_mode) or stat.S_ISLNK(linked.st_mode):
        raise OSError("unsafe packaging preview cache directory")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(preview_dir, flags)
    opened = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(opened.st_mode)
        or (opened.st_dev, opened.st_ino) != (linked.st_dev, linked.st_ino)
    ):
        os.close(descriptor)
        raise OSError("replaced packaging preview cache directory")
    return descriptor


def cleanup_preview_cache(
    preview_dir: Path,
    *,
    current_generation_resolver: CurrentGenerationResolver,
    now: float | None = None,
    policy: PreviewCacheGcPolicy | None = None,
    dry_run: bool = False,
) -> PreviewCacheGcResult:
    """Remove only proven stale cache objects under a global nonblocking lock."""

    active_policy = policy or PreviewCacheGcPolicy()
    result = PreviewCacheGcResult(dry_run=bool(dry_run))
    root = Path(preview_dir)
    try:
        with preview_cache_maintenance_lock(
            root,
            exclusive=True,
            blocking=False,
        ) as acquired:
            result.lock_acquired = bool(acquired)
            if not acquired:
                return result
            if not root.exists():
                return result
            root_descriptor = _directory_descriptor(root)
            try:
                _cleanup_locked(
                    root,
                    root_descriptor,
                    current_generation_resolver=current_generation_resolver,
                    now=time.time() if now is None else float(now),
                    policy=active_policy,
                    result=result,
                )
            finally:
                os.close(root_descriptor)
    except (OSError, ValueError):
        result.filesystem_errors += 1
    return result


def _cleanup_locked(
    preview_dir: Path,
    root_descriptor: int,
    *,
    current_generation_resolver: CurrentGenerationResolver,
    now: float,
    policy: PreviewCacheGcPolicy,
    result: PreviewCacheGcResult,
) -> None:
    stale_candidates: list[_FileCandidate] = []
    housekeeping_candidates: list[_FileCandidate] = []
    now_ns = int(now * 1_000_000_000)
    try:
        entries = os.scandir(root_descriptor)
    except OSError:
        result.filesystem_errors += 1
        return
    with entries:
        for entry in entries:
            if result.scanned_entries >= policy.max_entries:
                result.scan_truncated = True
                break
            result.scanned_entries += 1
            classified = _candidate_kind(entry.name)
            if classified is None:
                result.unknown_files += 1
                continue
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError:
                result.filesystem_errors += 1
                continue
            if (
                not stat.S_ISREG(metadata.st_mode)
                or stat.S_ISLNK(metadata.st_mode)
                or metadata.st_nlink != 1
            ):
                result.unsafe_files += 1
                continue
            kind, cache_key = classified
            candidate = _FileCandidate(
                name=entry.name,
                kind=kind,
                size=max(int(metadata.st_size), 0),
                mtime_ns=int(metadata.st_mtime_ns),
                identity=_candidate_identity(metadata),
                cache_key=cache_key,
            )
            age_seconds = (now_ns - candidate.mtime_ns) / 1_000_000_000
            if kind in {"failure_marker", "staging"}:
                result.transient_files += 1
                if age_seconds >= policy.transient_min_age_seconds:
                    housekeeping_candidates.append(candidate)
                else:
                    result.recent_files += 1
                continue

            result.managed_files += 1
            result.managed_bytes += candidate.size
            if kind == "legacy_png":
                result.legacy_files += 1
                result.stale_files += 1
                result.stale_bytes += candidate.size
                stale_candidates.append(candidate)
                if age_seconds < 0:
                    result.recent_files += 1
                continue
            if cache_key is None or cache_key.schema != PREVIEW_CACHE_SCHEMA:
                result.unknown_files += 1
                continue
            try:
                current = current_generation_resolver(cache_key)
            except Exception:
                result.resolver_errors += 1
                result.unknown_files += 1
                continue
            if current is True:
                result.current_files += 1
                result.current_bytes += candidate.size
                continue
            if current is not False:
                result.unknown_files += 1
                continue
            result.stale_files += 1
            result.stale_bytes += candidate.size
            stale_candidates.append(candidate)
            if age_seconds < 0:
                result.recent_files += 1

    # Deleting from a partial inventory could evict the wrong files and would
    # make the capacity telemetry look complete when it is only a lower bound.
    # Fail closed and let the standalone runner surface the truncation.
    if result.scan_truncated:
        result.actual_remaining_managed_bytes = result.managed_bytes
        result.projected_remaining_managed_bytes = result.managed_bytes
        result.over_soft_cap_bytes = max(
            result.managed_bytes - policy.soft_max_bytes,
            0,
        )
        return

    deleted_names: set[str] = set()
    attempted_names: set[str] = set()
    deletion_budget = policy.max_deletions

    def remove(candidate: _FileCandidate) -> bool:
        nonlocal deletion_budget
        if deletion_budget <= 0 or candidate.name in attempted_names:
            return False
        attempted_names.add(candidate.name)
        deletion_budget -= 1
        result.eligible_files += 1
        result.eligible_bytes += candidate.size
        if result.dry_run:
            deleted_names.add(candidate.name)
            return True
        if not _unlink_verified_candidate(root_descriptor, candidate):
            result.filesystem_errors += 1
            return False
        deleted_names.add(candidate.name)
        result.deleted_files += 1
        result.deleted_bytes += candidate.size
        if candidate.kind in {"canonical_png", "legacy_png"}:
            result.deleted_stale_pngs += 1
        elif candidate.kind == "failure_marker":
            result.deleted_failure_markers += 1
        else:
            result.deleted_staging_files += 1
        return True

    oldest_first = lambda item: (item.mtime_ns, item.name)
    for candidate in sorted(housekeeping_candidates, key=oldest_first):
        remove(candidate)

    stale_by_age = [
        candidate
        for candidate in stale_candidates
        if 0 <= (now_ns - candidate.mtime_ns) / 1_000_000_000
        and (now_ns - candidate.mtime_ns) / 1_000_000_000
        >= policy.stale_after_seconds
    ]
    for candidate in sorted(stale_by_age, key=oldest_first):
        remove(candidate)

    projected_deleted_managed_bytes = sum(
        candidate.size
        for candidate in stale_candidates
        if candidate.name in deleted_names
    )
    actual_deleted_managed_bytes = (
        projected_deleted_managed_bytes
        if not result.dry_run
        else 0
    )
    capacity_remaining = result.managed_bytes - projected_deleted_managed_bytes
    capacity_candidates = [
        candidate
        for candidate in stale_candidates
        if candidate.name not in attempted_names
        and 0 <= (now_ns - candidate.mtime_ns) / 1_000_000_000
        and (now_ns - candidate.mtime_ns) / 1_000_000_000
        >= policy.capacity_min_age_seconds
    ]
    for candidate in sorted(capacity_candidates, key=oldest_first):
        if capacity_remaining <= policy.soft_max_bytes:
            break
        if remove(candidate):
            capacity_remaining -= candidate.size
            if not result.dry_run:
                actual_deleted_managed_bytes += candidate.size

    result.actual_remaining_managed_bytes = max(
        result.managed_bytes - actual_deleted_managed_bytes,
        0,
    )
    result.projected_remaining_managed_bytes = max(capacity_remaining, 0)
    effective_remaining = (
        result.projected_remaining_managed_bytes
        if result.dry_run
        else result.actual_remaining_managed_bytes
    )
    result.over_soft_cap_bytes = max(
        effective_remaining - policy.soft_max_bytes,
        0,
    )
