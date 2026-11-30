"""Fail-closed SQLite connections for strict preflight checks.

``mode=ro`` prevents writes to the main database, but a read-only SQLite
connection can still create WAL shared-memory or journal sidecars while it
opens a WAL database.  Preflight commands must be observational: they are
used before a channel is armed and must not alter its runtime directory.

The helper below deliberately uses SQLite's ``immutable=1`` URI option and
refuses any database that already has an active journal sidecar.  That makes
the connection unsuitable for a live worker (which must see WAL state), but
appropriate for a fail-closed readiness check.  File and sidecar snapshots
are checked before opening, after opening, and after closing to catch an
active writer racing the check.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import quote


_JOURNAL_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")


class ImmutableSQLiteReadOnlyError(RuntimeError):
    """A database cannot be safely inspected without touching runtime state."""


def _database_snapshot(path: Path) -> tuple[int, int, int, int, int, int]:
    selected = Path(path)
    if not selected.is_absolute():
        raise ImmutableSQLiteReadOnlyError("SQLite database path must be absolute")
    try:
        details = os.lstat(selected)
    except OSError as exc:
        raise ImmutableSQLiteReadOnlyError("SQLite database is unavailable") from exc
    if (
        stat.S_ISLNK(details.st_mode)
        or not stat.S_ISREG(details.st_mode)
        or details.st_nlink != 1
    ):
        raise ImmutableSQLiteReadOnlyError("SQLite database file is unsafe")
    return (
        int(details.st_dev),
        int(details.st_ino),
        int(details.st_size),
        int(details.st_mtime_ns),
        int(details.st_ctime_ns),
        int(details.st_nlink),
    )


def _assert_no_journal_sidecars(path: Path) -> None:
    for suffix in _JOURNAL_SIDECAR_SUFFIXES:
        sidecar = Path(f"{path}{suffix}")
        try:
            os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ImmutableSQLiteReadOnlyError(
                "SQLite journal sidecar cannot be inspected"
            ) from exc
        raise ImmutableSQLiteReadOnlyError(
            "SQLite database has an active journal sidecar"
        )


def _assert_snapshot_unchanged(
    path: Path,
    *,
    expected: tuple[int, int, int, int, int, int],
) -> None:
    if _database_snapshot(path) != expected:
        raise ImmutableSQLiteReadOnlyError("SQLite database changed during strict check")
    _assert_no_journal_sidecars(path)


@contextmanager
def connect_immutable_read_only(
    path: Path,
    *,
    timeout: float = 5,
) -> Iterator[sqlite3.Connection]:
    """Open ``path`` for a strictly non-mutating SQLite inspection.

    This deliberately rejects WAL/rollback-journal sidecars instead of reading
    a possibly stale main file with ``immutable=1``.  Runtime workers should
    keep using ordinary SQLite read connections so they can observe live WAL
    state.
    """

    selected = Path(path)
    snapshot = _database_snapshot(selected)
    _assert_no_journal_sidecars(selected)
    uri_path = quote(str(selected), safe="/")
    try:
        connection = sqlite3.connect(
            f"file:{uri_path}?mode=ro&immutable=1",
            uri=True,
            timeout=float(timeout),
        )
    except sqlite3.Error as exc:
        raise ImmutableSQLiteReadOnlyError("SQLite database cannot be opened read-only") from exc
    try:
        _assert_snapshot_unchanged(selected, expected=snapshot)
        yield connection
    finally:
        try:
            connection.close()
        finally:
            _assert_snapshot_unchanged(selected, expected=snapshot)


__all__ = [
    "ImmutableSQLiteReadOnlyError",
    "connect_immutable_read_only",
]
