"""Bounded, read-only access to the published Changxiang streaming catalog.

The streaming importer owns ``streaming/source_rows.sqlite3`` and atomically
publishes one active generation per exact ``table::module`` identity.  Browser
readers must not open that database through the writer store: doing so can
create directories, initialise schema, change WAL state, or accidentally turn
an unavailable current generation into a legacy JSON fallback.

This module therefore has three deliberately narrow responsibilities:

* inspect the active catalog through a SQLite ``mode=ro`` connection;
* materialise only one bounded page or a bounded complete module;
* replace every matching legacy module with current-generation data (or an
  explicit current-generation incomplete state).

An existing but unreadable catalog always raises ``ActiveCatalogReadError``.
Callers must fail closed and must never reuse the older ``data_snapshot.json``
rows for an identity which has an active generation.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import sqlite3
import stat
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from .detail_projection_cache import DetailProjectionCache, project_detail_document


MAX_CATALOG_MODULES = 4096
MAX_PAGE_ROWS = 1000
MAX_ACTIVE_DETAIL_BYTES = 32 * 1024 * 1024
DEFAULT_COMPLETE_MODULE_LIMIT = 5000
DEFAULT_TOTAL_ROW_BUDGET = 20_000


class ActiveCatalogReadError(RuntimeError):
    """Raised when a present current-generation catalog cannot be trusted."""


class ActiveCatalogQueryError(ValueError):
    """Raised when a browser query is outside the read-only catalog contract."""


@dataclass(frozen=True, slots=True)
class ActiveModule:
    module_key: str
    generation_id: str
    table_name: str
    module_name: str
    row_count: int
    fields: tuple[str, ...]
    activated_at: float

    @property
    def identity(self) -> tuple[str, str]:
        return self.table_name, self.module_name


@dataclass(frozen=True, slots=True)
class ActiveCatalogMergeResult:
    modules: tuple[dict[str, object], ...]
    catalog_present: bool
    active_module_count: int
    materialized_row_count: int
    incomplete_active_module_count: int
    legacy_fallback_module_count: int

    def summary(self) -> dict[str, object]:
        return {
            "catalog_present": self.catalog_present,
            "active_module_count": self.active_module_count,
            "materialized_row_count": self.materialized_row_count,
            "incomplete_active_module_count": self.incomplete_active_module_count,
            "legacy_fallback_module_count": self.legacy_fallback_module_count,
            "authority": (
                "active_streaming_generation"
                if self.active_module_count
                else "legacy_partial_fallback"
            ),
        }


def _text(value: object) -> str:
    return str(value or "").strip()


def _module_identity(module: Mapping[str, object]) -> tuple[str, str]:
    table_name = _text(module.get("table_name") or module.get("table"))
    module_name = _text(module.get("module_name") or module.get("module")) or table_name
    return table_name, module_name


def _legacy_fallback_module(module: Mapping[str, object]) -> dict[str, object]:
    prepared = dict(module)
    prepared.update(
        {
            "data_authority": "legacy_partial_fallback",
            "partial_fallback": True,
            "active_generation_present": False,
        }
    )
    return prepared


class ActiveCatalogReader:
    """Read the importer-owned active catalog without creating or mutating it."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir)
        self.db_path = self.state_dir / "streaming" / "source_rows.sqlite3"
        self._projection_cache = DetailProjectionCache(self.state_dir)

    @property
    def present(self) -> bool:
        return self.db_path.is_file()

    def _connect(self) -> sqlite3.Connection:
        if not self.present:
            raise ActiveCatalogReadError("活动全历史目录不存在。")
        uri = f"file:{quote(str(self.db_path.resolve()), safe='/')}?mode=ro"
        try:
            connection = sqlite3.connect(
                uri,
                uri=True,
                timeout=5.0,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            return connection
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError("活动全历史目录无法只读打开。") from exc

    @staticmethod
    def _parse_fields(value: object) -> tuple[str, ...]:
        try:
            raw_fields = json.loads(str(value or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ActiveCatalogReadError("活动模块字段目录损坏。") from exc
        if not isinstance(raw_fields, list):
            raise ActiveCatalogReadError("活动模块字段目录不是数组。")
        fields: list[str] = []
        for raw_field in raw_fields:
            field = _text(raw_field)
            if field and field not in fields:
                fields.append(field)
        return tuple(fields)

    def catalog(self) -> tuple[ActiveModule, ...]:
        if not self.present:
            return ()
        try:
            with closing(self._connect()) as connection:
                rows = connection.execute(
                    """
                    SELECT
                        active.module_key,
                        active.generation_id,
                        active.table_name,
                        active.module_name,
                        active.row_count,
                        active.activated_at,
                        generation.fields_json,
                        generation.status AS generation_status
                    FROM active_modules AS active
                    JOIN module_generations AS generation
                      ON generation.generation_id = active.generation_id
                    ORDER BY active.table_name, active.module_name
                    LIMIT ?
                    """,
                    (MAX_CATALOG_MODULES + 1,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError("活动全历史目录读取失败。") from exc
        if len(rows) > MAX_CATALOG_MODULES:
            raise ActiveCatalogReadError("活动模块数量超过安全上限。")

        output: list[ActiveModule] = []
        identities: set[tuple[str, str]] = set()
        for row in rows:
            if _text(row["generation_status"]).lower() != "complete":
                raise ActiveCatalogReadError("活动模块指向未完成 generation。")
            table_name = _text(row["table_name"])
            module_name = _text(row["module_name"])
            generation_id = _text(row["generation_id"])
            module_key = _text(row["module_key"])
            if not table_name or not module_name or not generation_id or not module_key:
                raise ActiveCatalogReadError("活动模块身份字段缺失。")
            identity = (table_name, module_name)
            if identity in identities:
                raise ActiveCatalogReadError("活动模块精确身份重复。")
            identities.add(identity)
            try:
                row_count = int(row["row_count"])
                activated_at = float(row["activated_at"])
            except (TypeError, ValueError, OverflowError) as exc:
                raise ActiveCatalogReadError("活动模块计数或发布时间无效。") from exc
            if row_count < 0:
                raise ActiveCatalogReadError("活动模块计数无效。")
            output.append(
                ActiveModule(
                    module_key=module_key,
                    generation_id=generation_id,
                    table_name=table_name,
                    module_name=module_name,
                    row_count=row_count,
                    fields=self._parse_fields(row["fields_json"]),
                    activated_at=activated_at,
                )
            )
        return tuple(output)

    def active_module(
        self,
        table_name: str,
        module_name: str,
    ) -> ActiveModule | None:
        """Return one exact published module after validating the catalog."""

        table = _text(table_name)
        module = _text(module_name)
        if not table or not module:
            raise ActiveCatalogQueryError(
                "活动模块查询必须提供精确 table_name 和 module_name。"
            )
        return next(
            (
                active
                for active in self.catalog()
                if active.identity == (table, module)
            ),
            None,
        )

    def has_active_table(self, table_name: str) -> bool:
        """Return whether any current generation exists for one physical table.

        A missing database returns ``False``.  A present but malformed database
        raises ``ActiveCatalogReadError``; callers must not interpret damage as
        permission to reopen the legacy snapshot.
        """

        table = _text(table_name)
        if not table:
            raise ActiveCatalogQueryError("活动表查询缺少 table_name。")
        return any(active.table_name == table for active in self.catalog())

    def _retired_identity_rows(
        self,
        *,
        table_name: str = "",
        module_name: str = "",
    ) -> tuple[dict[str, object], ...]:
        """Read bounded durable retirement tombstones without opening a writer.

        Schema versions before v7 did not have the tombstone table.  Treat that
        absence as an empty history; a present but unreadable table remains a
        fail-closed catalog error.
        """

        if not self.present:
            return ()
        clauses: list[str] = []
        parameters: list[object] = []
        if table_name:
            clauses.append("table_name = ?")
            parameters.append(table_name)
        if module_name:
            clauses.append("module_name = ?")
            parameters.append(module_name)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with closing(self._connect()) as connection:
                exists = connection.execute(
                    """
                    SELECT 1
                    FROM sqlite_master
                    WHERE type = 'table'
                      AND name = 'retired_module_identities'
                    """
                ).fetchone()
                if exists is None:
                    return ()
                rows = connection.execute(
                    f"""
                    SELECT module_key, table_name, module_name,
                           retired_at, run_id
                    FROM retired_module_identities
                    {where}
                    ORDER BY table_name, module_name
                    LIMIT ?
                    """,
                    (*parameters, MAX_CATALOG_MODULES + 1),
                ).fetchall()
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError(
                "活动全历史退役目录读取失败。"
            ) from exc
        if len(rows) > MAX_CATALOG_MODULES:
            raise ActiveCatalogReadError("活动模块退役目录超过安全上限。")
        output: list[dict[str, object]] = []
        identities: set[tuple[str, str]] = set()
        for row in rows:
            table = _text(row["table_name"])
            module = _text(row["module_name"])
            module_key = _text(row["module_key"])
            run_id = _text(row["run_id"])
            try:
                retired_at = float(row["retired_at"])
            except (TypeError, ValueError, OverflowError) as exc:
                raise ActiveCatalogReadError(
                    "活动模块退役时间无效。"
                ) from exc
            if not table or not module or not module_key or not run_id:
                raise ActiveCatalogReadError("活动模块退役身份字段缺失。")
            identity = (table, module)
            if identity in identities:
                raise ActiveCatalogReadError("活动模块退役身份重复。")
            identities.add(identity)
            output.append(
                {
                    "module_key": module_key,
                    "table_name": table,
                    "module_name": module,
                    "retired_at": retired_at,
                    "run_id": run_id,
                }
            )
        return tuple(output)

    def retired_module_identity(
        self,
        table_name: str,
        module_name: str,
    ) -> dict[str, object] | None:
        """Return one exact durable tombstone through the read-only catalog."""

        table = _text(table_name)
        module = _text(module_name)
        if not table or not module:
            raise ActiveCatalogQueryError(
                "退役模块查询必须提供精确 table_name 和 module_name。"
            )
        rows = self._retired_identity_rows(
            table_name=table,
            module_name=module,
        )
        if len(rows) > 1:
            raise ActiveCatalogReadError("活动模块精确退役身份重复。")
        return dict(rows[0]) if rows else None

    def retired_modules_named(
        self,
        module_name: str,
    ) -> tuple[dict[str, object], ...]:
        """Return bounded tombstones sharing one display module name."""

        module = _text(module_name)
        if not module:
            raise ActiveCatalogQueryError("退役模块查询缺少 module_name。")
        return self._retired_identity_rows(module_name=module)

    def retired_identities(self) -> tuple[dict[str, object], ...]:
        """Return the complete bounded durable retirement directory."""

        return self._retired_identity_rows()

    def legacy_fallback_forbidden(
        self,
        table_name: str,
        module_name: str,
    ) -> bool:
        """Return whether current state owns an identity's read authority.

        Exact publication, a renamed sibling on the same physical table, and
        an exact durable retirement all prohibit reopening the older
        ``data_snapshot.json`` representation.
        """

        table = _text(table_name)
        module = _text(module_name)
        if not table or not module:
            raise ActiveCatalogQueryError(
                "旧快照回退判定必须提供精确 table_name 和 module_name。"
            )
        catalog = self.catalog()
        if any(active.table_name == table for active in catalog):
            return True
        return self.retired_module_identity(table, module) is not None

    def read_active_detail_payload(
        self,
        module: ActiveModule,
        rid: str,
    ) -> dict[str, object] | None:
        """Read one generation-bound detail through a strictly read-only path."""

        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            return self._read_detail_payload(module, rid, connection=connection)

    def read_active_detail_projection(self, module: ActiveModule, rid: str, child_table: str):
        """Read the validated source's parent/child rows without display schemas.

        The disposable signed cache can skip full JSON decoding, but never the
        current receipt or complete CAS file verification.
        """
        self._validate_projection_child(child_table)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            return self._read_detail_payload(module, rid, connection=connection,
                                             projection_child=child_table)

    @staticmethod
    def _validate_projection_child(child_table):
        if not isinstance(child_table, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", child_table):
            raise ActiveCatalogQueryError("活动详情子表名称无效。")

    @contextmanager
    def detail_snapshot(self):
        """Reuse one read-only snapshot for a bounded multi-document report.

        Each module's full row count is verified once inside the same SQLite
        snapshot. Every detail still checks its receipt, digest and identity.
        """
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            yield _DetailSnapshot(self, connection)

    def _read_detail_payload(self, module, rid, *, connection, verify_module=True, projection_child=None,
                             expected_content=None, prefetched_details=None):
        record_id = str(rid if rid is not None else "")
        if (
            not record_id
            or len(record_id) > 1000
            or any(ord(char) < 32 for char in record_id)
        ):
            raise ActiveCatalogQueryError("活动详情 RID 无效。")
        receipt_key = f"@q8-detail:{module.generation_id}:{record_id}"
        try:
            if verify_module:
                self._verify_active_in_connection(connection, module)
            detail = (prefetched_details.get(record_id) if prefetched_details is not None else connection.execute(
                """
                SELECT objects.digest, objects.byte_count,
                       objects.relative_path,
                       receipts.fingerprint AS receipt_digest,
                       receipts.byte_count AS receipt_bytes
                FROM module_generations AS generation
                LEFT JOIN generation_details AS details
                  ON details.generation_id = generation.generation_id
                 AND details.rid = ?
                LEFT JOIN detail_objects AS objects
                  ON objects.digest = details.digest
                LEFT JOIN transfer_receipts AS receipts
                  ON receipts.run_id = generation.run_id
                 AND receipts.phase = 'details'
                 AND receipts.item_key = ?
                WHERE generation.generation_id = ?
                  AND generation.status = 'complete'
                """,
                (record_id, receipt_key, module.generation_id),
            ).fetchone())
            if verify_module:
                self._verify_active_in_connection(connection, module)
        except ActiveCatalogReadError:
            raise
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError(
                "活动详情目录读取失败。"
            ) from exc
        if detail is None or detail["digest"] is None:
            return None
        try:
            byte_count = int(detail["byte_count"])
            receipt_bytes = int(detail["receipt_bytes"])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ActiveCatalogReadError("活动详情回执大小无效。") from exc
        digest = _text(detail["digest"]).lower()
        if (
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or _text(detail["receipt_digest"]).lower() != digest
            or receipt_bytes != byte_count
            or not 1 <= byte_count <= MAX_ACTIVE_DETAIL_BYTES
        ):
            raise ActiveCatalogReadError(
                "活动详情对象与发布批次回执不一致。"
            )
        relative_path = Path(str(detail["relative_path"] or ""))
        if (
            relative_path.is_absolute()
            or not relative_path.parts
            or "." in relative_path.parts
            or ".." in relative_path.parts
        ):
            raise ActiveCatalogReadError("活动详情对象路径无效。")
        root = self.state_dir.resolve()
        target = root / relative_path
        try:
            if target.is_symlink():
                raise ActiveCatalogReadError("活动详情对象不能是符号链接。")
            resolved_target = target.resolve(strict=True)
            resolved_target.relative_to(root)
            descriptor = os.open(
                resolved_target,
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            with os.fdopen(descriptor, "rb") as handle:
                metadata = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_size != byte_count
                ):
                    raise ActiveCatalogReadError(
                        "活动详情文件大小或类型无效。"
                    )
                raw = handle.read(MAX_ACTIVE_DETAIL_BYTES + 1)
        except ActiveCatalogReadError:
            raise
        except (OSError, ValueError) as exc:
            raise ActiveCatalogReadError("活动详情文件无法安全读取。") from exc
        if len(raw) != byte_count or hashlib.sha256(raw).hexdigest() != digest:
            raise ActiveCatalogReadError(
                "活动详情文件与当前发布回执摘要不一致。"
            )
        if expected_content is not None:
            # Revalidate bytes previously decoded and identity-checked by the
            # caller. Never use mtime or receipt-only checks as content proof.
            if (digest, byte_count) != expected_content:
                raise ActiveCatalogReadError("活动详情内容已改变，原有解析结果已失效。")
            return {"detail_digest": digest, "detail_bytes": byte_count}
        binding = None
        document = None
        if projection_child is not None:
            binding = self._projection_cache.binding(
                root=root, digest=digest, byte_count=byte_count, table_name=module.table_name,
                module_name=module.module_name, rid=record_id, child_table=projection_child,
            )
            document = self._projection_cache.load(binding)
        cached = document is not None
        if not cached:
            document = self._decode_detail_document(raw)
        if (
            not isinstance(document, dict)
            or document.get("module_name") != module.module_name
            or document.get("rid") != record_id
            or document.get("complete") is not True
            or document.get("query_errors")
        ):
            raise ActiveCatalogReadError(
                "活动详情身份或完整性与当前模块不一致。"
            )
        if projection_child is not None and not cached:
            document = project_detail_document(document, module.table_name, projection_child)
            self._projection_cache.store(binding, document)
        return {
            "detail_payload": dict(document),
            "detail_digest": digest,
            "detail_bytes": byte_count,
            "detail_relative_path": str(resolved_target.relative_to(root)),
        }

    @staticmethod
    def _decode_detail_document(raw):
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ActiveCatalogReadError("活动详情文件内容损坏。") from exc

    @staticmethod
    def _verify_active_in_connection(
        connection: sqlite3.Connection,
        module: ActiveModule,
    ) -> None:
        active = connection.execute(
            """
            SELECT active.generation_id, active.row_count,
                   generation.status AS generation_status
            FROM active_modules AS active
            JOIN module_generations AS generation
              ON generation.generation_id = active.generation_id
            WHERE active.module_key = ?
            """,
            (module.module_key,),
        ).fetchone()
        if active is None:
            raise ActiveCatalogReadError(
                "活动模块在读取期间被移除，请刷新后重试。"
            )
        try:
            active_count = int(active["row_count"])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ActiveCatalogReadError("活动模块发布计数无效。") from exc
        if (
            _text(active["generation_id"]) != module.generation_id
            or active_count != module.row_count
            or _text(active["generation_status"]).lower() != "complete"
        ):
            raise ActiveCatalogReadError(
                "活动模块在读取期间已切换 generation，请刷新后重试。"
            )
        actual_count = int(
            connection.execute(
                """
                SELECT COUNT(*)
                FROM generation_rows
                WHERE generation_id = ?
                """,
                (module.generation_id,),
            ).fetchone()[0]
        )
        if actual_count != module.row_count:
            raise ActiveCatalogReadError("活动模块行目录与发布计数不一致。")

    @staticmethod
    def _decode_rows(
        raw_rows: Iterable[sqlite3.Row],
    ) -> list[dict[str, object]]:
        output: list[dict[str, object]] = []
        for raw_row in raw_rows:
            try:
                payload = json.loads(str(raw_row["payload_json"]))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ActiveCatalogReadError(
                    "活动模块包含损坏的行对象。"
                ) from exc
            if not isinstance(payload, dict):
                raise ActiveCatalogReadError(
                    "活动模块行对象不是 JSON object。"
                )
            output.append(dict(payload))
        return output

    def _read_rows(
        self,
        module: ActiveModule,
        *,
        limit: int,
    ) -> list[dict[str, object]]:
        if limit < 0 or limit > MAX_PAGE_ROWS * 20:
            raise ValueError("active row limit is outside the bounded reader contract")
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN")
                self._verify_active_in_connection(connection, module)
                raw_rows = connection.execute(
                    """
                    SELECT objects.payload_json
                    FROM generation_rows AS rows
                    JOIN row_objects AS objects
                      ON objects.row_digest = rows.row_digest
                    WHERE rows.generation_id = ?
                    ORDER BY rows.source_order
                    LIMIT ?
                    """,
                    (module.generation_id, limit),
                ).fetchall()
        except ActiveCatalogReadError:
            raise
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError("活动模块当前 generation 读取失败。") from exc

        return self._decode_rows(raw_rows)

    def iter_active_rows(
        self,
        *,
        table_name: str,
        module_name: str,
        fetch_size: int = MAX_PAGE_ROWS,
    ) -> Iterator[dict[str, object]]:
        """Iterate one exact generation through a pinned read transaction."""

        size = int(fetch_size)
        if not 1 <= size <= MAX_PAGE_ROWS:
            raise ActiveCatalogQueryError(
                "活动模块迭代批次必须在 1 到 1000 之间。"
            )
        module = self.active_module(table_name, module_name)
        if module is None:
            return
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN")
                self._verify_active_in_connection(connection, module)
                cursor = connection.execute(
                    """
                    SELECT objects.payload_json
                    FROM generation_rows AS rows
                    JOIN row_objects AS objects
                      ON objects.row_digest = rows.row_digest
                    WHERE rows.generation_id = ?
                    ORDER BY rows.source_order
                    """,
                    (module.generation_id,),
                )
                yielded = 0
                while True:
                    raw_rows = cursor.fetchmany(size)
                    if not raw_rows:
                        break
                    decoded = self._decode_rows(raw_rows)
                    yielded += len(decoded)
                    yield from decoded
                if yielded != module.row_count:
                    raise ActiveCatalogReadError(
                        "活动模块迭代行数与发布计数不一致。"
                    )
        except ActiveCatalogReadError:
            raise
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError(
                "活动模块当前 generation 迭代失败。"
            ) from exc

    def find_active_rows(
        self,
        *,
        table_name: str,
        identity_fields: Sequence[str],
        identity_value: str,
        limit: int = 32,
    ) -> list[dict[str, object]]:
        """Find bounded exact identity matches in current active generations."""

        table = _text(table_name)
        value = _text(identity_value)
        fields = tuple(
            dict.fromkeys(
                _text(field)
                for field in identity_fields
                if _text(field)
            )
        )
        bounded_limit = int(limit)
        if not table or not value:
            raise ActiveCatalogQueryError(
                "活动记录查询缺少 table_name 或 identity_value。"
            )
        if (
            not fields
            or len(fields) > 64
            or any(
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", field)
                or field.startswith("__")
                for field in fields
            )
        ):
            raise ActiveCatalogQueryError("活动记录身份字段无效。")
        if not 1 <= bounded_limit <= 256:
            raise ActiveCatalogQueryError("活动记录查询上限无效。")

        modules = tuple(
            active
            for active in self.catalog()
            if active.table_name == table
        )
        if not modules:
            return []
        generation_ids = {module.generation_id for module in modules}
        clauses: list[str] = []
        parameters: list[object] = [table]
        for field in fields:
            clauses.append(
                "COALESCE(CAST(json_extract(objects.payload_json, ?) AS TEXT), '') = ?"
            )
            parameters.extend(
                ('$."' + field.replace('"', '\\"') + '"', value)
            )
        parameters.append(bounded_limit)
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN")
                for module in modules:
                    self._verify_active_in_connection(connection, module)
                raw_rows = connection.execute(
                    f"""
                    SELECT active.module_name, active.generation_id,
                           objects.payload_json
                    FROM active_modules AS active
                    JOIN module_generations AS generation
                      ON generation.generation_id = active.generation_id
                    JOIN generation_rows AS rows
                      ON rows.generation_id = active.generation_id
                    JOIN row_objects AS objects
                      ON objects.row_digest = rows.row_digest
                    WHERE active.table_name = ?
                      AND generation.status = 'complete'
                      AND ({" OR ".join(clauses)})
                    ORDER BY active.activated_at DESC, rows.source_order
                    LIMIT ?
                    """,
                    tuple(parameters),
                ).fetchall()
        except ActiveCatalogReadError:
            raise
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError(
                "活动记录精确身份查询失败。"
            ) from exc

        output: list[dict[str, object]] = []
        seen: set[tuple[str, str]] = set()
        for raw_row in raw_rows:
            generation_id = _text(raw_row["generation_id"])
            if generation_id not in generation_ids:
                raise ActiveCatalogReadError(
                    "活动记录查询返回了目录外 generation。"
                )
            decoded = self._decode_rows((raw_row,))[0]
            signature = (
                _text(raw_row["module_name"]),
                json.dumps(decoded, ensure_ascii=False, sort_keys=True),
            )
            if signature in seen:
                continue
            seen.add(signature)
            output.append(
                {
                    "module_name": _text(raw_row["module_name"]),
                    "row": decoded,
                }
            )
        return output

    def read_query(
        self,
        *,
        table_name: str,
        module_name: str,
        page: int,
        page_size: int,
        query: str = "",
        quick_search_fields: Iterable[str] = (),
        filters: Mapping[str, object] | None = None,
        filter_definitions: Iterable[Mapping[str, object]] = (),
        sort_field: str = "",
        sort_direction: str = "asc",
    ) -> dict[str, object] | None:
        """Query one exact active generation without opening the writer store.

        ``None`` means the exact module has no active generation, so a caller
        may use an explicitly labelled legacy partial fallback. ``page_size=0``
        is reserved for the selected-module export/source-full path and never
        materialises unrelated modules.
        """

        page_number = int(page)
        size = int(page_size)
        if page_number < 1 or size < 0 or size > MAX_PAGE_ROWS:
            raise ActiveCatalogQueryError("分页参数无效。")
        if size == 0 and page_number != 1:
            raise ActiveCatalogQueryError(
                "完整结果模式只能请求第一页。"
            )
        module = self.active_module(table_name, module_name)
        if module is None:
            return None
        field_set = set(module.fields)
        normalized_sort = _text(sort_field)
        if normalized_sort.startswith("__"):
            normalized_sort = ""
        direction = _text(sort_direction).lower() or "asc"
        if direction not in {"asc", "desc"}:
            raise ActiveCatalogQueryError("排序方向无效。")
        if normalized_sort and normalized_sort not in field_set:
            raise ActiveCatalogQueryError(
                "排序字段不在已发布模块字段中。"
            )

        definitions: dict[str, dict[str, object]] = {}
        for raw_definition in filter_definitions:
            if not isinstance(raw_definition, Mapping):
                continue
            filter_id = _text(raw_definition.get("id"))
            if not filter_id or filter_id in definitions:
                raise ActiveCatalogQueryError("筛选定义无效或重复。")
            definitions[filter_id] = dict(raw_definition)
        active_filters = dict(filters or {})
        unknown_filters = sorted(set(active_filters) - set(definitions))
        if unknown_filters:
            raise ActiveCatalogQueryError(
                f"筛选字段未在服务端定义：{', '.join(unknown_filters)}。"
            )

        where_sql = ["rows.generation_id = ?"]
        where_parameters: list[object] = [module.generation_id]

        def json_path(field: str) -> str:
            return '$."' + field.replace('"', '\\"') + '"'

        def scalar_expression() -> str:
            return (
                "COALESCE(CAST(json_extract(objects.payload_json, ?) AS TEXT), '')"
            )

        needle = _text(query)
        searchable = [
            _text(field)
            for field in quick_search_fields
            if _text(field) in field_set
            and not _text(field).startswith("__")
        ]
        if needle:
            if not searchable:
                where_sql.append("0 = 1")
            else:
                escaped = (
                    needle.replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                clauses: list[str] = []
                for field in searchable:
                    clauses.append(
                        f"{scalar_expression()} LIKE ? ESCAPE '\\' COLLATE NOCASE"
                    )
                    where_parameters.extend(
                        (json_path(field), f"%{escaped}%")
                    )
                where_sql.append("(" + " OR ".join(clauses) + ")")

        true_values = ("1", "true", "yes", "y", "是", "有")
        false_values = ("0", "false", "no", "n", "否", "无")
        for filter_id, wanted in active_filters.items():
            definition = definitions[filter_id]
            filter_type = _text(definition.get("type")).lower()
            filter_fields = [
                _text(field)
                for field in list(definition.get("fields") or [])
                if _text(field) in field_set
                and not _text(field).startswith("__")
            ]
            single_field = _text(definition.get("field"))
            if (
                single_field
                and single_field in field_set
                and not single_field.startswith("__")
                and single_field not in filter_fields
            ):
                filter_fields.insert(0, single_field)
            if not filter_fields:
                where_sql.append("0 = 1")
                continue
            clauses = []
            for field in filter_fields:
                expression = scalar_expression()
                path = json_path(field)
                if filter_type in {"date_range", "datetime_range"}:
                    if not isinstance(wanted, Mapping):
                        raise ActiveCatalogQueryError(
                            f"筛选 {filter_id} 必须是时间范围。"
                        )
                    lower = _text(wanted.get("from"))
                    upper = _text(wanted.get("to"))
                    if not lower and not upper:
                        raise ActiveCatalogQueryError(
                            f"筛选 {filter_id} 不能为空。"
                        )
                    comparable = (
                        f"SUBSTR({expression}, 1, 10)"
                        if filter_type == "date_range"
                        else expression
                    )
                    if lower and upper:
                        clauses.append(
                            f"({comparable} >= ? AND {comparable} <= ?)"
                        )
                        where_parameters.extend(
                            (path, lower, path, upper)
                        )
                    elif lower:
                        clauses.append(f"{comparable} >= ?")
                        where_parameters.extend((path, lower))
                    else:
                        clauses.append(f"{comparable} <= ?")
                        where_parameters.extend((path, upper))
                    continue
                if filter_type == "boolean":
                    expected = (
                        wanted
                        if isinstance(wanted, bool)
                        else _text(wanted).casefold()
                        in {"1", "true", "yes", "y", "是", "有"}
                    )
                    accepted = true_values if expected else false_values
                    placeholders = ", ".join("?" for _ in accepted)
                    clauses.append(
                        f"LOWER(TRIM({expression})) IN ({placeholders})"
                    )
                    where_parameters.extend((path, *accepted))
                    continue
                text = _text(wanted)
                if filter_type in {"text", "contains"}:
                    escaped = (
                        text.replace("\\", "\\\\")
                        .replace("%", "\\%")
                        .replace("_", "\\_")
                    )
                    clauses.append(
                        f"{expression} LIKE ? ESCAPE '\\' COLLATE NOCASE"
                    )
                    where_parameters.extend((path, f"%{escaped}%"))
                else:
                    clauses.append(
                        f"TRIM({expression}) = ? COLLATE NOCASE"
                    )
                    where_parameters.extend((path, text))
            where_sql.append("(" + " OR ".join(clauses) + ")")

        joined_where = " AND ".join(where_sql)
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN")
                self._verify_active_in_connection(connection, module)
                filtered_total = int(
                    connection.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM generation_rows AS rows
                        JOIN row_objects AS objects
                          ON objects.row_digest = rows.row_digest
                        WHERE {joined_where}
                        """,
                        tuple(where_parameters),
                    ).fetchone()[0]
                )
                total_pages = (
                    1
                    if size == 0
                    else max(1, math.ceil(filtered_total / size))
                )
                if page_number > total_pages:
                    raise ActiveCatalogQueryError(
                        "请求页超出范围。"
                    )
                order_parameters: list[object] = []
                if normalized_sort:
                    path = json_path(normalized_sort)
                    order_sql = (
                        "CASE WHEN "
                        "json_type(objects.payload_json, ?) IS NULL OR "
                        "TRIM(COALESCE(CAST(json_extract(objects.payload_json, ?) AS TEXT), '')) = '' "
                        "THEN 1 ELSE 0 END, "
                        f"json_extract(objects.payload_json, ?) COLLATE NOCASE {direction.upper()}, "
                        "rows.source_order"
                    )
                    order_parameters.extend((path, path, path))
                else:
                    order_sql = (
                        "rows.source_order DESC"
                        if direction == "desc"
                        else "rows.source_order"
                    )
                paging_sql = ""
                paging_parameters: list[object] = []
                if size:
                    paging_sql = "LIMIT ? OFFSET ?"
                    paging_parameters.extend(
                        (size, (page_number - 1) * size)
                    )
                raw_rows = connection.execute(
                    f"""
                    SELECT objects.payload_json
                    FROM generation_rows AS rows
                    JOIN row_objects AS objects
                      ON objects.row_digest = rows.row_digest
                    WHERE {joined_where}
                    ORDER BY {order_sql}
                    {paging_sql}
                    """,
                    tuple(
                        [
                            *where_parameters,
                            *order_parameters,
                            *paging_parameters,
                        ]
                    ),
                ).fetchall()
        except (ActiveCatalogReadError, ActiveCatalogQueryError):
            raise
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError(
                "活动模块当前 generation 查询失败。"
            ) from exc

        rows = self._decode_rows(raw_rows)
        if size == 0 and len(rows) != filtered_total:
            raise ActiveCatalogReadError(
                "活动模块完整查询行数与筛选计数不一致。"
            )
        return {
            "table_name": module.table_name,
            "module_name": module.module_name,
            "scope": "all",
            "scope_complete": True,
            "row_count": module.row_count,
            "filtered_count": filtered_total,
            "page": page_number,
            "page_size": size,
            "total_pages": total_pages,
            "fields": list(module.fields),
            "rows": rows,
            "active_generation_id": module.generation_id,
            "data_authority": "active_streaming_generation",
        }

    @staticmethod
    def _base_module(
        module: ActiveModule,
        rows: Sequence[Mapping[str, object]],
        *,
        materialization_complete: bool,
        reason: str = "",
    ) -> dict[str, object]:
        materialized_rows = [dict(row) for row in rows]
        complete = bool(materialization_complete)
        return {
            "table_name": module.table_name,
            "module_name": module.module_name,
            "logical_key": f"{module.table_name}::{module.module_name}",
            "fields": list(module.fields),
            "rows": materialized_rows,
            "preview_rows": materialized_rows[:5],
            "row_count": len(materialized_rows),
            "records": len(materialized_rows),
            "total_count": module.row_count,
            "source_row_count": module.row_count,
            "source_total_count": module.row_count,
            "scope": "all",
            "source_scope": "all",
            "scope_complete": True,
            "scope_state": "complete",
            "complete": complete,
            "status": "success" if complete else "incomplete",
            "cache_state": "available" if complete else "incomplete",
            "availability": "live" if complete else "partial",
            "replica_state": "specialized",
            "data_available": True,
            "sync_enabled": True,
            "data_authority": "active_streaming_generation",
            "partial_fallback": False,
            "active_generation_present": True,
            "active_generation_id": module.generation_id,
            "active_generation_activated_at": module.activated_at,
            "active_generation_row_count": module.row_count,
            "materialized_row_count": len(materialized_rows),
            "materialization_complete": complete,
            "presentation_scope": (
                "formal_full_source" if complete else "streaming_page"
            ),
            "materialization_reason": reason,
        }

    def read_first_page(
        self,
        module: ActiveModule,
        *,
        page_size: int = MAX_PAGE_ROWS,
    ) -> dict[str, object]:
        size = int(page_size)
        if not 1 <= size <= MAX_PAGE_ROWS:
            raise ValueError("page_size must be between 1 and 1000")
        limit = min(size, module.row_count)
        rows = self._read_rows(module, limit=limit)
        complete = len(rows) == module.row_count
        return self._base_module(
            module,
            rows,
            materialization_complete=complete,
            reason=(
                ""
                if complete
                else "首屏只读取当前 active generation 的有界第一页；后续分页由服务端查询接口读取。"
            ),
        )

    def read_complete_bounded(
        self,
        module: ActiveModule,
        *,
        max_rows: int = DEFAULT_COMPLETE_MODULE_LIMIT,
    ) -> dict[str, object]:
        limit = int(max_rows)
        if limit < 0 or limit > MAX_PAGE_ROWS * 20:
            raise ValueError("max_rows is outside the bounded reader contract")
        if module.row_count > limit:
            return self._base_module(
                module,
                (),
                materialization_complete=False,
                reason=(
                    f"当前 active generation 共 {module.row_count} 行，超过"
                    f"有界只读上限 {limit}；已拒绝用旧 snapshot 补齐。"
                ),
            )
        rows = self._read_rows(module, limit=module.row_count)
        if len(rows) != module.row_count:
            raise ActiveCatalogReadError("活动模块完整读取行数不一致。")
        return self._base_module(
            module,
            rows,
            materialization_complete=True,
        )

    def read_complete_streamed(
        self,
        module: ActiveModule,
        *,
        max_rows: int = 100_000,
        max_bytes: int = 64 * 1024 * 1024,
    ) -> dict[str, object]:
        """Read a dashboard input in chunks, independently of the list page cap.

        A 1,000-row *browser page* is not a limit on the source of a total or
        dashboard.  Keep explicit memory bounds, but never label a truncated
        aggregate input complete or fall back to an older snapshot.
        """
        if not 1 <= max_rows <= 100_000 or not 1 <= max_bytes <= 64 * 1024 * 1024:
            raise ValueError("dashboard read budget is outside the bounded contract")
        if module.row_count > max_rows:
            return self._base_module(
                module, (), materialization_complete=False,
                reason="首页统计数据超过有界读取预算，未计算；不代表没有业务记录。",
            )
        rows: list[dict[str, object]] = []
        byte_count = 0
        for row in self.iter_active_rows(
            table_name=module.table_name, module_name=module.module_name,
            fetch_size=128,
        ):
            byte_count += len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
            if byte_count > max_bytes or len(rows) >= max_rows:
                return self._base_module(
                    module, (), materialization_complete=False,
                    reason="首页统计数据超过有界读取预算，未计算；不代表没有业务记录。",
                )
            rows.append(row)
        if len(rows) != module.row_count or self.active_module(*module.identity) != module:
            raise ActiveCatalogReadError("首页统计读取期间活动数据已变化，请刷新后重试。")
        result = self._base_module(module, rows, materialization_complete=True)
        result["materialized_byte_count"] = byte_count
        return result


def merge_active_catalog_modules(
    state_dir: Path | str,
    legacy_modules: Iterable[Mapping[str, object]],
    *,
    selected_identity: tuple[str, str] | None = None,
    requested_tables: Iterable[str] = (),
    materialize_all_active: bool = False,
    page_size: int = MAX_PAGE_ROWS,
    complete_module_limit: int = DEFAULT_COMPLETE_MODULE_LIMIT,
    total_row_budget: int = DEFAULT_TOTAL_ROW_BUDGET,
    stream_requested_tables: bool = False,
) -> ActiveCatalogMergeResult:
    """Overlay current generations while keeping all reads bounded.

    A physical table becomes current-authoritative as soon as it has any
    published active generation.  Every exact active identity replaces its
    matching legacy module, while legacy sibling identities for that same
    table are retired instead of being reopened from ``data_snapshot.json``.
    This table-level rule matters when an upstream rename/removal leaves an old
    module label in the monolithic snapshot: the stale sibling must not
    reappear merely because its exact ``table::module`` key no longer exists.

    Irrelevant or over-budget active modules become metadata-only
    ``incomplete`` modules; stale JSON must never win merely because the
    current page did not need to materialise that module.
    """

    reader = ActiveCatalogReader(state_dir)
    catalog = reader.catalog()
    active_tables = {module.table_name for module in catalog}
    retired_identities = {
        (
            str(item.get("table_name") or ""),
            str(item.get("module_name") or ""),
        )
        for item in reader.retired_identities()
    }
    selected = (
        (_text(selected_identity[0]), _text(selected_identity[1]))
        if selected_identity is not None
        else None
    )
    tables = {_text(table) for table in requested_tables if _text(table)}
    budget = max(0, int(total_row_budget))
    byte_budget = 64 * 1024 * 1024
    materialized_count = 0
    replacements: dict[tuple[str, str], dict[str, object]] = {}

    for active in catalog:
        is_selected = selected == active.identity
        requested = materialize_all_active or is_selected or active.table_name in tables
        if is_selected:
            replacement = reader.read_first_page(active, page_size=page_size)
        elif stream_requested_tables and active.table_name in tables and active.row_count <= budget:
            replacement = reader.read_complete_streamed(
                active, max_rows=max(1, min(budget, 100_000)),
                max_bytes=max(1, byte_budget),
            )
            byte_budget = max(0, byte_budget - int(replacement.get("materialized_byte_count") or 0))
        elif requested and active.row_count <= complete_module_limit and active.row_count <= budget:
            replacement = reader.read_complete_bounded(
                active,
                max_rows=complete_module_limit,
            )
        elif requested:
            replacement = reader._base_module(
                active,
                (),
                materialization_complete=False,
                reason=(
                    "当前 active generation 超过本视图的有界读取预算；"
                    "已拒绝用旧 snapshot 补齐。"
                ),
            )
        else:
            replacement = reader._base_module(
                active,
                (),
                materialization_complete=False,
                reason="当前视图未请求该 active generation 的业务行。",
            )
        materialized = int(replacement.get("materialized_row_count") or 0)
        materialized_count += materialized
        budget = max(0, budget - materialized)
        replacements[active.identity] = replacement

    if stream_requested_tables and reader.catalog() != catalog:
        raise ActiveCatalogReadError("首页统计读取期间活动目录已变化，请刷新后重试。")

    output: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    fallback_count = 0
    for legacy in legacy_modules:
        if not isinstance(legacy, Mapping):
            continue
        identity = _module_identity(legacy)
        if identity in retired_identities:
            # A formal full-catalog run proved this exact identity absent.
            # The monolithic 5.35 GiB baseline is reuse-only evidence and may
            # never resurrect the retired module in an active browser view.
            seen.add(identity)
            continue
        if identity[0] in active_tables:
            if identity in seen:
                # Once a physical table is current-authoritative, no duplicate
                # or sibling legacy copy from that table may be reintroduced.
                continue
            seen.add(identity)
            replacement = replacements.get(identity)
            if replacement is not None:
                output.append(replacement)
            # No exact replacement means the old module identity was removed
            # or renamed upstream.  Retire it from the active browser view.
            continue
        if identity in seen:
            # Preserve the legacy duplicate so existing identity validators can
            # continue to fail closed; do not silently pick one duplicate.
            output.append(_legacy_fallback_module(legacy))
            fallback_count += 1
            continue
        seen.add(identity)
        replacement = replacements.get(identity)
        if replacement is not None:
            output.append(replacement)
        else:
            output.append(_legacy_fallback_module(legacy))
            fallback_count += 1

    for identity, replacement in replacements.items():
        if identity not in seen:
            output.append(replacement)

    incomplete_count = sum(
        1
        for module in replacements.values()
        if module.get("materialization_complete") is not True
    )
    return ActiveCatalogMergeResult(
        modules=tuple(output),
        catalog_present=reader.present,
        active_module_count=len(catalog),
        materialized_row_count=materialized_count,
        incomplete_active_module_count=incomplete_count,
        legacy_fallback_module_count=fallback_count,
    )


__all__ = [
    "ActiveCatalogMergeResult",
    "ActiveCatalogQueryError",
    "ActiveCatalogReadError",
    "ActiveCatalogReader",
    "ActiveModule",
    "DEFAULT_COMPLETE_MODULE_LIMIT",
    "DEFAULT_TOTAL_ROW_BUDGET",
    "MAX_CATALOG_MODULES",
    "MAX_PAGE_ROWS",
    "merge_active_catalog_modules",
]


class _DetailSnapshot:
    def __init__(self, reader, connection):
        self.reader, self.connection = reader, connection
        self.verified = set()
        self._detail_metadata = {}

    def prepare_detail_verification(self, modules, *, max_details=100000):
        """Pin bounded receipt metadata once; every content read still hashes CAS.

        Only this read transaction owns the map. Never reuse it across snapshots
        or generations, and reject ambiguous joins instead of choosing a row.
        """
        if not 1 <= max_details <= 100000:
            raise ActiveCatalogQueryError("详情回执预取上限无效。")
        modules = tuple(modules)
        if len(modules) > 8:
            raise ActiveCatalogQueryError("详情回执预取模块过多。")
        pending = {}
        remaining = max_details - sum(len(rows) for rows in self._detail_metadata.values())
        if remaining < 0:
            raise ActiveCatalogReadError("详情回执预取超过安全上限。")
        try:
            for module in modules:
                identity = (module.module_key, module.generation_id, module.row_count)
                if identity in self._detail_metadata or identity in pending:
                    continue
                self.reader._verify_active_in_connection(self.connection, module)
                rows = self.connection.execute(
                    """SELECT details.rid, objects.digest, objects.byte_count,
                              objects.relative_path, receipts.fingerprint AS receipt_digest,
                              receipts.byte_count AS receipt_bytes
                       FROM module_generations AS generation
                       JOIN generation_details AS details
                         ON details.generation_id = generation.generation_id
                       LEFT JOIN detail_objects AS objects ON objects.digest = details.digest
                       LEFT JOIN transfer_receipts AS receipts
                         ON receipts.run_id = generation.run_id
                        AND receipts.phase = 'details'
                        AND receipts.item_key = '@q8-detail:' || generation.generation_id || ':' || details.rid
                       WHERE generation.generation_id = ? AND generation.status = 'complete'
                       LIMIT ?""", (module.generation_id, remaining + 1)).fetchall()
                if len(rows) > remaining:
                    raise ActiveCatalogReadError("详情回执预取超过安全上限。")
                metadata = {}
                for row in rows:
                    rid = row["rid"]
                    if not isinstance(rid, str) or not rid or rid in metadata:
                        raise ActiveCatalogReadError("详情回执目录存在重复或无效身份。")
                    metadata[rid] = row
                pending[identity] = metadata
                remaining -= len(rows)
            self._detail_metadata.update(pending)
            self.verified.update(pending)
        except sqlite3.Error as exc:
            raise ActiveCatalogReadError("活动详情回执批量读取失败。") from exc
        return sum(len(rows) for rows in pending.values())

    def _prefetched_kwargs(self, module):
        metadata = self._detail_metadata.get((module.module_key, module.generation_id, module.row_count))
        # Preserve the original call contract for snapshot users that do not
        # opt into batch receipt reads (including wrappers around this reader).
        return {"prefetched_details": metadata} if metadata is not None else {}

    def catalog(self):
        # Deliberately fresh: report completion can detect publication changes.
        return self.reader.catalog()

    def iter_active_rows(self, **kwargs):
        return self.reader.iter_active_rows(**kwargs)

    def read_active_detail_payload(self, module, rid):
        identity = (module.module_key, module.generation_id, module.row_count)
        if identity not in self.verified:
            self.reader._verify_active_in_connection(self.connection, module)
            self.verified.add(identity)
        return self.reader._read_detail_payload(module, rid, connection=self.connection, verify_module=False,
                                                **self._prefetched_kwargs(module))

    def verify_active_detail_content(self, module, rid, *, digest, byte_count):
        """Recheck full CAS bytes against an already identity-validated pin.

        This is not an initial read: no decoded document is returned. The
        caller must discard its prior result if any pin cannot be re-proved.
        """
        identity = (module.module_key, module.generation_id, module.row_count)
        if identity not in self.verified:
            self.reader._verify_active_in_connection(self.connection, module)
            self.verified.add(identity)
        result = self.reader._read_detail_payload(
            module, rid, connection=self.connection, verify_module=False,
            expected_content=(digest, byte_count), **self._prefetched_kwargs(module))
        if result is None:
            raise ActiveCatalogReadError("活动详情已缺失，原有解析结果已失效。")

    def read_active_detail_projection(self, module, rid, child_table):
        self.reader._validate_projection_child(child_table)
        identity = (module.module_key, module.generation_id, module.row_count)
        if identity not in self.verified:
            self.reader._verify_active_in_connection(self.connection, module)
            self.verified.add(identity)
        return self.reader._read_detail_payload(module, rid, connection=self.connection,
                                                verify_module=False, projection_child=child_table,
                                                **self._prefetched_kwargs(module))
