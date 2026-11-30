"""Preserved read permissions for exported Q8 data."""
from __future__ import annotations
import re
from copy import deepcopy
from collections.abc import Mapping

CHANGXIANG_CONFIDENTIAL_MASTER_TABLES = frozenset(
    {"Customers", "Logistics", "Suppliers"}
)

_CHANGXIANG_CONFIDENTIAL_FIELD_TOKENS = (
    "bank",
    "account",
    "swift",
)

_CHANGXIANG_CONFIDENTIAL_LABEL_TOKENS = (
    "银行",
    "开户行",
    "账户",
    "账号",
    "帐号",
    "税号",
    "税务",
    "纳税",
    "swift",
)

_CHANGXIANG_REDACTED = object()

def _changxiang_confidential_master_field(
    field: object,
    label: object = "",
) -> bool:
    """Return whether one master-data field is confidential.

    Source and cached-detail payloads do not always use identical aliases, so
    matching is deliberately case/format insensitive.  The policy is scoped
    to the three master tables above; similarly named monetary fields in sales
    or finance documents are never affected.
    """

    raw_field = str(field or "").strip()
    raw_label = str(label or "").strip()
    compact = re.sub(r"[^a-z0-9]+", "", raw_field.casefold())
    combined = f"{raw_field} {raw_label}".casefold()
    if any(token in compact for token in _CHANGXIANG_CONFIDENTIAL_FIELD_TOKENS):
        return True
    if "tax" in compact or compact.startswith("vat") or compact.endswith("vat"):
        return True
    return any(token.casefold() in combined for token in _CHANGXIANG_CONFIDENTIAL_LABEL_TOKENS)

def _changxiang_redact_confidential_nested(
    value: object,
    field_labels: Mapping[str, object] | None = None,
    *,
    parent_key: str = "",
) -> object:
    """Copy one untrusted payload while removing confidential named fields."""

    labels = field_labels or {}
    if isinstance(value, Mapping):
        # Field-definition mappings use lowercase metadata keys.  Drop the
        # complete definition so schema metadata cannot reintroduce a hidden
        # column after its row values were removed.
        field_name = next(
            (
                value.get(key)
                for key in ("field", "fieldname", "fieldName", "name")
                if value.get(key) is not None
            ),
            "",
        )
        field_label = value.get("label") or value.get("caption") or ""
        if field_name and _changxiang_confidential_master_field(field_name, field_label):
            return _CHANGXIANG_REDACTED
        result: dict[str, object] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key or "")
            if _changxiang_confidential_master_field(key, labels.get(key, "")):
                continue
            cleaned = _changxiang_redact_confidential_nested(
                raw_value,
                labels,
                parent_key=key,
            )
            if cleaned is not _CHANGXIANG_REDACTED:
                result[key] = cleaned
        return result
    if isinstance(value, (list, tuple)):
        if parent_key == "__cxMasterDeletedSourceRids" and type(value) is tuple:
            # Preserve only the server ledger marker through ordinary-user
            # redaction. A source/request JSON list never gains this type.
            return deepcopy(value)
        cleaned_items = []
        for item in value:
            if (
                isinstance(item, str)
                and re.sub(r"[^a-z0-9]+", "", parent_key.casefold())
                in {
                    "fields",
                    "visiblefields",
                    "previewfields",
                    "quicksearchfields",
                    "exportfields",
                    "fieldorder",
                    "columns",
                }
                and _changxiang_confidential_master_field(item, labels.get(item, ""))
            ):
                continue
            cleaned = _changxiang_redact_confidential_nested(
                item,
                labels,
                parent_key=parent_key,
            )
            if cleaned is not _CHANGXIANG_REDACTED:
                cleaned_items.append(cleaned)
        return cleaned_items
    return deepcopy(value)

FINANCE_TABLES = frozenset(['BillNotifies', 'ExchangeRate', 'ExportRebates', 'Incomes', 'PaymentDomestics', 'PaymentOverseas', 'Payments', 'SupplyInvoices'])

FINANCE_SOURCE_PERMISSIONS = frozenset(['国内费用', '国外费用', '客户收汇', '工厂付款', '开票通知', '收票管理', '汇率管理', '退税管理'])
