"""Signed, disposable projections of already verified immutable CAS documents.

This cache is never a data authority. The reader must verify the active receipt
and the complete source file's path, size and SHA before calling ``load``. A
missing, unsigned, stale or damaged entry is a cache miss. No application or
canonical database imports are permitted here.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import uuid


PROJECTION_VERSION = "detail-parent-child-v2"
MAX_PROJECTION_BYTES = 32 * 1024 * 1024
_CACHE_PARTS = ("query_projection_cache", "v2")
_PURPOSE = b"local-tools-portal:changxiang-detail-projection:v2"

# Q8 puts its large form definitions beside dataset.data, not under columns.
# gf is the display-field schema consumed by _dataset_fieldname_by_fullname;
# dataFills and dataQuery define UI actions/associated queries; gridDefine is
# column presentation. None are row data or source-integrity declarations.
# Use an explicit exclusion set so unknown completeness/identity metadata is
# retained. Full-document readers continue returning every original field.
_DATASET_PRESENTATION_FIELDS = frozenset({
    "columns", "dataFills", "dataLink", "dataQuery", "edit_menus",
    "fieldFormulas", "g", "gf", "gridDefine", "index_groups",
})


def _encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def project_detail_document(document, parent_table: str, child_table: str):
    """Keep all structural declarations and row contents needed by validators.

    Associated-query results and Q8 form/action/column display schemas are not
    included. Absence or invalid shape of the original parent/child container
    remains visible to the source-integrity validator rather than becoming an
    invented empty table.
    """
    if not isinstance(document, dict):
        return document
    output = {key: value for key, value in document.items()
              if key not in {"dataset", "queries", "columns"}}
    dataset = document.get("dataset")
    if not isinstance(dataset, dict):
        if "dataset" in document:
            output["dataset"] = dataset
        return output
    projected = {key: value for key, value in dataset.items()
                 if key != "data" and key not in _DATASET_PRESENTATION_FIELDS}
    tables = dataset.get("data")
    if isinstance(tables, dict):
        selected = {}
        for name in dict.fromkeys((parent_table, child_table)):
            if name not in tables:
                continue
            table = tables[name]
            selected[name] = ({key: value for key, value in table.items() if key != "columns"}
                              if isinstance(table, dict) else table)
        projected["data"] = selected
    elif "data" in dataset:
        projected["data"] = tables
    output["dataset"] = projected
    return output


class DetailProjectionCache:
    def __init__(self, state_dir: Path | str):
        self.state_dir = Path(state_dir)
        secret = os.environ.get("PORTAL_SECRET_KEY", "")
        self._key = (hmac.new(secret.encode("utf-8"), _PURPOSE, hashlib.sha256).digest()
                     if secret else None)

    def binding(self, *, root: Path, digest: str, byte_count: int,
                table_name: str, module_name: str, rid: str, child_table: str):
        return {"version": PROJECTION_VERSION, "state_root": str(root),
                "digest": digest, "byte_count": byte_count, "table_name": table_name,
                "module_name": module_name, "rid": rid, "child_table": child_table}

    @staticmethod
    def _filename(binding) -> str:
        return hashlib.sha256(_encode(binding)).hexdigest() + ".json"

    @contextmanager
    def _directory(self, *, create: bool):
        """Pin private cache directories with no symlink traversal.

        Directory descriptors also make atomic replacement safe if a path is
        concurrently renamed. The trusted state root itself may be configured
        via a deployment symlink; only its resolved directory is opened.
        """
        descriptors = []
        try:
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(self.state_dir.resolve(strict=True), flags)
            descriptors.append(descriptor)
            for part in _CACHE_PARTS:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=descriptor)
                    except FileExistsError:
                        pass
                descriptor = os.open(part, flags, dir_fd=descriptor)
                descriptors.append(descriptor)
                metadata = os.fstat(descriptor)
                if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
                        or stat.S_IMODE(metadata.st_mode) & 0o077):
                    raise OSError("Projection cache directory is not private")
            yield descriptor
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def load(self, binding):
        if self._key is None:
            return None
        try:
            with self._directory(create=False) as directory:
                descriptor = os.open(self._filename(binding), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                     | getattr(os, "O_CLOEXEC", 0), dir_fd=directory)
                with os.fdopen(descriptor, "rb") as handle:
                    metadata = os.fstat(handle.fileno())
                    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                            # A concurrent atomic replacement can unlink the
                            # already-open previous file. Its signed contents
                            # remain readable; external hardlinks do not.
                            or metadata.st_nlink > 1 or stat.S_IMODE(metadata.st_mode) & 0o077
                            or not 1 <= metadata.st_size <= MAX_PROJECTION_BYTES):
                        return None
                    raw = handle.read(MAX_PROJECTION_BYTES + 1)
            if len(raw) != metadata.st_size:
                return None
            envelope = json.loads(raw.decode("utf-8"))
            if (not isinstance(envelope, dict) or envelope.get("binding") != binding
                    or not isinstance(envelope.get("signature"), str)):
                return None
            unsigned = {"binding": envelope["binding"], "projection": envelope.get("projection")}
            signature = hmac.new(self._key, _encode(unsigned), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, envelope["signature"]):
                return None
            return envelope.get("projection")
        except (OSError, ValueError, TypeError, RecursionError, UnicodeDecodeError):
            return None

    def store(self, binding, projection) -> None:
        if self._key is None:
            return
        temporary = None
        try:
            unsigned = {"binding": binding, "projection": projection}
            signature = hmac.new(self._key, _encode(unsigned), hashlib.sha256).hexdigest()
            raw = _encode({**unsigned, "signature": signature})
            if len(raw) > MAX_PROJECTION_BYTES:
                return
            with self._directory(create=True) as directory:
                name = self._filename(binding)
                temporary = f".{name}.{uuid.uuid4().hex}.tmp"
                try:
                    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                                         0o600, dir_fd=directory)
                    with os.fdopen(descriptor, "wb") as handle:
                        handle.write(raw)
                    # Cache durability is optional, atomic visibility is not.
                    # Avoid a per-document fsync storm during a full scan.
                    os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                    temporary = None
                finally:
                    if temporary:
                        try:
                            os.unlink(temporary, dir_fd=directory)
                        except OSError:
                            pass
        except (OSError, ValueError, TypeError, RecursionError):
            # A full, verified source result remains valid if this optional
            # cache cannot be written (read-only mount, disk full, etc.).
            return


__all__ = ["DetailProjectionCache", "project_detail_document", "PROJECTION_VERSION"]
