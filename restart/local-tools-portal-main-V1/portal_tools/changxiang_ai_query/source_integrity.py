"""Validate source identities without inventing absent historical metadata.

The active catalog proves publication and object integrity.  These additional
checks prove that document rows describe the requested parent/child relation.
They do not infer business completion from a successful mirror publication.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any


RID_FIELDS = ("rid", "RecordID", "RID")
DEFAULT_HEADER_IDENTITY_FIELDS = (
    "SalesOrderNo", "PurchasePlanNo", "PurchaseOrderNo", "CustomerContractNo",
    "CustomerNo", "CustomerShortName", "SupplierNo", "SupplierShortName",
    "OrderDate", "ShippingDate", "PurchShippingDate", "DeliveryDate",
    "InvoiceNO", "ShipmentNO", "ShipmentExpected", "CreateListDate",
    "Currency", "SalesOrderStatus", "PurchaseOrderStatus", "ShipmentStatus",
    "Status", "archived", "ctime", "mtime", "sid", "Remark",
)


class SourceIntegrityError(ValueError):
    def __init__(self, message: str, *, code: str = "source_integrity_failed") -> None:
        super().__init__(message)
        self.code = code


class ValidatedRows(list[dict[str, object]]):
    """List-compatible rows with evidence that report callers must preserve."""

    def __init__(
        self,
        rows: Iterable[dict[str, object]] = (),
        *,
        source_warnings: Sequence[str] = (),
        collapsed_count: int = 0,
        unverified_parent_count: int = 0,
        missing_identity_count: int = 0,
    ) -> None:
        super().__init__(rows)
        self.source_warnings = tuple(source_warnings)
        self.collapsed_count = collapsed_count
        self.unverified_parent_count = unverified_parent_count
        self.missing_identity_count = missing_identity_count


def _present(value: object) -> bool:
    return bool(value.strip()) if isinstance(value, str) else value is not None


def _identity(value: object, *, label: str) -> str:
    if not _present(value):
        return ""
    if not isinstance(value, str):
        raise SourceIntegrityError(f"{label}标识格式无效。")
    text = value.strip()
    if not text:
        return ""
    if len(text) > 1000 or any(ord(char) < 32 for char in text):
        raise SourceIntegrityError(f"{label}标识格式无效。")
    return text.casefold()


def _aliases(row: Mapping[str, object], fields: Iterable[str], *, label: str) -> str:
    values = {_identity(row.get(field), label=label) for field in fields}
    values.discard("")
    if len(values) > 1:
        raise SourceIntegrityError(f"{label}的多个标识字段互相矛盾。")
    return next(iter(values), "")


def _comparable(value: object) -> object:
    # Dates and business codes in Q8 are scalar values; keep punctuation and
    # leading zeroes intact instead of broad identifier stripping.
    return value.strip().casefold() if isinstance(value, str) else value


def deduplicate_headers(
    headers: Iterable[Mapping[str, object]],
    *,
    identity_fields: Iterable[str] = DEFAULT_HEADER_IDENTITY_FIELDS,
) -> ValidatedRows:
    """Collapse flattened parents by RID after checking relevant header fields.

    Empty fields may be filled from another occurrence of the same parent.
    Rows without a RID remain distinct and carry a warning: a caller that needs
    document identity must still reject them before reading their details.
    """

    fields = tuple(dict.fromkeys(identity_fields))
    if any(not isinstance(field, str) or not field for field in fields):
        raise ValueError("identity_fields must contain nonempty field names")
    output: list[dict[str, object]] = []
    by_rid: dict[str, dict[str, object]] = {}
    collapsed = missing = 0
    for raw in headers:
        if not isinstance(raw, Mapping):
            raise SourceIntegrityError("镜像主表包含非记录数据。")
        row = dict(raw)
        rid = _aliases(row, RID_FIELDS, label="主记录")
        if not rid:
            missing += 1
            output.append(row)
            continue
        previous = by_rid.get(rid)
        if previous is None:
            by_rid[rid] = row
            output.append(row)
            continue
        for field in fields:
            earlier, current = previous.get(field), row.get(field)
            if _present(earlier) and _present(current):
                if _comparable(earlier) != _comparable(current):
                    raise SourceIntegrityError(
                        f"同一主记录的 {field} 字段互相矛盾，已停止统计。"
                    )
            elif not _present(earlier) and _present(current):
                previous[field] = current
        collapsed += 1
    # Callers may apply the same boundary at both the reader and report layer.
    # Keep the first validation's evidence instead of making a second pass look
    # as though the published parent rows had never needed deduplication.
    warnings = list(getattr(headers, "source_warnings", ()))
    if collapsed:
        warnings.append(f"主表有 {collapsed} 行展开记录，已按同一主记录 RID 合并后读取详情。")
    if missing:
        warnings.append(f"{missing} 行主表缺少 RID，无法核验是否为同一单据，未进行身份去重。")
    return ValidatedRows(output, source_warnings=tuple(dict.fromkeys(warnings)),
                         collapsed_count=collapsed + getattr(headers, "collapsed_count", 0),
                         missing_identity_count=missing)


def _validate_container(
    table: Mapping[str, object], *, label: str, is_child: bool, row_count: int,
) -> None:
    if "isChild" in table:
        flag = table["isChild"]
        valid = flag is is_child or (
            isinstance(flag, str)
            and flag.strip().casefold() == ("true" if is_child else "false")
        )
        if not valid:
            raise SourceIntegrityError(f"{label}的主子表类型声明无效。")
    if "complete" in table and table["complete"] is not True:
        raise SourceIntegrityError(f"{label}尚未完整读取。", code="source_incomplete")
    for field in ("row_count", "records", "total_count"):
        if field in table:
            count = table[field]
            if type(count) is not int or count != row_count:
                raise SourceIntegrityError(f"{label}的行数声明与实际数据不一致。")
    for field in ("error", "query_errors"):
        if table.get(field):
            raise SourceIntegrityError(f"{label}存在读取错误。", code="source_incomplete")


def _module_value(module: Any, field: str) -> str:
    value = module.get(field) if isinstance(module, Mapping) else getattr(module, field, "")
    return str(value or "").strip()


def validate_detail_table(
    wrapped: Mapping[str, object], module: Any, rid: str, child_table: str,
) -> ValidatedRows:
    """Validate a catalog-wrapped detail and return copied child rows.

    Missing optional Q8 metadata is retained as an evidence limitation.  Any
    supplied contradictory metadata or duplicate child identity fails closed.
    This function has no filesystem, network, database or application imports.
    """

    expected_rid = _identity(rid, label="请求主记录")
    if not expected_rid:
        raise SourceIntegrityError("镜像主记录缺少 RID，无法安全关联详情。",
                                   code="source_identity_missing")
    table_name = _module_value(module, "table_name")
    module_name = _module_value(module, "module_name")
    if not table_name or not isinstance(child_table, str) or not child_table:
        raise ValueError("module table and child table are required")
    payload = wrapped.get("detail_payload") if isinstance(wrapped, Mapping) else None
    if not isinstance(payload, Mapping):
        raise SourceIntegrityError("镜像详情尚未完整发布。", code="source_incomplete")
    if "complete" in payload and payload["complete"] is not True:
        raise SourceIntegrityError("镜像详情尚未完整读取。", code="source_incomplete")
    if payload.get("query_errors"):
        raise SourceIntegrityError("镜像详情关联查询存在错误。", code="source_incomplete")
    envelope_rid = _aliases(payload, RID_FIELDS, label="详情")
    if envelope_rid and envelope_rid != expected_rid:
        raise SourceIntegrityError("镜像详情与请求主记录身份不一致。")
    declared_module = _identity(payload.get("module_name"), label="详情模块")
    if declared_module and declared_module != module_name.casefold():
        raise SourceIntegrityError("镜像详情与请求模块身份不一致。")
    dataset = payload.get("dataset")
    tables = dataset.get("data") if isinstance(dataset, Mapping) else None
    table = tables.get(child_table) if isinstance(tables, Mapping) else None
    rows = table.get("data") if isinstance(table, Mapping) else None
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise SourceIntegrityError(f"镜像详情缺少完整的 {child_table} 数据。",
                                   code="source_incomplete")
    _validate_container(table, label=child_table, is_child=True, row_count=len(rows))
    for field in ("table", "table_name"):
        value = _identity(table.get(field), label="子表")
        if value and value != child_table.casefold():
            raise SourceIntegrityError("详情子表名称与请求不一致。")
    for field in ("parent_table", "parentTable"):
        value = _identity(table.get(field), label="子表父表")
        if value and value != table_name.casefold():
            raise SourceIntegrityError("详情子表指向其他父表。")

    warnings: list[str] = []
    parent = tables.get(table_name)
    main: Mapping[str, object] = {}
    if parent is not None:
        if not isinstance(parent, Mapping) or not isinstance(parent.get("data"), Mapping):
            raise SourceIntegrityError("详情主表结构无效。")
        main = parent["data"]
        _validate_container(parent, label=table_name, is_child=False, row_count=1)
        main_rid = _aliases(main, RID_FIELDS, label="详情主记录")
        if main_rid and main_rid != expected_rid:
            raise SourceIntegrityError("详情主表 RID 与请求不一致。")
        if not main_rid:
            warnings.append("详情主表缺少 RID；父记录身份仅由活动目录与详情回执核验。")
    else:
        warnings.append("详情未提供主表结构；父记录身份仅由活动目录与详情回执核验。")

    parent_fields = (
        "pid", "parent_rid", "ParentID", "ParentRID", "ParentRid",
        f"{table_name}RID", f"{table_name}Rid",
    )
    # Some historical rows use the document number rather than a parent RID.
    # Only check the parent document's own business key, never a related SO/PO.
    business_keys = {
        "PurchasePlans": ("PurchasePlanNo", "purchase_plan_no", "ParentPurchasePlanNo"),
        "SalesOrders": ("SalesOrderNo", "sales_order_no", "ParentSalesOrderNo"),
        "PurchaseOrders": ("PurchaseOrderNo", "purchase_order_no", "ParentPurchaseOrderNo"),
    }.get(table_name, ())
    main_business_key = _aliases(main, business_keys[:1], label="详情主单号")
    seen: set[str] = set()
    output = []
    unverified = missing = 0
    for raw in rows:
        row = dict(raw)
        child_rid = _aliases(row, RID_FIELDS, label="详情子记录")
        if child_rid:
            if child_rid in seen:
                raise SourceIntegrityError("详情子表出现重复 RID，已停止统计。")
            seen.add(child_rid)
        else:
            missing += 1
        parent_rid = _aliases(row, parent_fields, label="子记录父级")
        if parent_rid and parent_rid != expected_rid:
            raise SourceIntegrityError("详情子记录属于其他主记录，已停止统计。")
        business_key = _aliases(row, business_keys, label="子记录所属单号")
        if main_business_key and business_key and business_key != main_business_key:
            raise SourceIntegrityError("详情子记录所属单号与主表不一致。")
        if not parent_rid:
            unverified += 1
        output.append(row)
    if unverified:
        warnings.append(f"{unverified} 行 {child_table} 未提供父 RID；来自已校验的主记录详情，但无法逐行复核父级关系。")
    if missing:
        warnings.append(f"{missing} 行 {child_table} 缺少子行 RID，无法进一步核验子行身份重复。")
    return ValidatedRows(output, source_warnings=warnings,
                         unverified_parent_count=unverified, missing_identity_count=missing)


__all__ = ["DEFAULT_HEADER_IDENTITY_FIELDS", "SourceIntegrityError", "ValidatedRows",
           "deduplicate_headers", "validate_detail_table"]
