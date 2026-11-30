"""Fast, source-aware PDF page metadata reads for packaging previews."""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path


SourceFingerprint = tuple[int, int, int, int, int]
_SourceCacheKey = tuple[str, SourceFingerprint]
_PageCacheKey = tuple[_SourceCacheKey, int]

_METADATA_CACHE_MAX_ENTRIES = 512
_DOCUMENT_CACHE_MAX_ENTRIES = 256
_PYPDF_FALLBACK_MAX_BYTES = 128 * 1024 * 1024
_CACHE_LOCK = threading.Lock()
_PAGE_CACHE: OrderedDict[_PageCacheKey, "PdfPageMetadata"] = OrderedDict()
_DOCUMENT_CACHE: OrderedDict[_SourceCacheKey, int] = OrderedDict()
_SOURCE_LOCKS = tuple(threading.Lock() for _ in range(32))


@dataclass(frozen=True, slots=True)
class PdfPageMetadata:
    """Validated metadata for one resolved page of a specific PDF generation."""

    page_count: int
    page_number: int
    page_size_points: tuple[float, float]
    provider: str
    source_fingerprint: SourceFingerprint


def pdf_source_fingerprint(file_path: Path) -> SourceFingerprint | None:
    """Return an identity that changes when the source file is replaced or edited."""

    try:
        source_stat = file_path.stat()
    except OSError:
        return None
    return (
        int(source_stat.st_dev),
        int(source_stat.st_ino),
        int(source_stat.st_size),
        int(source_stat.st_mtime_ns),
        int(source_stat.st_ctime_ns),
    )


def _source_cache_key(file_path: Path, fingerprint: SourceFingerprint) -> _SourceCacheKey:
    return str(file_path.resolve(strict=False)), fingerprint


def _bounded_cache_put(cache: OrderedDict, key: object, value: object, *, maximum: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > maximum:
        cache.popitem(last=False)


def _cached_metadata(source_key: _SourceCacheKey, requested_page: int) -> PdfPageMetadata | None:
    with _CACHE_LOCK:
        page_count = _DOCUMENT_CACHE.get(source_key)
        if page_count is None:
            return None
        _DOCUMENT_CACHE.move_to_end(source_key)
        resolved_page = min(max(int(requested_page), 1), page_count)
        page_key = (source_key, resolved_page)
        metadata = _PAGE_CACHE.get(page_key)
        if metadata is not None:
            _PAGE_CACHE.move_to_end(page_key)
        return metadata


def _known_page_count(source_key: _SourceCacheKey) -> int | None:
    with _CACHE_LOCK:
        page_count = _DOCUMENT_CACHE.get(source_key)
        if page_count is not None:
            _DOCUMENT_CACHE.move_to_end(source_key)
        return page_count


def _remember_metadata(source_key: _SourceCacheKey, metadata: PdfPageMetadata) -> None:
    with _CACHE_LOCK:
        _bounded_cache_put(
            _DOCUMENT_CACHE,
            source_key,
            metadata.page_count,
            maximum=_DOCUMENT_CACHE_MAX_ENTRIES,
        )
        _bounded_cache_put(
            _PAGE_CACHE,
            (source_key, metadata.page_number),
            metadata,
            maximum=_METADATA_CACHE_MAX_ENTRIES,
        )


def clear_pdf_metadata_cache() -> None:
    """Clear successful metadata entries; intended for deterministic tests/benchmarks."""

    with _CACHE_LOCK:
        _PAGE_CACHE.clear()
        _DOCUMENT_CACHE.clear()


def _validated_page_size(width: object, height: object) -> tuple[float, float] | None:
    try:
        values = (round(float(width), 3), round(float(height), 3))
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in values):
        return None
    return values


def _pdfinfo_metadata(
    file_path: Path,
    *,
    pdfinfo_path: str,
    requested_page: int,
    known_page_count: int | None,
    source_fingerprint: SourceFingerprint,
    timeout: int,
) -> PdfPageMetadata | None:
    probe_page = min(requested_page, known_page_count) if known_page_count else requested_page
    try:
        completed = subprocess.run(
            [pdfinfo_path, "-box", "-f", str(probe_page), "-l", str(probe_page), str(file_path)],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return None
    except Exception:
        return None
    if completed.returncode != 0:
        range_match = re.search(r"last page \((\d+)\)", completed.stderr or "", re.IGNORECASE)
        if known_page_count is None and range_match:
            try:
                discovered_page_count = max(int(range_match.group(1)), 1)
            except (TypeError, ValueError, OverflowError):
                return None
            return _pdfinfo_metadata(
                file_path,
                pdfinfo_path=pdfinfo_path,
                requested_page=requested_page,
                known_page_count=discovered_page_count,
                source_fingerprint=source_fingerprint,
                timeout=timeout,
            )
        return None
    output = completed.stdout or ""
    count_match = re.search(r"^Pages:\s+(\d+)\s*$", output, re.MULTILINE)
    if not count_match:
        return None
    try:
        page_count = max(int(count_match.group(1)), 1)
    except (TypeError, ValueError, OverflowError):
        return None
    resolved_page = min(requested_page, page_count)
    if resolved_page != probe_page:
        return None
    media_box_match = re.search(
        rf"^Page\s+{resolved_page}\s+MediaBox:\s+"
        r"([0-9.eE+-]+)\s+([0-9.eE+-]+)\s+([0-9.eE+-]+)\s+([0-9.eE+-]+)\s*$",
        output,
        re.MULTILINE,
    )
    if not media_box_match:
        return None
    try:
        x1, y1, x2, y2 = (float(value) for value in media_box_match.groups())
    except (TypeError, ValueError, OverflowError):
        return None
    page_size = _validated_page_size(abs(x2 - x1), abs(y2 - y1))
    if page_size is None:
        return None
    return PdfPageMetadata(
        page_count=page_count,
        page_number=resolved_page,
        page_size_points=page_size,
        provider="pdfinfo",
        source_fingerprint=source_fingerprint,
    )


def _pypdf_metadata(
    file_path: Path,
    *,
    requested_page: int,
    source_fingerprint: SourceFingerprint,
) -> PdfPageMetadata | None:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(file_path), strict=False)
        page_count = len(reader.pages)
        if page_count < 1:
            return None
        resolved_page = min(requested_page, page_count)
        page = reader.pages[resolved_page - 1]
        page_size = _validated_page_size(
            float(page.mediabox.width),
            float(page.mediabox.height),
        )
        if page_size is None:
            return None
        return PdfPageMetadata(
            page_count=page_count,
            page_number=resolved_page,
            page_size_points=page_size,
            provider="pypdf",
            source_fingerprint=source_fingerprint,
        )
    except Exception:
        return None


def read_pdf_page_metadata(
    file_path: Path,
    *,
    requested_page: int = 1,
    expected_fingerprint: SourceFingerprint | None = None,
    timeout: int = 12,
) -> PdfPageMetadata | None:
    """Read page count and one MediaBox size with one normal external probe.

    Only successful, source-stable results are cached. A failed ``pdfinfo``
    probe is retried on a later request; pypdf is used only when ``pdfinfo`` is
    unavailable and the source is within the fallback size limit. A manually
    requested out-of-range page may use one extra ``pdfinfo`` call to clamp it.
    """

    file_path = Path(file_path)
    requested_page = max(int(requested_page or 1), 1)
    source_fingerprint = pdf_source_fingerprint(file_path)
    if source_fingerprint is None:
        return None
    if expected_fingerprint is not None and source_fingerprint != expected_fingerprint:
        return None
    source_key = _source_cache_key(file_path, source_fingerprint)
    cached = _cached_metadata(source_key, requested_page)
    if cached is not None:
        return cached

    source_lock = _SOURCE_LOCKS[hash(source_key) % len(_SOURCE_LOCKS)]
    with source_lock:
        if pdf_source_fingerprint(file_path) != source_fingerprint:
            return None
        cached = _cached_metadata(source_key, requested_page)
        if cached is not None:
            return cached
        pdfinfo_path = shutil.which("pdfinfo")
        metadata = None
        if pdfinfo_path:
            metadata = _pdfinfo_metadata(
                file_path,
                pdfinfo_path=pdfinfo_path,
                requested_page=requested_page,
                known_page_count=_known_page_count(source_key),
                source_fingerprint=source_fingerprint,
                timeout=max(int(timeout), 1),
            )
        elif source_fingerprint[2] <= _PYPDF_FALLBACK_MAX_BYTES:
            metadata = _pypdf_metadata(
                file_path,
                requested_page=requested_page,
                source_fingerprint=source_fingerprint,
            )
        if metadata is None or pdf_source_fingerprint(file_path) != source_fingerprint:
            return None
        _remember_metadata(source_key, metadata)
        return metadata
