"""Shared storage headroom policy for Changxiang full-history imports.

The importer must check this policy before starting every new batch.  A batch
already being committed may finish atomically, but no following batch may
start once either stop condition is true.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar


GIB = 1024**3
STOP_USED_RATIO = 0.90
STOP_FREE_BYTES = 10 * GIB


@dataclass(frozen=True, slots=True)
class StorageHeadroom:
    total_bytes: int
    used_bytes: int
    free_bytes: int
    used_ratio: float
    stop_required: bool
    stop_reasons: tuple[str, ...]

    @property
    def used_percent(self) -> float:
        return self.used_ratio * 100


def evaluate_storage_headroom(
    *,
    total_bytes: int,
    used_bytes: int,
    free_bytes: int,
) -> StorageHeadroom:
    """Evaluate the fixed 90%-or-10GiB stop policy from supplied facts."""

    values = (total_bytes, used_bytes, free_bytes)
    if any(not isinstance(value, int) for value in values):
        raise TypeError("storage byte counts must be integers")
    if total_bytes <= 0:
        raise ValueError("total_bytes must be positive")
    if used_bytes < 0 or free_bytes < 0:
        raise ValueError("used_bytes and free_bytes cannot be negative")
    if used_bytes > total_bytes or free_bytes > total_bytes:
        raise ValueError("used_bytes/free_bytes cannot exceed total_bytes")

    # Match GNU ``df`` semantics on filesystems with reserved blocks: the
    # operator-visible percentage is used / (used + available), not used /
    # total.  This is also the more conservative import-stop decision.
    visible_capacity = used_bytes + free_bytes
    if visible_capacity <= 0:
        raise ValueError("used_bytes + free_bytes must be positive")
    used_ratio = used_bytes / visible_capacity
    reasons: list[str] = []
    if used_ratio >= STOP_USED_RATIO:
        reasons.append("used_ratio_gte_90_percent")
    if free_bytes < STOP_FREE_BYTES:
        reasons.append("free_bytes_lt_10_gib")
    return StorageHeadroom(
        total_bytes=total_bytes,
        used_bytes=used_bytes,
        free_bytes=free_bytes,
        used_ratio=used_ratio,
        stop_required=bool(reasons),
        stop_reasons=tuple(reasons),
    )


def storage_headroom(path: str | Path) -> StorageHeadroom:
    """Read filesystem usage for ``path`` and evaluate the shared policy."""

    usage = shutil.disk_usage(Path(path))
    return evaluate_storage_headroom(
        total_bytes=int(usage.total),
        used_bytes=int(usage.used),
        free_bytes=int(usage.free),
    )


ErrorT = TypeVar("ErrorT", bound=Exception)


def assert_storage_headroom(
    path: str | Path,
    *,
    error_cls: type[ErrorT] = RuntimeError,
) -> StorageHeadroom:
    """Return current headroom or raise before a new import batch starts."""

    headroom = storage_headroom(path)
    if headroom.stop_required:
        reasons = ", ".join(headroom.stop_reasons)
        raise error_cls(
            "Changxiang import storage guard stopped the next batch: "
            f"{reasons}; used={headroom.used_percent:.2f}%, "
            f"free={headroom.free_bytes / GIB:.2f} GiB"
        )
    return headroom


def should_stop(path: str | Path) -> bool:
    """Return whether a new import batch must not start."""

    return storage_headroom(path).stop_required
