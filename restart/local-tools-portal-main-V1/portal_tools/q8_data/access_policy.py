"""Fail-closed access policy for sensitive Changxiang source modules.

This module is deliberately framework-free.  Route/service owners provide the
server-authenticated administrator fact; query parameters, snapshot fields and
client-side state are never accepted as authorities.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Mapping


AccessState = Literal["public", "granted", "denied"]

# Exact Project.xml identities.  Approval transfers and financial-personnel
# dictionaries are included conservatively alongside employee, contract,
# leave, wage and bank records.
SENSITIVE_MODULE_IDENTITIES: frozenset[tuple[str, str]] = frozenset(
    {
        ("ApprovalTransfer", "审批移交"),
        ("Archives", "员工档案"),
        ("StaffContracts", "人事合同"),
        ("StaffExcuses", "请假单"),
        ("Wage", "员工工资"),
        ("Dic_BankInfo", "银行资料"),
        ("Dic_Finance", "财务人员"),
    }
)
SENSITIVE_TABLE_NAMES = frozenset(table for table, _ in SENSITIVE_MODULE_IDENTITIES)
SENSITIVE_MODULE_NAMES = frozenset(module for _, module in SENSITIVE_MODULE_IDENTITIES)
SENSITIVE_LOGICAL_KEYS = frozenset(
    f"{table}::{module}" for table, module in SENSITIVE_MODULE_IDENTITIES
)


@dataclass(frozen=True, slots=True)
class SensitiveAccessDecision:
    state: AccessState
    sensitive: bool
    allowed: bool
    reason: str


def is_sensitive_identity(
    table_name: object = "",
    module_name: object = "",
    logical_key: object = "",
) -> bool:
    """Match only an exact sensitive source identity after outer trimming."""

    table = str(table_name or "").strip()
    module = str(module_name or "").strip()
    key = str(logical_key or "").strip()
    if key in SENSITIVE_LOGICAL_KEYS:
        return True
    # The browser and legacy menu integrations accept either the physical
    # table, the logical ``table::caption`` key, or the exact Chinese module
    # caption.  Treating only the first two forms as sensitive would make the
    # caption alias an authorization bypass once a currently staged module is
    # activated.  Module captions are unique in the verified source contract,
    # so an exact (outer-trimmed) match is a safe fail-closed identity.
    if module in SENSITIVE_MODULE_NAMES or key in SENSITIVE_MODULE_NAMES:
        return True
    if (table, module) in SENSITIVE_MODULE_IDENTITIES:
        return True
    # A source table is globally unique, so a trusted table identity remains
    # sensitive even if an untrusted payload supplies a conflicting label.
    if table in SENSITIVE_TABLE_NAMES:
        return True
    if "::" in key:
        key_table, key_module = (part.strip() for part in key.split("::", 1))
        return key_table in SENSITIVE_TABLE_NAMES or (
            key_table,
            key_module,
        ) in SENSITIVE_MODULE_IDENTITIES
    return False


def is_sensitive_module(module: Mapping[str, object] | None) -> bool:
    """Apply the exact policy to a potentially untrusted module mapping."""

    if not isinstance(module, Mapping):
        return False
    tables = tuple(module.get(name) for name in ("table_name", "table"))
    names = tuple(module.get(name) for name in ("module_name", "module"))
    keys = tuple(module.get(name) for name in ("logical_key", "module_key", "key"))
    return any(
        is_sensitive_identity(table, name, key)
        for table in tables
        for name in names
        for key in keys
    )


def sensitive_access_decision(
    *,
    table_name: object = "",
    module_name: object = "",
    logical_key: object = "",
    authenticated: bool,
    administrator: bool,
) -> SensitiveAccessDecision:
    """Resolve access solely from server-authenticated identity facts."""

    sensitive = is_sensitive_identity(table_name, module_name, logical_key)
    if not sensitive:
        return SensitiveAccessDecision("public", False, True, "not_sensitive")
    if authenticated is True and administrator is True:
        return SensitiveAccessDecision("granted", True, True, "administrator")
    return SensitiveAccessDecision("denied", True, False, "administrator_required")


__all__ = [
    "SENSITIVE_LOGICAL_KEYS",
    "SENSITIVE_MODULE_IDENTITIES",
    "SENSITIVE_MODULE_NAMES",
    "SENSITIVE_TABLE_NAMES",
    "SensitiveAccessDecision",
    "is_sensitive_identity",
    "is_sensitive_module",
    "sensitive_access_decision",
]
