"""Apply the mirror's authenticated read permissions before AI sees any data."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from portal_tools.q8_data.access_policy import is_sensitive_identity
from portal_tools.q8_data.active_catalog import ActiveCatalogReader
from portal_tools.q8_data.permissions import FINANCE_SOURCE_PERMISSIONS, FINANCE_TABLES
from portal_tools.q8_data.permissions import (
    CHANGXIANG_CONFIDENTIAL_MASTER_TABLES,
    _changxiang_confidential_master_field,
    _changxiang_redact_confidential_nested,
)

from .service import ChangxiangAIQueryError


ACCESS_POLICY_VERSION = "mirror-read-access-v1"
_DENIED_SECTION = object()


def access_fingerprint(administrator: bool) -> str:
    return f"{ACCESS_POLICY_VERSION}:{'admin' if administrator is True else 'standard'}"


class AuthorizedCatalogReader:
    """Project the same source data the signed-in account may see in the mirror.

    There is intentionally no generic attribute forwarding: a newly added raw
    reader API must receive an explicit permission check before an AI uses it.
    """

    def __init__(self, state_dir, *, administrator: bool = False, reader=None):
        self.state_dir = Path(state_dir)
        self.administrator = administrator is True
        self.policy_fingerprint = access_fingerprint(self.administrator)
        self._reader = reader if reader is not None else ActiveCatalogReader(state_dir)

    def _allowed(self, table: str, module: str = "") -> bool:
        return self.administrator or not (
            is_sensitive_identity(table, module)
            or table in FINANCE_TABLES
            or module in FINANCE_SOURCE_PERMISSIONS
        )

    def _require(self, table: str, module: str = "") -> None:
        if not self._allowed(table, module):
            raise ChangxiangAIQueryError(
                "该资料需要管理员权限，问答与畅想镜像使用相同的访问范围。",
                code="source_access_denied",
            )

    def catalog(self):
        output = []
        for module in self._reader.catalog():
            if not self._allowed(module.table_name, module.module_name):
                continue
            if not self.administrator and module.table_name in CHANGXIANG_CONFIDENTIAL_MASTER_TABLES:
                module = replace(module, fields=tuple(
                    field for field in module.fields
                    if not _changxiang_confidential_master_field(field)
                ))
            output.append(module)
        return tuple(output)

    def _project(self, value, table: str):
        if self.administrator:
            return value
        if table in CHANGXIANG_CONFIDENTIAL_MASTER_TABLES:
            value = _changxiang_redact_confidential_nested(value)
        projected = self._remove_denied_sections(value)
        if projected is _DENIED_SECTION:
            raise ChangxiangAIQueryError("详情包含当前账号不可读取的资料。", code="source_access_denied")
        return projected

    def _remove_denied_sections(self, value):
        if isinstance(value, Mapping):
            table = str(value.get("table_name") or value.get("table") or "")
            module = str(value.get("module_name") or value.get("module") or "")
            if not self._allowed(table, module):
                return _DENIED_SECTION
            if table in CHANGXIANG_CONFIDENTIAL_MASTER_TABLES:
                value = _changxiang_redact_confidential_nested(value)
            output = {}
            for key, item in value.items():
                if not self._allowed(str(key), str(key)):
                    continue
                projected = self._remove_denied_sections(
                    _changxiang_redact_confidential_nested(item)
                    if str(key) in CHANGXIANG_CONFIDENTIAL_MASTER_TABLES else item
                )
                if projected is not _DENIED_SECTION:
                    output[key] = projected
            return output
        if isinstance(value, (list, tuple)):
            output = [self._remove_denied_sections(item) for item in value]
            return [item for item in output if item is not _DENIED_SECTION]
        return value

    def iter_active_rows(self, *, table_name, module_name, fetch_size=1000):
        self._require(table_name, module_name)
        for row in self._reader.iter_active_rows(
            table_name=table_name, module_name=module_name, fetch_size=fetch_size
        ):
            yield self._project(row, table_name)

    def read_active_detail_payload(self, module, rid):
        self._require(module.table_name, module.module_name)
        value = self._reader.read_active_detail_payload(module, rid)
        return self._project(value, module.table_name)

    def read_active_detail_projection(self, module, rid, child_table):
        self._require(module.table_name, module.module_name)
        self._require(child_table, child_table)
        projection = getattr(self._reader, "read_active_detail_projection", None)
        value = (projection(module, rid, child_table) if callable(projection)
                 else self._reader.read_active_detail_payload(module, rid))
        # The source cache contains raw, signed source projections. Permissions
        # are applied on every read, including cache hits and snapshot reads.
        return self._project(value, module.table_name)

    @contextmanager
    def detail_snapshot(self):
        snapshot = getattr(self._reader, "detail_snapshot", None)
        if callable(snapshot):
            with snapshot() as reader:
                from .report_read_model import report_snapshot
                authorized = AuthorizedCatalogReader(
                    self.state_dir, administrator=self.administrator, reader=reader
                )
                with report_snapshot(authorized, reader) as accelerated:
                    yield accelerated
        else:
            yield self


def authorized_reader_factory(*, administrator: bool):
    def factory(state_dir):
        return AuthorizedCatalogReader(state_dir, administrator=administrator)
    return factory
