#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

EXCEL_EPOCH = datetime(1899, 12, 30)
IMPORT_VENDORS = {"润植嘉奇", "润植东来", "凝优", "酷景", "震裕", "大不同"}
KINGDEE_REQUIRED_FIELDS = [
    ("销售合同", "单据编号"),
    ("合同日期", "单据日期"),
    ("客户编码", "客户.编码"),
    ("PO Number", "PO Number"),
    ("商品编码", "商品.编码"),
    ("单位", "单位.名称"),
    ("数量", "数量"),
]

PLAN_REQUIRED_COLUMNS = [
    "销售合同",
    "客户合同",
    "合同日期",
    "客户简称",
    "交货日期",
    "合同备注",
    "产品编号",
    "合同数量",
    "中文品名",
    "厂商简称",
]

SALES_COLUMN_CANDIDATES = {
    "row_contract": ["销售合同", "单据编号"],
    "bill_date": ["合同日期", "单据日期"],
    "po_number": ["PO Number", "客户合同"],
    "customer_code": ["客户编码", "客户.编码"],
    "customer_name": ["客户编号", "客户名称", "客户.名称"],
    "delivery_date": ["交货日期"],
    "body_delivery_date": ["交货日期（表体）", "交货日期表体"],
    "remark": ["单据备注", "合同备注"],
    "product_code": ["商品编码", "商品.编码"],
    "product_name": ["商品名称", "商品.名称"],
    "quantity": ["数量", "合同数量"],
    "unit": ["单位", "单位.名称"],
    "audit_status": ["审核状态"],
    "stock_status": ["出库状态"],
    "close_status": ["关闭状态"],
    "payment_status": ["订单收款状态"],
    "salesperson": ["业务员"],
}

COMPARE_FIELDS = [
    ("合同日期", "bill_date", "date"),
    ("客户编码", "customer_code", "text"),
    ("客户名称", "customer_name", "text"),
    ("交货日期", "delivery_date", "date"),
    ("PO Number", "po_number", "text"),
    ("单据备注", "remark", "multiline"),
    ("商品编码", "product_code", "code"),
    ("商品名称", "product_name", "text"),
    ("单位", "unit", "text"),
    ("数量", "quantity", "number"),
    ("交货日期表体", "body_delivery_date", "date"),
]

ISSUE_COLUMNS = [
    "处理建议",
    "问题说明",
    "导入文件",
    "采购计划行号",
    "销售订单行号",
    "销售合同",
    "PO Number",
    "商品编码",
    "商品名称",
    "客户名称",
    "当前_合同日期",
    "应改为_合同日期",
    "当前_客户编码",
    "应改为_客户编码",
    "当前_客户名称",
    "应改为_客户名称",
    "当前_交货日期",
    "应改为_交货日期",
    "当前_PO Number",
    "应改为_PO Number",
    "当前_单据备注",
    "应改为_单据备注",
    "当前_商品编码",
    "应改为_商品编码",
    "当前_商品名称",
    "应改为_商品名称",
    "当前_单位",
    "应改为_单位",
    "当前_数量",
    "应改为_数量",
    "当前_交货日期表体",
    "应改为_交货日期表体",
    "审核状态",
    "出库状态",
    "关闭状态",
    "订单收款状态",
]

DIFF_COLUMNS = [
    "差异字段",
    "当前值",
    "应改为",
    "销售合同",
    "PO Number",
    "商品编码",
    "导入文件",
    "采购计划行号",
    "销售订单行号",
]


def load_order_import_helpers():
    script_path = Path(__file__).with_name("订单导入.py")
    spec = importlib.util.spec_from_file_location("kingdee_order_import_helpers", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法读取订单导入脚本：{script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.match_codes, module.keep_leading_zeros


MATCH_CODES, KEEP_LEADING_ZEROS = load_order_import_helpers()


def normalize_text(value: Any) -> str:
    if pd.isna(value):
        return ""
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, ".15g")
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if re.fullmatch(r"-?\d+\.0+", text):
        return text.split(".", 1)[0]
    return text


def normalize_multiline(value: Any) -> str:
    text = normalize_text(value)
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def normalize_date(value: Any) -> str:
    if pd.isna(value):
        return ""
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")

    text = normalize_text(value)
    if not text:
        return ""
    if re.fullmatch(r"\d+(\.\d+)?", text):
        number = float(text)
        if number.is_integer() and 30000 <= number <= 60000:
            return (EXCEL_EPOCH + timedelta(days=number)).strftime("%Y-%m-%d")

    parsed = pd.to_datetime(text, errors="coerce")
    if pd.notna(parsed):
        return parsed.strftime("%Y-%m-%d")
    return text


def normalize_number(value: Any) -> str:
    if pd.isna(value):
        return ""
    text = normalize_text(value).replace(",", "")
    number = pd.to_numeric(text, errors="coerce")
    if pd.notna(number):
        if float(number).is_integer():
            return str(int(number))
        return format(float(number), ".15g")
    return normalize_text(value)


def normalize_code(value: Any) -> str:
    text = normalize_text(value)
    if not text:
        return ""
    text = text.split("（", 1)[0].split("(", 1)[0].strip()
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    return text


def normalized(value: Any, kind: str) -> str:
    if kind == "date":
        return normalize_date(value)
    if kind == "number":
        return normalize_number(value)
    if kind == "code":
        return normalize_code(value)
    if kind == "multiline":
        return normalize_multiline(value)
    return normalize_text(value)


def require_columns(df: pd.DataFrame, columns: list[str], label: str) -> None:
    missing = [column for column in columns if column not in df.columns]
    if missing:
        raise ValueError(f"{label}缺少列：{', '.join(missing)}")


def first_existing_column(df: pd.DataFrame, candidates: list[str], label: str) -> str:
    for column in candidates:
        if column in df.columns:
            return column
    raise ValueError(f"销售订单引出表缺少列：{label}（可接受：{', '.join(candidates)}）")


def read_purchase_plan(path: Path) -> pd.DataFrame:
    df = pd.read_excel(path, dtype={"产品编号": str})
    require_columns(df, PLAN_REQUIRED_COLUMNS, "采购计划")
    df = df.copy()
    df["采购计划行号"] = df.index + 2
    df["厂商简称"] = df["厂商简称"].fillna("Na").map(normalize_text)
    return df


def import_bucket(row: pd.Series) -> str:
    vendor = normalize_text(row.get("厂商简称"))
    if vendor in IMPORT_VENDORS:
        return "订单导入"
    return ""


def is_kh_order(row: pd.Series) -> bool:
    customer = normalize_text(row.get("客户简称")).upper()
    contract = normalize_text(row.get("销售合同")).upper()
    return "KH" in customer or "KH" in contract


def zero_quantity(value: Any) -> bool:
    quantity = normalize_number(value)
    if quantity == "":
        return False
    number = pd.to_numeric(quantity, errors="coerce")
    return bool(pd.notna(number) and float(number) == 0)


def expected_record(row: pd.Series, bucket: str) -> dict[str, Any]:
    product_code = KEEP_LEADING_ZEROS(row["产品编号"])
    product_code = normalize_code(product_code)
    customer_name = normalize_text(row["客户简称"])
    delivery_date = normalize_date(row["交货日期"])
    quantity = normalize_number(row["合同数量"])
    return {
        "导入文件": bucket,
        "采购计划行号": int(row["采购计划行号"]),
        "销售合同": normalize_text(row["销售合同"]),
        "合同日期": normalize_date(row["合同日期"]),
        "客户编码": normalize_text(MATCH_CODES(customer_name)),
        "客户名称": customer_name,
        "交货日期": delivery_date,
        "PO Number": normalize_text(row["客户合同"]),
        "单据备注": normalize_multiline(row["合同备注"]),
        "商品编码": product_code,
        "商品名称": normalize_text(row["中文品名"]),
        "单位": "个",
        "数量": quantity,
        "交货日期表体": delivery_date,
        "币别": "人民币",
        "含税单价": "1",
        "厂商简称": normalize_text(row["厂商简称"]),
        "原产品编号": normalize_text(row["产品编号"]),
    }


def missing_kingdee_required_fields(record: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for field, label in KINGDEE_REQUIRED_FIELDS:
        if not normalize_text(record.get(field, "")):
            missing.append(label)
    return missing


def ignored_record(row: pd.Series, reason: str, bucket: str = "", rendered: dict[str, Any] | None = None) -> dict[str, Any]:
    rendered = rendered or {}
    return {
        "采购计划行号": int(row["采购计划行号"]),
        "忽略原因": reason,
        "导入文件": bucket,
        "销售合同": normalize_text(row.get("销售合同")),
        "客户合同": normalize_text(row.get("客户合同")),
        "产品编号": normalize_text(row.get("产品编号")),
        "合同数量": normalize_number(row.get("合同数量")),
        "客户简称": normalize_text(row.get("客户简称")),
        "客户编码": normalize_text(rendered.get("客户编码", "")),
        "厂商简称": normalize_text(row.get("厂商简称")),
        "中文品名": normalize_text(row.get("中文品名")),
    }


def build_expected_orders(plan_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    expected: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []

    for _, row in plan_df.iterrows():
        bucket = import_bucket(row)
        reason = ""
        vendor = normalize_text(row.get("厂商简称"))
        is_kh = is_kh_order(row)
        if vendor == "Na":
            reason = "厂商简称为空/Na，不属于导入金蝶厂商范围"
        elif vendor in IMPORT_VENDORS and is_kh:
            reason = "客户简称或销售合同包含 KH，不导入金蝶"
        elif not bucket:
            reason = "厂商简称不在导入金蝶厂商范围"
        elif zero_quantity(row["合同数量"]):
            reason = "合同数量为 0，订单导入脚本会过滤"

        if reason:
            ignored.append(ignored_record(row, reason, bucket))
            continue

        rendered = expected_record(row, bucket)
        missing_required = missing_kingdee_required_fields(rendered)
        if missing_required:
            ignored.append(
                ignored_record(
                    row,
                    "金蝶必填字段为空：" + "、".join(missing_required),
                    bucket,
                    rendered,
                )
            )
            continue

        expected.append(rendered)

    return pd.DataFrame(expected), pd.DataFrame(ignored)


def read_sales_export(path: Path) -> pd.DataFrame:
    raw = pd.read_excel(path, dtype=object)
    columns = {key: first_existing_column(raw, candidates, key) for key, candidates in SALES_COLUMN_CANDIDATES.items() if any(candidate in raw.columns for candidate in candidates)}
    required_keys = ["row_contract", "bill_date", "po_number", "customer_code", "customer_name", "delivery_date", "product_code", "product_name", "quantity"]
    missing = [key for key in required_keys if key not in columns]
    if missing:
        labels = ["/".join(SALES_COLUMN_CANDIDATES[key]) for key in missing]
        raise ValueError(f"销售订单引出表缺少必要列：{', '.join(labels)}")

    records: list[dict[str, Any]] = []
    for index, row in raw.iterrows():
        record = {"销售订单行号": index + 2}
        for key, candidates in SALES_COLUMN_CANDIDATES.items():
            column = columns.get(key)
            record[key] = row[column] if column else ""
        records.append(
            {
                "销售订单行号": record["销售订单行号"],
                "销售合同": normalize_text(record["row_contract"]),
                "合同日期": normalize_date(record["bill_date"]),
                "客户编码": normalize_text(record["customer_code"]),
                "客户名称": normalize_text(record["customer_name"]),
                "交货日期": normalize_date(record["delivery_date"]),
                "PO Number": normalize_text(record["po_number"]),
                "单据备注": normalize_multiline(record["remark"]),
                "商品编码": normalize_code(record["product_code"]),
                "商品名称": normalize_text(record["product_name"]),
                "单位": normalize_text(record["unit"]),
                "数量": normalize_number(record["quantity"]),
                "交货日期表体": normalize_date(record["body_delivery_date"]),
                "业务员": normalize_text(record["salesperson"]),
                "审核状态": normalize_text(record["audit_status"]),
                "出库状态": normalize_text(record["stock_status"]),
                "关闭状态": normalize_text(record["close_status"]),
                "订单收款状态": normalize_text(record["payment_status"]),
            }
        )

    return pd.DataFrame(records)


def compare_value(row: dict[str, Any], field: str) -> str:
    return normalize_text(row.get(field, ""))


def base_key(row: dict[str, Any]) -> tuple[str, str]:
    return compare_value(row, "销售合同"), normalize_code(row.get("商品编码", ""))


def full_signature(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(compare_value(row, field_name) for field_name, _source_key, _kind in COMPARE_FIELDS)


def field_diffs(expected: dict[str, Any], current: dict[str, Any]) -> list[tuple[str, str, str]]:
    diffs: list[tuple[str, str, str]] = []
    for field_name, _source_key, _kind in COMPARE_FIELDS:
        expected_value = compare_value(expected, field_name)
        current_value = compare_value(current, field_name)
        if expected_value != current_value:
            diffs.append((field_name, current_value, expected_value))
    return diffs


def issue_record(
    action: str,
    expected: dict[str, Any] | None,
    current: dict[str, Any] | None,
    diffs: list[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    expected = expected or {}
    current = current or {}
    diffs = diffs or []

    if action == "修改现有行":
        issue_text = "字段不一致：" + "、".join(field for field, _old, _new in diffs)
    elif action == "需新增行":
        issue_text = "金蝶销售订单引出表中没有这条应导入记录"
    else:
        issue_text = "同一销售合同内，金蝶有记录但本次订单导入范围中没有"

    def expected_value(field: str) -> str:
        return compare_value(expected, field)

    def current_value(field: str) -> str:
        return compare_value(current, field)

    sales_contract = expected_value("销售合同") or current_value("销售合同")
    po_number = expected_value("PO Number") or current_value("PO Number")
    product_code = expected_value("商品编码") or current_value("商品编码")
    product_name = expected_value("商品名称") or current_value("商品名称")
    customer_name = expected_value("客户名称") or current_value("客户名称")

    record = {
        "处理建议": action,
        "问题说明": issue_text,
        "导入文件": expected.get("导入文件", ""),
        "采购计划行号": expected.get("采购计划行号", ""),
        "销售订单行号": current.get("销售订单行号", ""),
        "销售合同": sales_contract,
        "PO Number": po_number,
        "商品编码": product_code,
        "商品名称": product_name,
        "客户名称": customer_name,
        "审核状态": current.get("审核状态", ""),
        "出库状态": current.get("出库状态", ""),
        "关闭状态": current.get("关闭状态", ""),
        "订单收款状态": current.get("订单收款状态", ""),
    }

    for field_name, _source_key, _kind in COMPARE_FIELDS:
        record[f"当前_{field_name}"] = current_value(field_name)
        record[f"应改为_{field_name}"] = expected_value(field_name)

    return {column: record.get(column, "") for column in ISSUE_COLUMNS}


def diff_records(
    expected: dict[str, Any],
    current: dict[str, Any],
    diffs: list[tuple[str, str, str]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for field_name, current_value, expected_value in diffs:
        rows.append(
            {
                "差异字段": field_name,
                "当前值": current_value,
                "应改为": expected_value,
                "销售合同": compare_value(expected, "销售合同") or compare_value(current, "销售合同"),
                "PO Number": compare_value(expected, "PO Number") or compare_value(current, "PO Number"),
                "商品编码": compare_value(expected, "商品编码") or compare_value(current, "商品编码"),
                "导入文件": expected.get("导入文件", ""),
                "采购计划行号": expected.get("采购计划行号", ""),
                "销售订单行号": current.get("销售订单行号", ""),
            }
        )
    return rows


def best_pair(expected_rows: list[dict[str, Any]], current_rows: list[dict[str, Any]]) -> tuple[int, int, list[tuple[str, str, str]]]:
    best: tuple[int, int, list[tuple[str, str, str]]] | None = None
    best_score: tuple[int, int, int] | None = None
    for expected_index, expected in enumerate(expected_rows):
        for current_index, current in enumerate(current_rows):
            diffs = field_diffs(expected, current)
            score = (
                len(diffs),
                abs(int(expected.get("采购计划行号", 0) or 0) - int(current.get("销售订单行号", 0) or 0)),
                expected_index + current_index,
            )
            if best_score is None or score < best_score:
                best_score = score
                best = (expected_index, current_index, diffs)
    if best is None:
        raise RuntimeError("无法配对差异行。")
    return best


def build_comparison(expected_df: pd.DataFrame, sales_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, int]:
    if expected_df.empty:
        raise ValueError("按订单导入脚本规则筛选后没有应导入记录。")

    expected_contracts = set(expected_df["销售合同"].map(normalize_text))
    sales_scope_df = sales_df[sales_df["销售合同"].isin(expected_contracts)].copy().reset_index(drop=True)

    expected_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    current_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for _, row in expected_df.iterrows():
        expected_groups[base_key(row.to_dict())].append(row.to_dict())
    for _, row in sales_scope_df.iterrows():
        current_groups[base_key(row.to_dict())].append(row.to_dict())

    issue_rows: list[dict[str, Any]] = []
    diff_rows: list[dict[str, Any]] = []
    exact_match_count = 0

    for key in sorted(set(expected_groups) | set(current_groups)):
        expected_rows = list(expected_groups.get(key, []))
        current_rows = list(current_groups.get(key, []))

        expected_by_signature: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        current_by_signature: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        for row in expected_rows:
            expected_by_signature[full_signature(row)].append(row)
        for row in current_rows:
            current_by_signature[full_signature(row)].append(row)

        remaining_expected: list[dict[str, Any]] = []
        remaining_current: list[dict[str, Any]] = []
        for signature in sorted(set(expected_by_signature) | set(current_by_signature)):
            expected_bucket = expected_by_signature.get(signature, [])
            current_bucket = current_by_signature.get(signature, [])
            matched_count = min(len(expected_bucket), len(current_bucket))
            exact_match_count += matched_count
            remaining_expected.extend(expected_bucket[matched_count:])
            remaining_current.extend(current_bucket[matched_count:])

        while remaining_expected and remaining_current:
            expected_index, current_index, diffs = best_pair(remaining_expected, remaining_current)
            expected = remaining_expected.pop(expected_index)
            current = remaining_current.pop(current_index)
            if diffs:
                issue_rows.append(issue_record("修改现有行", expected, current, diffs))
                diff_rows.extend(diff_records(expected, current, diffs))
            else:
                exact_match_count += 1

        for expected in sorted(remaining_expected, key=lambda item: (compare_value(item, "销售合同"), int(item.get("采购计划行号", 0) or 0))):
            issue_rows.append(issue_record("需新增行", expected, None))

        for current in sorted(remaining_current, key=lambda item: (compare_value(item, "销售合同"), int(item.get("销售订单行号", 0) or 0))):
            issue_rows.append(issue_record("建议删除或核实", None, current))

    issue_df = pd.DataFrame(issue_rows, columns=ISSUE_COLUMNS)
    if not issue_df.empty:
        action_order = {"修改现有行": 0, "需新增行": 1, "建议删除或核实": 2}
        issue_df["_排序"] = issue_df["处理建议"].map(action_order).fillna(9)
        issue_df = issue_df.sort_values(
            by=["_排序", "销售合同", "商品编码", "采购计划行号", "销售订单行号"],
            kind="stable",
        ).drop(columns="_排序").reset_index(drop=True)

    diff_df = pd.DataFrame(diff_rows, columns=DIFF_COLUMNS)
    return issue_df, diff_df, sales_scope_df, exact_match_count


def build_summary(
    purchase_path: Path,
    sales_path: Path,
    plan_df: pd.DataFrame,
    expected_df: pd.DataFrame,
    ignored_df: pd.DataFrame,
    sales_df: pd.DataFrame,
    sales_scope_df: pd.DataFrame,
    issue_df: pd.DataFrame,
    diff_df: pd.DataFrame,
    exact_match_count: int,
) -> pd.DataFrame:
    counts = issue_df["处理建议"].value_counts() if not issue_df.empty else Counter()
    invalid_required_count = 0
    if not ignored_df.empty and "忽略原因" in ignored_df.columns:
        invalid_required_count = int(ignored_df["忽略原因"].astype(str).str.startswith("金蝶必填字段为空").sum())
    import_vendor_rows = len(expected_df) + invalid_required_count
    return pd.DataFrame(
        [
            ["采购计划文件", str(purchase_path)],
            ["金蝶销售订单引出表", str(sales_path)],
            ["采购计划总行数", len(plan_df)],
            ["导入金蝶厂商非 KH 非零行数", import_vendor_rows],
            ["金蝶必填字段为空行数", invalid_required_count],
            ["按导入条件可核对行数", len(expected_df)],
            ["未纳入订单导入范围行数", len(ignored_df)],
            ["金蝶销售订单引出总行数", len(sales_df)],
            ["本次核对范围内金蝶行数", len(sales_scope_df)],
            ["完全一致行数", exact_match_count],
            ["需要处理总行数", len(issue_df)],
            ["修改现有行", int(counts.get("修改现有行", 0))],
            ["需新增行", int(counts.get("需新增行", 0))],
            ["建议删除或核实", int(counts.get("建议删除或核实", 0))],
            ["字段级差异数", len(diff_df)],
            ["核对范围说明", "只按订单导入脚本 filtered_df 的 6 个厂商生成明细，并排除客户简称或销售合同包含 KH 和金蝶必填字段为空的行"],
            ["匹配规则", "优先按 销售合同+商品编码 配对；PO、交期、数量、备注等作为字段差异输出"],
        ],
        columns=["项目", "结果"],
    )


def autosize_and_style(output_path: Path) -> None:
    try:
        from openpyxl import load_workbook
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter
    except Exception:
        return

    workbook = load_workbook(output_path)
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    action_fills = {
        "修改现有行": PatternFill("solid", fgColor="FFF2CC"),
        "需新增行": PatternFill("solid", fgColor="DDEBF7"),
        "建议删除或核实": PatternFill("solid", fgColor="FCE4D6"),
    }

    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        if sheet.max_row >= 1 and sheet.max_column >= 1:
            sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
        for column_cells in sheet.columns:
            column_letter = get_column_letter(column_cells[0].column)
            max_length = 0
            for cell in column_cells:
                value = "" if cell.value is None else str(cell.value)
                display_length = sum(2 if ord(char) > 127 else 1 for char in value)
                max_length = max(max_length, min(display_length, 80))
            sheet.column_dimensions[column_letter].width = min(max(max_length + 2, 10), 42)
        if sheet.title == "销售订单需处理":
            for row_number in range(2, sheet.max_row + 1):
                action = sheet.cell(row=row_number, column=1).value
                fill = action_fills.get(action)
                if not fill:
                    continue
                for column_number in range(1, sheet.max_column + 1):
                    sheet.cell(row=row_number, column=column_number).fill = fill

    workbook.save(output_path)


def reconcile_order_update(purchase_plan_path: str | Path, sales_order_export_path: str | Path, output_path: str | Path) -> dict[str, Any]:
    purchase_path = Path(purchase_plan_path)
    sales_path = Path(sales_order_export_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    plan_df = read_purchase_plan(purchase_path)
    expected_df, ignored_df = build_expected_orders(plan_df)
    sales_df = read_sales_export(sales_path)
    issue_df, diff_df, sales_scope_df, exact_match_count = build_comparison(expected_df, sales_df)
    summary_df = build_summary(
        purchase_path,
        sales_path,
        plan_df,
        expected_df,
        ignored_df,
        sales_df,
        sales_scope_df,
        issue_df,
        diff_df,
        exact_match_count,
    )

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="汇总", index=False)
        issue_df.to_excel(writer, sheet_name="销售订单需处理", index=False)
        diff_df.to_excel(writer, sheet_name="字段差异明细", index=False)
        expected_df.to_excel(writer, sheet_name="按导入格式应有明细", index=False)
        sales_scope_df.to_excel(writer, sheet_name="金蝶核对范围", index=False)
        ignored_df.to_excel(writer, sheet_name="未纳入导入范围", index=False)

    autosize_and_style(output_path)

    counts = issue_df["处理建议"].value_counts() if not issue_df.empty else Counter()
    return {
        "expected_rows": len(expected_df),
        "sales_scope_rows": len(sales_scope_df),
        "exact_match_rows": exact_match_count,
        "issue_rows": len(issue_df),
        "modify_rows": int(counts.get("修改现有行", 0)),
        "add_rows": int(counts.get("需新增行", 0)),
        "delete_rows": int(counts.get("建议删除或核实", 0)),
        "output_path": str(output_path),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="核对采购计划按订单导入格式生成的应有销售订单，与金蝶销售订单引出表的详细差异。")
    parser.add_argument("--purchase-plan", required=True, help="采购计划 Excel 文件")
    parser.add_argument("--sales-export", required=True, help="金蝶销售订单引出列表 Excel 文件")
    parser.add_argument("--output", required=True, help="输出核对结果 Excel 文件")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    result = reconcile_order_update(args.purchase_plan, args.sales_export, args.output)
    print("finish!")
    for key, value in result.items():
        print(f"{key}: {value}")


if __name__ == "__main__":
    main()
