"""Resolve confirmed procurement-plan revisions before any business filters.

The source currently has no effective-version flag.  Timestamp ordering alone
is therefore not authority: callers must explicitly enable the owner-confirmed
rule, and the revision chain must also preserve the customer, PO, sales order,
remarks and complete sales-line identities. A PO replacement also needs an
explicit old-to-new customer PO statement in the appended revision note.
Unresolved groups remain visible
with conflict markers rather than being silently dropped or summed.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
import re

from .source_integrity import (
    DEFAULT_HEADER_IDENTITY_FIELDS, SourceIntegrityError, ValidatedRows,
    deduplicate_headers,
)


_REVISION_EVIDENCE = re.compile(r"取消|改|调整|增加|减少|修订|更正|更新|变更|延期|提前|推迟|作废|替换|重做")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _rid(row: Mapping[str, object]) -> str:
    return next((_text(row.get(key)).casefold() for key in ("rid", "RecordID", "RID")
                 if _text(row.get(key))), "")


class ResolvedPlanRows(ValidatedRows):
    """Resolved rows plus conflicts the query must check before using a plan."""

    def __init__(self, rows, *, version_conflicts=(), superseded_count=0,
                 resolved_group_count=0, **kwargs):
        super().__init__(rows, **kwargs)
        self.version_conflicts = tuple(version_conflicts)
        self.unresolved_rids = frozenset(rid for conflict in version_conflicts
                                         for rid in conflict["rids"])
        self.unresolved_plan_numbers = frozenset(conflict["plan_no"].casefold()
                                                for conflict in version_conflicts)
        self.superseded_count = superseded_count
        self.resolved_group_count = resolved_group_count

    def assert_resolved(self, header: Mapping[str, object]) -> None:
        if (_rid(header) in self.unresolved_rids or
                _text(header.get("PurchasePlanNo")).casefold() in self.unresolved_plan_numbers):
            conflict = next((item for item in self.version_conflicts
                             if _rid(header) in item["rids"]), None)
            detail = (f"采购计划 {conflict['plan_no']}：{conflict['reason']}。"
                      if conflict else "")
            raise SourceIntegrityError(
                detail + "同一采购计划号存在多个源记录，尚不能确认有效版本，不能重复汇总或沿用旧版数量。",
                code="source_ambiguous",
            )


def _timestamp(row: Mapping[str, object], key: str) -> datetime:
    value = _text(row.get(key))
    # A date without a time cannot establish which of two same-day revisions
    # came first. Mixed timezone forms are also rejected by the comparison.
    if len(value) < 16:
        raise ValueError("缺少完整的版本创建/修改时间")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("版本创建/修改时间无效") from None


def _sequence(row: Mapping[str, object]) -> int:
    value = row.get("sid")
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit() and int(value) > 0:
        return int(value)
    raise ValueError("缺少明确的源记录序号")


def _line_identity(rows: Iterable[Mapping[str, object]]) -> Counter:
    identities = Counter()
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("产品明细格式无效")
        key = tuple(_text(row.get(field)).casefold()
                    for field in ("ItemNo", "Unit", "SOL_RecordID"))
        if not all(key):
            raise ValueError("产品编号、单位或销售产品关联缺失")
        identities[key] += 1
    return identities


def _explicit_po_revision(old: str, new: str, appended_note: str) -> bool:
    """A generic 'updated' note or a partial PO number is not proof of identity."""
    if not old or not new:
        return False
    if old.casefold() == new.casefold():
        return True
    if re.search(r"待确认|尚未确认|未确认|待审批|拟将|计划将|拟更新|拟修改|撤销|未生效|未批准|未同意|不生效|请勿|不要", appended_note):
        return False
    # Require the field, complete former value, direction and complete new
    # value together in the newly appended note. Other identity checks remain
    # mandatory; this is not permission to merge unrelated customer orders.
    pattern = (r"(?:客户合同号|客户\s*PO(?:号)?|(?<![A-Za-z0-9\u4e00-\u9fff])PO(?:号)?)\s*[:：]?\s*(?:由|从)?\s*"
               + re.escape(old) + r"\s*(?:更新为|变更为|更正为|调整为|替换为|改为)\s*"
               + re.escape(new) + r"\s*(?=$|[，,；;。])")
    return re.search(pattern, appended_note, flags=re.IGNORECASE) is not None


def _ordered_revision_chain(group):
    for field in ("CustomerNo", "SalesOrderNo"):
        values = {_text(row.get(field)).casefold() for row in group}
        if "" in values or len(values) != 1:
            raise ValueError(f"版本间 {field} 身份缺失或不同")
    if any(not _text(row.get("CustomerContractNo")) for row in group):
        raise ValueError("版本间 CustomerContractNo 身份缺失")
    if any(not _rid(row) for row in group):
        raise ValueError("版本缺少主记录身份")
    ordered = sorted(group, key=lambda row: _timestamp(row, "ctime"))
    previous = None
    for row in ordered:
        created, modified, sequence = _timestamp(row, "ctime"), _timestamp(row, "mtime"), _sequence(row)
        if modified < created:
            raise ValueError("版本修改时间早于创建时间")
        if previous is not None:
            old, old_created, old_modified, old_sequence = previous
            if not (created > old_created and modified > old_modified
                    and sequence > old_sequence and created > old_modified):
                raise ValueError("版本创建时间、修改时间与序号不能确认同向先后关系")
            before, after = _text(old.get("Remark")), _text(row.get("Remark"))
            if not after or after == before or not after.startswith(before):
                raise ValueError("后版备注未完整延续并说明本次修订")
            if not _REVISION_EVIDENCE.search(after[len(before):]):
                raise ValueError("后版追加备注缺少明确的数量、交期或取消修订依据")
            if not _explicit_po_revision(_text(old.get("CustomerContractNo")),
                                         _text(row.get("CustomerContractNo")),
                                         after[len(before):]):
                raise ValueError("客户 PO 不同，追加备注缺少完整旧号到新号的明确修订依据")
        previous = row, created, modified, sequence
    return ordered


def resolve_plan_versions(
    headers: Iterable[Mapping[str, object]], *,
    load_lines: Callable[[Mapping[str, object]], Iterable[Mapping[str, object]]],
    enabled: bool = False,
) -> ResolvedPlanRows:
    """Select a complete latest revision only under an explicitly enabled rule.

    ``load_lines(header)`` must return the full validated PurchasePlansLine
    table. It is called only for repeated plan numbers. Quantity and delivery
    date may change in a revision; they are deliberately not identity fields.

    Call this on all headers before date/customer/PO/product/quantity filters.
    An unresolved group is retained. Before a query uses any of its versions,
    it must call ``result.assert_resolved(header)`` (or check the exposed sets).
    """

    validated = deduplicate_headers(headers, identity_fields=(
        *DEFAULT_HEADER_IDENTITY_FIELDS, "ctime", "mtime", "sid", "Remark",
    ))
    groups = defaultdict(list)
    for header in validated:
        plan_no = _text(header.get("PurchasePlanNo")).casefold()
        if plan_no:
            groups[plan_no].append(header)
    discarded, conflicts = set(), []
    warnings = list(validated.source_warnings)
    resolved_groups = 0
    for plan_no, group in groups.items():
        if len(group) <= 1:
            continue
        reason = "尚未确认按严格修订链选择有效版本的业务规则"
        try:
            if not enabled:
                raise ValueError(reason)
            ordered = _ordered_revision_chain(group)
            identity = None
            for header in ordered:
                rows = load_lines(header)
                current = _line_identity(rows)
                if identity is not None and current != identity:
                    raise ValueError("各版本产品、单位和销售产品关联集合不同")
                identity = current
                warnings.extend(getattr(rows, "source_warnings", ()))
        except (ValueError, TypeError) as exc:
            # Structural source errors must preserve their original code and
            # stop the query; only an uncertain revision rule is a marker.
            if isinstance(exc, SourceIntegrityError):
                raise
            reason = str(exc) or "版本顺序或来源身份无法确认"
            conflicts.append({"plan_no": _text(group[0].get("PurchasePlanNo")),
                              "rids": tuple(_rid(row) for row in group), "reason": reason})
            continue
        discarded.update(_rid(row) for row in ordered[:-1])
        resolved_groups += 1
    output = [header for header in validated if _rid(header) not in discarded]
    if resolved_groups:
        warnings.append(f"{resolved_groups} 组同号采购计划按已确认的严格修订链保留最新完整版本；"
                        f"{len(discarded)} 张旧版不再重复计量，版本选择先于交期和数量筛选。")
    return ResolvedPlanRows(output, source_warnings=tuple(dict.fromkeys(warnings)),
                            collapsed_count=validated.collapsed_count,
                            missing_identity_count=validated.missing_identity_count,
                            version_conflicts=conflicts, superseded_count=len(discarded),
                            resolved_group_count=resolved_groups)


__all__ = ["ResolvedPlanRows", "resolve_plan_versions"]
