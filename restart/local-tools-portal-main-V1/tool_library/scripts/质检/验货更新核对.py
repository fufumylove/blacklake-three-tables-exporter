#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd


EXCEL_EPOCH = datetime(1899, 12, 30)
IDENTITY_FIELDS = ["销售合同", "产品编号"]
COMPARE_FIELDS = [
    "交货日期",
    "客户合同",
    "客户简称",
    "中文品名",
    "英文品名",
    "合同数量",
    "计量单位",
    "厂商简称",
    "分配采购员",
    "合同备注",
]
PLAN_REQUIRED_COLUMNS = ["交货日期", "销售合同", "客户合同", "产品编号", "合同数量"]
CONTEXT_COLUMNS = [
    "交货日期",
    "销售合同",
    "客户合同",
    "客户简称",
    "产品编号",
    "中文品名",
    "英文品名",
    "合同数量",
    "计量单位",
    "厂商简称",
    "分配采购员",
    "合同备注",
]
ACTION_LABELS = {
    "added": "新增",
    "deleted": "删除",
    "modified": "内容改动",
}
ACTION_ORDER = {"modified": 0, "added": 1, "deleted": 2}
FIELD_DISPLAY_LABELS = {
    "交货日期": "交期",
    "客户合同": "PO",
    "合同数量": "数量",
    "客户简称": "客户",
    "中文品名": "中文品名",
    "英文品名": "英文品名",
    "计量单位": "单位",
    "厂商简称": "厂商",
    "分配采购员": "采购员",
    "合同备注": "备注",
}
MODIFIED_CATEGORY_RULES = [
    ("delivery", "交期改动", {"交货日期"}),
    ("quantity", "数量改动", {"合同数量"}),
    ("po", "PO改动", {"客户合同"}),
]


def normalize_text(value: Any) -> str:
    if pd.isna(value):
        return ""
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, ".15g")
    text = str(value).strip()
    text = re.sub(r"\s+", " ", text)
    if re.fullmatch(r"-?\d+\.0+", text):
        return text.split(".", 1)[0]
    return text


def normalize_date(value: Any) -> str:
    if pd.isna(value):
        return ""
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")

    text = normalize_text(value)
    if not text:
        return ""
    if re.fullmatch(r"\d+(\.\d+)?", text):
        number = float(text)
        if number.is_integer() and 30000 <= number <= 60000:
            return (EXCEL_EPOCH + timedelta(days=int(number))).strftime("%Y-%m-%d")
    parsed = pd.to_datetime(text, errors="coerce")
    if pd.notna(parsed):
        return parsed.strftime("%Y-%m-%d")
    return text


def normalize_quantity(value: Any) -> str:
    text = normalize_text(value)
    if not text:
        return ""
    number = pd.to_numeric(text.replace(",", ""), errors="coerce")
    if pd.notna(number):
        as_float = float(number)
        if as_float.is_integer():
            return str(int(as_float))
        return format(as_float, ".15g")
    return text


def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(
        columns={
            column: "" if str(column).strip().startswith("Unnamed:") else str(column).strip()
            for column in df.columns
        }
    )


def read_first_sheet(path: Path) -> pd.DataFrame:
    try:
        excel_file = pd.ExcelFile(path)
    except Exception as exc:
        raise ValueError(f"无法打开 Excel 文件：{path.name}。请确认文件没有损坏，也不是临时文件。") from exc
    if not excel_file.sheet_names:
        raise ValueError(f"{path.name} 没有工作表。")
    return normalize_columns(pd.read_excel(path, sheet_name=excel_file.sheet_names[0], dtype=object))


def validate_columns(df: pd.DataFrame, label: str) -> None:
    missing = [column for column in PLAN_REQUIRED_COLUMNS if column not in df.columns]
    if not missing:
        return
    available = "、".join(str(column) for column in df.columns if str(column).strip())
    raise ValueError(f"{label} 缺少必要列：{'、'.join(missing)}。当前能看到的表头：{available}")


def prepare_purchase_plan(path: Path, row_number_name: str) -> pd.DataFrame:
    df = read_first_sheet(path)
    validate_columns(df, path.name)
    df = df.copy()
    df[row_number_name] = df.index + 2
    for column in set(CONTEXT_COLUMNS + COMPARE_FIELDS + IDENTITY_FIELDS):
        if column not in df.columns:
            df[column] = ""

    df["交货日期"] = df["交货日期"].map(normalize_date)
    for column in set(CONTEXT_COLUMNS + IDENTITY_FIELDS) - {"交货日期", "合同数量"}:
        df[column] = df[column].map(normalize_text)
    df["合同数量"] = df["合同数量"].map(normalize_quantity)

    required_mask = (
        df["销售合同"].astype(str).str.strip().ne("")
        & df["客户合同"].astype(str).str.strip().ne("")
        & df["产品编号"].astype(str).str.strip().ne("")
    )
    return df[required_mask].reset_index(drop=True)


def identity(row: dict[str, Any] | pd.Series) -> tuple[str, str]:
    return tuple(str(row.get(field, "") or "") for field in IDENTITY_FIELDS)


def sort_row(row: dict[str, Any], row_number_field: str) -> tuple[str, str, str, str, int]:
    return (
        str(row.get("交货日期", "") or ""),
        str(row.get("合同数量", "") or ""),
        str(row.get("客户合同", "") or ""),
        str(row.get("中文品名", "") or ""),
        int(row.get(row_number_field, 0) or 0),
    )


def first_value(new_row: dict[str, Any] | None, old_row: dict[str, Any] | None, field: str) -> str:
    if new_row is not None and str(new_row.get(field, "") or "").strip():
        return str(new_row.get(field, "") or "")
    if old_row is not None and str(old_row.get(field, "") or "").strip():
        return str(old_row.get(field, "") or "")
    return ""


def delivery_label(old_row: dict[str, Any] | None, new_row: dict[str, Any] | None) -> str:
    old_date = "" if old_row is None else str(old_row.get("交货日期", "") or "")
    new_date = "" if new_row is None else str(new_row.get("交货日期", "") or "")
    if old_date and new_date and old_date != new_date:
        return f"{old_date} -> {new_date}"
    return new_date or old_date or "未填交期"


def delivery_filter_label(old_row: dict[str, Any] | None, new_row: dict[str, Any] | None) -> str:
    new_date = "" if new_row is None else str(new_row.get("交货日期", "") or "")
    old_date = "" if old_row is None else str(old_row.get("交货日期", "") or "")
    return new_date or old_date or "未填交期"


def delivery_sort_value(old_row: dict[str, Any] | None, new_row: dict[str, Any] | None) -> str:
    new_date = "" if new_row is None else str(new_row.get("交货日期", "") or "")
    old_date = "" if old_row is None else str(old_row.get("交货日期", "") or "")
    return new_date or old_date or "9999-99-99"


def diff_rows(old_row: dict[str, Any], new_row: dict[str, Any]) -> list[dict[str, str]]:
    diffs: list[dict[str, str]] = []
    for field in COMPARE_FIELDS:
        old_value = str(old_row.get(field, "") or "")
        new_value = str(new_row.get(field, "") or "")
        if old_value != new_value:
            diffs.append({"field": field, "old": old_value, "new": new_value})
    return diffs


def display_field(field: str) -> str:
    return FIELD_DISPLAY_LABELS.get(field, field)


def change_categories(action: str, diffs: list[dict[str, str]]) -> list[dict[str, str]]:
    if action == "added":
        return [{"value": "added", "label": "新增订单"}]
    if action == "deleted":
        return [{"value": "deleted", "label": "删除订单"}]

    changed_fields = {str(diff.get("field") or "") for diff in diffs}
    categories = [
        {"value": value, "label": label}
        for value, label, fields in MODIFIED_CATEGORY_RULES
        if changed_fields & fields
    ]
    grouped_fields = set().union(*(fields for _, _, fields in MODIFIED_CATEGORY_RULES))
    if changed_fields - grouped_fields:
        categories.append({"value": "other", "label": "其他改动"})
    if not categories:
        return [{"value": "other", "label": "其他改动"}]
    return categories


def build_change(
    action: str,
    old_row: dict[str, Any] | None,
    new_row: dict[str, Any] | None,
    diffs: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    diffs = diffs or []
    old_date = "" if old_row is None else str(old_row.get("交货日期", "") or "")
    new_date = "" if new_row is None else str(new_row.get("交货日期", "") or "")
    categories = change_categories(action, diffs)
    return {
        "action": action,
        "action_label": ACTION_LABELS[action],
        "delivery_label": delivery_label(old_row, new_row),
        "delivery_filter_label": delivery_filter_label(old_row, new_row),
        "delivery_sort": delivery_sort_value(old_row, new_row),
        "old_delivery_date": old_date,
        "new_delivery_date": new_date,
        "sales_contract": first_value(new_row, old_row, "销售合同"),
        "customer_contract": first_value(new_row, old_row, "客户合同"),
        "customer_name": first_value(new_row, old_row, "客户简称"),
        "product_code": first_value(new_row, old_row, "产品编号"),
        "product_name": first_value(new_row, old_row, "中文品名"),
        "english_name": first_value(new_row, old_row, "英文品名"),
        "quantity_old": "" if old_row is None else str(old_row.get("合同数量", "") or ""),
        "quantity_new": "" if new_row is None else str(new_row.get("合同数量", "") or ""),
        "vendor": first_value(new_row, old_row, "厂商简称"),
        "purchaser": first_value(new_row, old_row, "分配采购员"),
        "old_row_number": "" if old_row is None else int(old_row.get("老采购计划行号", 0) or 0),
        "new_row_number": "" if new_row is None else int(new_row.get("新采购计划行号", 0) or 0),
        "diffs": diffs,
        "diff_fields": "、".join(display_field(diff["field"]) for diff in diffs) if diffs else "整行",
        "diff_summary": format_diff_summary(action, diffs),
        "category_values": "、".join(category["value"] for category in categories),
        "category_labels": "、".join(category["label"] for category in categories),
    }


def format_diff_summary(action: str, diffs: list[dict[str, str]]) -> str:
    if action == "added":
        return "新采购计划新增了这条订单。"
    if action == "deleted":
        return "新采购计划里已经没有这条订单。"
    return "；".join(
        f"{display_field(diff['field'])}：{diff['old'] or '空'} -> {diff['new'] or '空'}"
        for diff in diffs
    )


def compare_purchase_plan_changes(old_plan_path: Path | str, new_plan_path: Path | str) -> dict[str, Any]:
    old_path = Path(old_plan_path)
    new_path = Path(new_plan_path)
    old_df = prepare_purchase_plan(old_path, "老采购计划行号")
    new_df = prepare_purchase_plan(new_path, "新采购计划行号")

    old_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    new_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for _, row in old_df.iterrows():
        item = row.to_dict()
        old_groups[identity(item)].append(item)
    for _, row in new_df.iterrows():
        item = row.to_dict()
        new_groups[identity(item)].append(item)

    changes: list[dict[str, Any]] = []
    unchanged_count = 0
    for key in sorted(set(old_groups) | set(new_groups)):
        old_rows = sorted(old_groups.get(key, []), key=lambda item: sort_row(item, "老采购计划行号"))
        new_rows = sorted(new_groups.get(key, []), key=lambda item: sort_row(item, "新采购计划行号"))
        pair_count = min(len(old_rows), len(new_rows))

        for index in range(pair_count):
            old_row = old_rows[index]
            new_row = new_rows[index]
            diffs = diff_rows(old_row, new_row)
            if diffs:
                changes.append(build_change("modified", old_row, new_row, diffs))
            else:
                unchanged_count += 1

        for new_row in new_rows[pair_count:]:
            changes.append(build_change("added", None, new_row))
        for old_row in old_rows[pair_count:]:
            changes.append(build_change("deleted", old_row, None))

    changes.sort(
        key=lambda item: (
            str(item["delivery_sort"]),
            ACTION_ORDER.get(str(item["action"]), 9),
            str(item["sales_contract"]),
            str(item["customer_contract"]),
            str(item["product_code"]),
            int(item["new_row_number"] or item["old_row_number"] or 0),
        )
    )

    action_counts = Counter(str(item["action"]) for item in changes)
    date_groups = build_date_groups(changes)
    return {
        "old_file_name": old_path.name,
        "new_file_name": new_path.name,
        "old_rows": len(old_df),
        "new_rows": len(new_df),
        "unchanged_rows": unchanged_count,
        "changes": changes,
        "date_groups": date_groups,
        "filters": build_filter_options(changes, date_groups),
        "summary": {
            "total_changes": len(changes),
            "added": int(action_counts.get("added", 0)),
            "deleted": int(action_counts.get("deleted", 0)),
            "modified": int(action_counts.get("modified", 0)),
            "delivery_group_count": len(date_groups),
        },
    }


def build_date_groups(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for item in changes:
        label = str(item.get("delivery_filter_label") or item.get("delivery_label") or "未填交期")
        group = grouped.setdefault(
            label,
            {
                "delivery_label": label,
                "delivery_sort": str(item.get("delivery_sort") or "9999-99-99"),
                "total": 0,
                "added": 0,
                "deleted": 0,
                "modified": 0,
            },
        )
        group["total"] += 1
        action = str(item.get("action") or "")
        if action in {"added", "deleted", "modified"}:
            group[action] += 1
    return sorted(
        grouped.values(),
        key=lambda group: (str(group["delivery_sort"]), str(group["delivery_label"])),
    )


def build_count_options(changes: list[dict[str, Any]], field: str) -> list[dict[str, Any]]:
    counts = Counter(str(item.get(field) or "").strip() for item in changes)
    counts.pop("", None)
    return [
        {"value": value, "label": value, "count": int(count)}
        for value, count in sorted(counts.items(), key=lambda pair: pair[0])
    ]


def build_diff_field_options(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    for item in changes:
        diffs = item.get("diffs") or []
        if diffs:
            counts.update(display_field(str(diff.get("field") or "").strip()) for diff in diffs)
        else:
            counts.update([str(item.get("diff_fields") or "").strip() or "整行"])
    counts.pop("", None)
    return [
        {"value": value, "label": value, "count": int(count)}
        for value, count in sorted(counts.items(), key=lambda pair: pair[0])
    ]


def build_category_options(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for item in changes:
        values = str(item.get("category_values") or "").split("、")
        label_values = str(item.get("category_labels") or "").split("、")
        for value, label in zip(values, label_values):
            value = value.strip()
            label = label.strip()
            if not value:
                continue
            counts[value] += 1
            labels[value] = label or value

    order = ["added", "deleted", "delivery", "quantity", "po", "other"]
    return [
        {"value": value, "label": labels.get(value, value), "count": int(counts[value])}
        for value in sorted(counts, key=lambda item: (order.index(item) if item in order else 99, labels.get(item, item)))
    ]


def build_filter_options(
    changes: list[dict[str, Any]],
    date_groups: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    return {
        "delivery_dates": [
            {
                "value": str(group.get("delivery_label") or ""),
                "label": str(group.get("delivery_label") or ""),
                "count": int(group.get("total") or 0),
            }
            for group in date_groups
            if str(group.get("delivery_label") or "").strip()
        ],
        "vendors": build_count_options(changes, "vendor"),
        "purchasers": build_count_options(changes, "purchaser"),
        "diff_fields": build_diff_field_options(changes),
        "change_categories": build_category_options(changes),
    }


def changes_to_dataframe(result: dict[str, Any]) -> pd.DataFrame:
    rows = []
    for item in result["changes"]:
        rows.append(
            {
                "处理建议": item["action_label"],
                "变动细分": item["category_labels"],
                "涉及交期": item["delivery_label"],
                "原交期": item["old_delivery_date"],
                "新交期": item["new_delivery_date"],
                "差异字段": item["diff_fields"],
                "差异说明": item["diff_summary"],
                "销售合同": item["sales_contract"],
                "客户合同/PO": item["customer_contract"],
                "客户": item["customer_name"],
                "产品编号": item["product_code"],
                "中文品名": item["product_name"],
                "原数量": item["quantity_old"],
                "新数量": item["quantity_new"],
                "厂商简称": item["vendor"],
                "分配采购员": item["purchaser"],
                "老计划行号": item["old_row_number"],
                "新计划行号": item["new_row_number"],
            }
        )
    return pd.DataFrame(rows)


def export_result_workbook(result: dict[str, Any], output_path: Path | str) -> None:
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    summary_rows = [
        ["老采购计划", result["old_file_name"]],
        ["新采购计划", result["new_file_name"]],
        ["老计划行数", result["old_rows"]],
        ["新计划行数", result["new_rows"]],
        ["不变订单行数", result["unchanged_rows"]],
        ["需要处理总行数", result["summary"]["total_changes"]],
        ["新增", result["summary"]["added"]],
        ["删除", result["summary"]["deleted"]],
        ["内容改动", result["summary"]["modified"]],
        ["涉及交期数", result["summary"]["delivery_group_count"]],
    ]
    summary_df = pd.DataFrame(summary_rows, columns=["项目", "结果"])
    date_df = pd.DataFrame(result["date_groups"])
    changes_df = changes_to_dataframe(result)
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="汇总", index=False)
        date_df.to_excel(writer, sheet_name="交期汇总", index=False)
        changes_df.to_excel(writer, sheet_name="变动明细", index=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="比较老采购计划和新采购计划，找出交期、订单和关键字段变动。")
    parser.add_argument("--old-plan", required=True, help="老采购计划 Excel")
    parser.add_argument("--new-plan", required=True, help="新采购计划 Excel")
    parser.add_argument("--output", required=True, help="输出核对结果 xlsx")
    args = parser.parse_args()
    result = compare_purchase_plan_changes(args.old_plan, args.new_plan)
    export_result_workbook(result, args.output)
    print(
        "采购计划变动核对完成："
        f"需要处理 {result['summary']['total_changes']} 行，"
        f"新增 {result['summary']['added']} 行，"
        f"删除 {result['summary']['deleted']} 行，"
        f"内容改动 {result['summary']['modified']} 行。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
