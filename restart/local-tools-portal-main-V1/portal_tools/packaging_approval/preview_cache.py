"""Shared packaging-preview cache naming and maintenance locking.

The web renderer and the standalone cache collector must agree on both the
cache-key contract and the lock that protects staging/publish operations.  The
helpers in this module are deliberately independent from Flask so the
maintenance runner does not need to import the whole application.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


PREVIEW_CACHE_SCHEMA = "v2"
PREVIEW_DPI_TIERS = (150, 220, 320, 480, 640, 800)
PREVIEW_MAX_AXIS_PIXELS = 22_000
PREVIEW_MAINTENANCE_LOCK_NAME = ".preview-cache-maintenance.lock"

_CACHE_NAME_RE = re.compile(
    r"^(?P<version_id>[1-9]\d*)-p(?P<page_number>[1-9]\d*)-"
    r"(?:(?:req(?P<requested_dpi>[1-9]\d*)dpi)|(?:thumb-(?P<thumbnail_axis>[1-9]\d*)))"
    r"-(?P<schema>v[1-9]\d*)-(?P<digest>[0-9a-f]{20})\.png$"
)


@dataclass(frozen=True, slots=True)
class PreviewCacheKey:
    """Fields encoded in one canonical preview-cache filename."""

    name: str
    version_id: int
    page_number: int
    cache_kind: str
    cache_setting: int
    schema: str
    digest: str


def parse_preview_cache_name(name: object) -> PreviewCacheKey | None:
    """Parse only the canonical versioned cache filename contract."""

    normalized = str(name or "")
    match = _CACHE_NAME_RE.fullmatch(normalized)
    if match is None:
        return None
    requested_dpi = match.group("requested_dpi")
    thumbnail_axis = match.group("thumbnail_axis")
    return PreviewCacheKey(
        name=normalized,
        version_id=int(match.group("version_id")),
        page_number=int(match.group("page_number")),
        cache_kind="page" if requested_dpi is not None else "thumbnail",
        cache_setting=int(requested_dpi or thumbnail_axis or 0),
        schema=match.group("schema"),
        digest=match.group("digest"),
    )


def build_preview_cache_name(
    version: Mapping[str, object],
    *,
    page_number: int,
    cache_kind: str,
    cache_setting: int,
    source_fingerprint: Sequence[int],
    schema: str = PREVIEW_CACHE_SCHEMA,
    dpi_tiers: Sequence[int] = PREVIEW_DPI_TIERS,
    max_axis_pixels: int = PREVIEW_MAX_AXIS_PIXELS,
) -> str | None:
    """Return the canonical name for one source generation and render slot."""

    if cache_kind not in {"page", "thumbnail"}:
        return None
    try:
        version_id = int(version.get("id") or 0)
        normalized_page = int(page_number)
        normalized_setting = int(cache_setting)
        normalized_fingerprint = tuple(int(item) for item in source_fingerprint)
    except (TypeError, ValueError):
        return None
    if (
        version_id <= 0
        or normalized_page <= 0
        or normalized_setting <= 0
        or len(normalized_fingerprint) != 5
        or not re.fullmatch(r"v[1-9]\d*", str(schema or ""))
    ):
        return None
    fingerprint_text = ":".join(str(item) for item in normalized_fingerprint)
    digest_seed = (
        f"{schema}:{cache_kind}:{version_id}:{normalized_page}:"
        f"{normalized_setting}:{version.get('stored_relpath') or ''}:{fingerprint_text}:"
        f"{tuple(int(item) for item in dpi_tiers)}:{int(max_axis_pixels)}"
    )
    digest = hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:20]
    cache_label = (
        f"req{normalized_setting}dpi"
        if cache_kind == "page"
        else f"thumb-{normalized_setting}"
    )
    return (
        f"{version_id}-p{normalized_page}-{cache_label}-{schema}-{digest}.png"
    )


def build_preview_cache_path(
    preview_dir: Path,
    version: Mapping[str, object],
    *,
    page_number: int,
    cache_kind: str,
    cache_setting: int,
    source_fingerprint: Sequence[int],
    schema: str = PREVIEW_CACHE_SCHEMA,
    dpi_tiers: Sequence[int] = PREVIEW_DPI_TIERS,
    max_axis_pixels: int = PREVIEW_MAX_AXIS_PIXELS,
) -> Path | None:
    """Build a cache path proven to remain an immediate child of the cache."""

    name = build_preview_cache_name(
        version,
        page_number=page_number,
        cache_kind=cache_kind,
        cache_setting=cache_setting,
        source_fingerprint=source_fingerprint,
        schema=schema,
        dpi_tiers=dpi_tiers,
        max_axis_pixels=max_axis_pixels,
    )
    if name is None:
        return None
    resolved_root = Path(preview_dir).resolve()
    candidate = resolved_root / name
    return candidate if candidate.parent == resolved_root else None


def resolve_version_source_path(files_dir: Path, stored_relpath: object) -> Path | None:
    """Resolve a stored version path without allowing it outside its root."""

    relpath = str(stored_relpath or "").strip()
    if not relpath:
        return None
    resolved_root = Path(files_dir).resolve()
    candidate = (resolved_root / relpath).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def preview_maintenance_lock_path(preview_dir: Path) -> Path:
    """Keep the persistent lock outside the directory traversed by GC."""

    return Path(preview_dir).parent / PREVIEW_MAINTENANCE_LOCK_NAME


@contextmanager
def preview_cache_maintenance_lock(
    preview_dir: Path,
    *,
    exclusive: bool,
    blocking: bool = True,
) -> Iterator[bool]:
    """Coordinate render I/O (shared) with standalone collection (exclusive)."""

    lock_path = preview_maintenance_lock_path(Path(preview_dir))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = (
        os.O_RDWR
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor: int | None = None
    locked = False
    try:
        try:
            descriptor = os.open(lock_path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            descriptor = os.open(lock_path, flags)
        opened = os.fstat(descriptor)
        linked = os.stat(lock_path, follow_symlinks=False)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(linked.st_mode)
            or opened.st_nlink != 1
            or linked.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (linked.st_dev, linked.st_ino)
        ):
            raise OSError("unsafe packaging preview maintenance lock")
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            operation |= fcntl.LOCK_NB
        try:
            fcntl.flock(descriptor, operation)
        except BlockingIOError:
            yield False
            return
        locked = True
        linked_after = os.stat(lock_path, follow_symlinks=False)
        locked_stat = os.fstat(descriptor)
        if (
            not stat.S_ISREG(linked_after.st_mode)
            or linked_after.st_nlink != 1
            or (locked_stat.st_dev, locked_stat.st_ino)
            != (linked_after.st_dev, linked_after.st_ino)
        ):
            raise OSError("replaced packaging preview maintenance lock")
        yield True
    finally:
        if descriptor is not None:
            try:
                if locked:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
