"""Signed disposable report projections, never an authority for source contents.

The builder validates complete canonical details once. Each indexed read still
checks its current pinned receipt and the whole original CAS file's SHA. Account
permissions are applied before building and again when reading. Business version
selection, cancellation, dates, quantities and currencies remain in reports.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
from dataclasses import asdict
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
import uuid
import zlib

from portal_tools.q8_data.active_catalog import ActiveCatalogReader, ActiveCatalogReadError
from .source_integrity import RID_FIELDS, deduplicate_headers, validate_detail_table

READ_MODEL_VERSION = "canonical-report-projection-v2"
TABLES = {"PurchasePlans": "PurchasePlansLine", "SalesOrders": "SalesOrdersline"}
# Loading/serializing SQLite can briefly hold three image copies. Keep this
# bounded well below the production worker memory budget; oversized sources
# retain the batch-only path instead of attempting an unbounded cache.
MAX_IMAGE_BYTES = 128 * 1024 * 1024
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_DICTIONARY_BYTES = 32768
_MAGIC = b"CXREPORT2\n"
_PURPOSE = b"local-tools-portal:canonical-report-projection:v2"


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _modules(reader):
    catalog = reader.catalog()
    modules = tuple(sorted((m for m in catalog if m.table_name in TABLES), key=lambda m: m.table_name))
    if len(modules) != 2 or {m.table_name for m in modules} != set(TABLES):
        raise ActiveCatalogReadError("分析索引需要唯一且完整的采购计划和销售合同来源。")
    return modules


def _binding(reader, modules):
    # A code change to source identity, projection or permission rules must not
    # reuse projections built under the previous implementation.
    here = Path(__file__).resolve().parent
    paths = (Path(__file__), here / "source_integrity.py", here / "access.py",
             here.parent / "q8_data" / "detail_projection_cache.py",
             here.parent / "q8_data" / "access_policy.py",
             here.parent / "q8_data" / "active_catalog.py",
             here.parent / "q8_data" / "permissions.py")
    rules = hashlib.sha256(b"".join(hashlib.sha256(p.read_bytes()).digest() for p in paths)).hexdigest()
    return {"version": READ_MODEL_VERSION, "state_root": str(reader.state_dir.resolve()),
            "policy": reader.policy_fingerprint, "rules": rules,
            "modules": json.loads(_json([asdict(m) for m in modules]))}


class ReadModelStore:
    """One atomic, authenticated image per role; old generations are replaced."""
    def __init__(self, state_dir, *, policy, secret=None):
        self.state_dir = Path(state_dir)
        secret = os.environ.get("PORTAL_SECRET_KEY", "") if secret is None else secret
        self.key = hmac.new(secret.encode(), _PURPOSE, hashlib.sha256).digest() if secret else None
        self.name = hashlib.sha256(policy.encode()).hexdigest() + ".bin"

    @contextmanager
    def directory(self, *, create=False):
        handles = []
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.state_dir.resolve(strict=True), flags)
            handles.append(fd)
            for part in ("ai_report_read_model", "v2"):
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                fd = os.open(part, flags, dir_fd=fd)
                handles.append(fd)
                info = os.fstat(fd)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise OSError("report cache directory is not private")
            yield fd
        finally:
            for fd in reversed(handles):
                os.close(fd)

    def load(self, binding, metrics):
        if self.key is None or not hasattr(sqlite3.Connection, "deserialize"):
            return None
        started = time.perf_counter()
        try:
            with self.directory() as directory:
                fd = os.open(self.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory)
                with os.fdopen(fd, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                            or info.st_nlink > 1 or stat.S_IMODE(info.st_mode) & 0o077
                            or not 64 <= info.st_size <= MAX_IMAGE_BYTES):
                        return None
                    raw = handle.read(MAX_IMAGE_BYTES + 1)
            if len(raw) != info.st_size or not raw.startswith(_MAGIC):
                return None
            signed = memoryview(raw)[:-32]
            if not hmac.compare_digest(hmac.new(self.key, signed, hashlib.sha256).digest(), raw[-32:]):
                return None
            offset = len(_MAGIC)
            size = int.from_bytes(raw[offset:offset + 8], "big")
            if not 1 <= size <= 65536:
                return None
            start = offset + 8
            if json.loads(raw[start:start + size]) != binding:
                return None
            metrics["artifact_bytes"] = len(raw)
            metrics["authentication_seconds"] = time.perf_counter() - started
            started = time.perf_counter()
            connection = sqlite3.connect(":memory:")
            try:
                connection.deserialize(raw[start + size:-32])
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA trusted_schema=OFF")
                connection.execute("SELECT module_key,rid,child_table,digest,byte_count,projection FROM details LIMIT 0")
                dictionaries = connection.execute("SELECT module_key, dictionary FROM dictionaries LIMIT 3").fetchall()
                if (len(dictionaries) > len(TABLES) or any(
                        not isinstance(module_key, str) or not isinstance(dictionary, bytes)
                        or not 1 <= len(dictionary) <= MAX_DICTIONARY_BYTES
                        for module_key, dictionary in dictionaries)):
                    raise ValueError("invalid_report_dictionary")
            except Exception:
                connection.close()
                raise
            metrics["deserialize_seconds"] = time.perf_counter() - started
            return connection
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return None

    def publish(self, binding, image, *, before_publish):
        if self.key is None:
            raise ValueError("explicit_signing_key_required")
        header = _json(binding)
        if len(_MAGIC) + 8 + len(header) + len(image) + 32 > MAX_IMAGE_BYTES:
            raise ValueError("report_read_model_too_large")
        unsigned = _MAGIC + len(header).to_bytes(8, "big") + header + image
        signature = hmac.new(self.key, unsigned, hashlib.sha256).digest()
        with self.directory(create=True) as directory:
            temporary = f".{self.name}.{uuid.uuid4().hex}.tmp"
            try:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=directory)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(unsigned)
                    handle.write(signature)
                    handle.flush()
                    os.fsync(handle.fileno())
                before_publish()
                os.replace(temporary, self.name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
        return len(unsigned) + 32


def _same_sources(reader, binding):
    if _binding(reader, _modules(reader)) != binding:
        raise ActiveCatalogReadError("分析索引读取期间镜像已更新，请重新查询。")


def build_report_read_model(state_dir, *, administrator=False, secret=None, reader=None):
    """Explicit prewarming with the same lease used by scheduled maintenance."""
    from .read_model_maintenance import build_report_read_model_exclusive
    return build_report_read_model_exclusive(state_dir, administrator=administrator, secret=secret, reader=reader)


def _build_report_read_model(state_dir, *, administrator=False, secret=None, reader=None, deadline=None):
    """Private builder; caller must hold the cross-process maintenance lease."""
    def check_budget():
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("report_read_model_build_timeout")
    check_budget()
    from .access import AuthorizedCatalogReader
    if not hasattr(sqlite3.Connection, "serialize") or not hasattr(sqlite3.Connection, "deserialize"):
        raise ValueError("report_read_model_runtime_unsupported")
    started = time.perf_counter()
    raw_reader = reader if reader is not None else ActiveCatalogReader(state_dir)
    authorized = AuthorizedCatalogReader(state_dir, administrator=administrator, reader=raw_reader)
    modules = _modules(authorized)
    binding = _binding(authorized, modules)
    store = ReadModelStore(state_dir, policy=authorized.policy_fingerprint, secret=secret)
    if store.key is None:
        raise ValueError("explicit_signing_key_required")
    metrics = {"documents": 0, "rows": 0, "source_bytes": 0, "projection_bytes": 0, "compressed_projection_bytes": 0, "dictionary_bytes": 0,
               "source_read_seconds": 0.0, "validation_seconds": 0.0, "compression_seconds": 0.0}
    with closing(sqlite3.connect(":memory:")) as db, raw_reader.detail_snapshot() as raw_snapshot:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        max_pages = (MAX_IMAGE_BYTES - 65536 - len(_MAGIC) - 40) // page_size
        if max_pages < 3:
            raise ValueError("report_read_model_too_large")
        db.execute(f"PRAGMA max_page_count={max_pages}")
        # Ordinary rowid leaves have a larger inline-payload threshold than
        # WITHOUT ROWID index pages. The latter spills our ~1-2 KiB compressed
        # documents into mostly empty 4 KiB overflow pages. Keep the exact
        # non-null composite business identity as a separate unique primary key.
        db.execute("CREATE TABLE details(module_key TEXT NOT NULL,rid TEXT NOT NULL,child_table TEXT NOT NULL,digest TEXT NOT NULL,byte_count INTEGER NOT NULL,projection BLOB NOT NULL,evidence TEXT NOT NULL,PRIMARY KEY(module_key,rid,child_table))")
        # Headers are kept as complete audit evidence. Runtime header reads still
        # use the current canonical reader, never this cached copy.
        db.execute("CREATE TABLE headers(module_key TEXT PRIMARY KEY,payload BLOB NOT NULL,evidence TEXT NOT NULL)")
        db.execute("CREATE TABLE dictionaries(module_key TEXT PRIMARY KEY,dictionary BLOB NOT NULL)")
        then = time.perf_counter()
        raw_snapshot.prepare_detail_verification(modules)
        metrics["receipt_prefetch_seconds"] = time.perf_counter() - then
        source = AuthorizedCatalogReader(state_dir, administrator=administrator, reader=raw_snapshot)
        for module in modules:
            headers = deduplicate_headers(source.iter_active_rows(table_name=module.table_name, module_name=module.module_name))
            if headers.missing_identity_count:
                raise ActiveCatalogReadError("分析索引主记录缺少可核验身份。")
            db.execute("INSERT INTO headers VALUES(?,?,?)", (module.module_key, zlib.compress(_json(headers), 1), _json(_evidence(headers)).decode()))
            child = TABLES[module.table_name]
            dictionary = None
            for header in headers:
                check_budget()
                rid = next((str(header.get(f)).strip() for f in RID_FIELDS if header.get(f)), "")
                then = time.perf_counter()
                wrapped = source.read_active_detail_projection(module, rid, child)
                metrics["source_read_seconds"] += time.perf_counter() - then
                then = time.perf_counter()
                rows = validate_detail_table(wrapped, module, rid, child)
                metrics["validation_seconds"] += time.perf_counter() - then
                then = time.perf_counter()
                projection = _json(wrapped)
                if len(projection) > MAX_DOCUMENT_BYTES:
                    raise ValueError("report_read_model_document_too_large")
                if dictionary is None:
                    # Q8 field names repeat across documents. A bounded sample
                    # from the first complete projection provides a per-module
                    # dictionary without discarding any payload or evidence.
                    dictionary = projection[-MAX_DICTIONARY_BYTES:]
                    db.execute("INSERT INTO dictionaries VALUES(?,?)", (module.module_key, dictionary))
                    metrics["dictionary_bytes"] += len(dictionary)
                encoder = zlib.compressobj(1, zdict=dictionary)
                compressed = encoder.compress(projection) + encoder.flush()
                db.execute("INSERT INTO details VALUES(?,?,?,?,?,?,?)", (module.module_key, rid, child, wrapped["detail_digest"], wrapped["detail_bytes"], compressed, _json(_evidence(rows)).decode()))
                metrics["compression_seconds"] += time.perf_counter() - then
                metrics["documents"] += 1
                metrics["rows"] += len(rows)
                metrics["source_bytes"] += wrapped["detail_bytes"]
                metrics["projection_bytes"] += len(projection)
                metrics["compressed_projection_bytes"] += len(compressed)
        check_budget()
        _same_sources(authorized, binding)
        db.commit()
        then = time.perf_counter()
        image = db.serialize()
        def validate_publication():
            check_budget()
            _same_sources(authorized, binding)
        metrics["artifact_bytes"] = store.publish(binding, image, before_publish=validate_publication)
        metrics["publication_seconds"] = time.perf_counter() - then
    metrics["build_seconds"] = time.perf_counter() - started
    metrics["format_version"] = READ_MODEL_VERSION
    metrics["policy"] = authorized.policy_fingerprint
    metrics["generations"] = {m.table_name: m.generation_id for m in modules}
    return metrics


def _evidence(rows):
    return {name: getattr(rows, name) for name in ("source_warnings", "collapsed_count", "unverified_parent_count", "missing_identity_count")}


class _ReportSnapshot:
    def __init__(self, authorized, raw, db, modules, metrics):
        self.authorized, self.raw, self.db = authorized, raw, db
        self.state_dir = authorized.state_dir
        self.administrator = authorized.administrator
        self.policy_fingerprint = authorized.policy_fingerprint
        self.modules = {m.module_key: m for m in modules}
        self.dictionaries = dict(db.execute("SELECT module_key, dictionary FROM dictionaries"))
        self.report_read_model_metrics = metrics

    def catalog(self):
        return self.authorized.catalog()

    def iter_active_rows(self, **kwargs):
        return self.authorized.iter_active_rows(**kwargs)

    def read_active_detail_payload(self, module, rid):
        return self.authorized.read_active_detail_payload(module, rid)

    def read_active_detail_projection(self, module, rid, child_table):
        self.authorized._require(module.table_name, module.module_name)
        self.authorized._require(child_table, child_table)
        metrics = self.report_read_model_metrics
        value = None
        if self.modules.get(module.module_key) == module and TABLES.get(module.table_name) == child_table:
            started = time.perf_counter()
            try:
                row = self.db.execute("SELECT digest,byte_count,projection FROM details WHERE module_key=? AND rid=? AND child_table=?", (module.module_key, rid, child_table)).fetchone()
                dictionary = self.dictionaries.get(module.module_key)
                if row and isinstance(dictionary, bytes) and 1 <= len(dictionary) <= MAX_DICTIONARY_BYTES:
                    digest, count, compressed = row
                    dec = zlib.decompressobj(zdict=dictionary)
                    raw = dec.decompress(compressed, MAX_DOCUMENT_BYTES + 1)
                    if len(raw) <= MAX_DOCUMENT_BYTES and dec.eof and not dec.unused_data:
                        value = json.loads(raw)
                        if (not isinstance(value, dict) or value.get("detail_digest") != digest
                                or value.get("detail_bytes") != count):
                            value = None
            except (sqlite3.Error, ValueError, TypeError, zlib.error):
                value = None
            metrics["projection_decode_seconds"] += time.perf_counter() - started
            if value is not None:
                # Deliberately outside cache-fallback exception handling. An
                # invalid source must stop the query, even with a valid index.
                started = time.perf_counter()
                self.raw.verify_active_detail_content(module, rid, digest=digest, byte_count=count)
                metrics["cas_verification_seconds"] += time.perf_counter() - started
                metrics["indexed_reads"] += 1
                return self.authorized._project(value, module.table_name)
        metrics["fallback_reads"] += 1
        return self.authorized.read_active_detail_projection(module, rid, child_table)


@contextmanager
def report_snapshot(authorized, raw):
    """Batch current receipts even if a newly published generation has no index."""
    metrics = {"mode": "batch_only", "indexed_reads": 0, "fallback_reads": 0,
               "projection_decode_seconds": 0.0, "cas_verification_seconds": 0.0}
    if not (callable(getattr(raw, "prepare_detail_verification", None))
            and callable(getattr(raw, "verify_active_detail_content", None))):
        yield authorized
        return
    try:
        modules = _modules(authorized)
        binding = _binding(authorized, modules)
    except (OSError, ValueError, TypeError, ActiveCatalogReadError):
        yield authorized
        return
    db = ReadModelStore(authorized.state_dir, policy=authorized.policy_fingerprint).load(binding, metrics)
    try:
        started = time.perf_counter()
        raw.prepare_detail_verification(modules)
        metrics["receipt_prefetch_seconds"] = time.perf_counter() - started
        if db is None:
            authorized.report_read_model_metrics = metrics
            yield authorized
        else:
            metrics["mode"] = "indexed"
            yield _ReportSnapshot(authorized, raw, db, modules, metrics)
        _same_sources(authorized, binding)
    finally:
        if db is not None:
            db.close()


def benchmark_report_read_model(state_dir, *, administrator=False, limit=100):
    """Explicit same-source, same-rows comparison; emits only aggregate metrics.

    Each path validates all original content it reads. Header sampling is
    uniform across both modules. No cache build/publication is performed here.
    """
    from .access import AuthorizedCatalogReader
    if not 1 <= limit <= 50000:
        raise ValueError("report_read_model_benchmark_limit_invalid")
    canonical = ActiveCatalogReader(state_dir)
    authorized = AuthorizedCatalogReader(state_dir, administrator=administrator, reader=canonical)
    modules = _modules(authorized)
    binding = _binding(authorized, modules)
    selected = []
    for module in modules:
        rows = deduplicate_headers(authorized.iter_active_rows(table_name=module.table_name, module_name=module.module_name))
        count = min(len(rows), limit)
        for position in range(count):
            row = rows[position * len(rows) // count]
            rid = next((str(row.get(field)).strip() for field in RID_FIELDS if row.get(field)), "")
            selected.append((module, rid, TABLES[module.table_name]))
    proof = []
    result = {"documents": len(selected), "role": authorized.policy_fingerprint}
    started = time.perf_counter()
    with canonical.detail_snapshot() as raw:
        source = AuthorizedCatalogReader(state_dir, administrator=administrator, reader=raw)
        for module, rid, child in selected:
            wrapped = source.read_active_detail_projection(module, rid, child)
            rows = validate_detail_table(wrapped, module, rid, child)
            proof.append(hashlib.sha256(_json([wrapped, _evidence(rows)])).digest())
    result["original_seconds"] = time.perf_counter() - started
    started = time.perf_counter()
    with canonical.detail_snapshot() as raw:
        then = time.perf_counter()
        raw.prepare_detail_verification(modules)
        result["batch_prefetch_seconds"] = time.perf_counter() - then
        source = AuthorizedCatalogReader(state_dir, administrator=administrator, reader=raw)
        for (module, rid, child), expected in zip(selected, proof):
            wrapped = source.read_active_detail_projection(module, rid, child)
            rows = validate_detail_table(wrapped, module, rid, child)
            if hashlib.sha256(_json([wrapped, _evidence(rows)])).digest() != expected:
                raise ActiveCatalogReadError("批量回执读取与完整来源结果不一致。")
    result["batch_only_seconds"] = time.perf_counter() - started
    started = time.perf_counter()
    with authorized.detail_snapshot() as view:
        if getattr(view, "report_read_model_metrics", {}).get("mode") != "indexed":
            raise ValueError("report_read_model_not_ready")
        for (module, rid, child), expected in zip(selected, proof):
            wrapped = view.read_active_detail_projection(module, rid, child)
            rows = validate_detail_table(wrapped, module, rid, child)
            if hashlib.sha256(_json([wrapped, _evidence(rows)])).digest() != expected:
                raise ActiveCatalogReadError("分析索引与完整来源读取结果不一致。")
        result["index_metrics"] = dict(view.report_read_model_metrics)
    result["indexed_seconds"] = time.perf_counter() - started
    _same_sources(authorized, binding)
    result["equal"] = True
    return result
