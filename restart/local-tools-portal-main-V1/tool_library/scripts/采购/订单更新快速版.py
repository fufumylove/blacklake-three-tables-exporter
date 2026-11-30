#!/usr/bin/env python3
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pandas as pd

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    TK_AVAILABLE = True
except ImportError:
    TK_AVAILABLE = False

    class _TkStubModule:
        Widget = object
        Tk = object
        StringVar = object
        Listbox = object
        EXTENDED = "extended"
        END = "end"

    class _TtkStubModule:
        LabelFrame = object
        Frame = object
        Scrollbar = object
        Entry = object
        Button = object
        Label = object
        Style = object

    tk = _TkStubModule()
    filedialog = None
    messagebox = None
    ttk = _TtkStubModule()

XML_NS = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
TEXT_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
EXCEL_EPOCH = datetime(1899, 12, 30)

COMPARE_FIELDS = ["交货日期", "销售合同", "客户合同", "产品编号", "合同数量"]
BASE_FIELDS = ["销售合同", "客户合同", "产品编号"]
PLAN_REQUIRED_COLUMNS = ["交货日期", "销售合同", "客户合同", "产品编号", "合同数量", "分配采购员", "厂商简称"]
SHIP_REQUIRED_COLUMNS = ["销售合同", "客户合同", "产品编号", "合同数量"]
PLAN_CONTEXT_COLUMNS = ["客户简称", "中文品名", "分配采购员", "厂商简称"]
SHIP_CONTEXT_COLUMNS = ["订单状态", "客户简称", "中文品名", "备注"]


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
    text = str(value).strip()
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


def validate_columns(df: pd.DataFrame, columns: list[str], file_label: str) -> None:
    missing = [column for column in columns if column not in df.columns]
    if missing:
        raise ValueError(f"{file_label} 缺少列：{', '.join(missing)}")


def excel_column_to_index(cell_ref: str) -> int:
    match = re.match(r"([A-Z]+)(\d+)", cell_ref)
    if not match:
        raise ValueError(f"无法识别单元格坐标：{cell_ref}")
    number = 0
    for char in match.group(1):
        number = number * 26 + ord(char) - 64
    return number - 1


def read_shared_strings(zip_file: ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zip_file.namelist():
        return []
    root = ET.fromstring(zip_file.read("xl/sharedStrings.xml"))
    values: list[str] = []
    for item in root.findall("a:si", XML_NS):
        text = "".join(node.text or "" for node in item.iter(f"{TEXT_NS}t"))
        values.append(text)
    return values


def first_sheet_path(zip_file: ZipFile) -> str:
    workbook = ET.fromstring(zip_file.read("xl/workbook.xml"))
    rels = ET.fromstring(zip_file.read("xl/_rels/workbook.xml.rels"))
    rel_map = {
        rel.attrib["Id"]: rel.attrib["Target"]
        for rel in rels.findall("{http://schemas.openxmlformats.org/package/2006/relationships}Relationship")
    }
    first_sheet = workbook.find("a:sheets/a:sheet", XML_NS)
    if first_sheet is None:
        raise ValueError("工作簿中没有找到工作表。")
    rel_id = first_sheet.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]
    target = rel_map[rel_id]
    return target if target.startswith("xl/") else f"xl/{target}"


def read_xlsx_loosely(path: Path, row_number_name: str) -> pd.DataFrame:
    with ZipFile(path) as zip_file:
        shared_strings = read_shared_strings(zip_file)
        sheet_root = ET.fromstring(zip_file.read(first_sheet_path(zip_file)))
        rows = sheet_root.find("a:sheetData", XML_NS)
        if rows is None:
            raise ValueError("工作表中没有数据。")

        parsed_rows: list[tuple[int, dict[int, str]]] = []
        for row in rows.findall("a:row", XML_NS):
            row_number = int(row.attrib["r"])
            values: dict[int, str] = {}
            for cell in row.findall("a:c", XML_NS):
                column_index = excel_column_to_index(cell.attrib["r"])
                cell_type = cell.attrib.get("t")
                value_node = cell.find("a:v", XML_NS)
                inline_node = cell.find("a:is", XML_NS)
                if cell_type == "s" and value_node is not None:
                    value = shared_strings[int(value_node.text)]
                elif cell_type == "inlineStr" and inline_node is not None:
                    value = "".join(node.text or "" for node in inline_node.iter(f"{TEXT_NS}t"))
                elif value_node is not None and value_node.text is not None:
                    value = value_node.text
                else:
                    value = ""
                values[column_index] = value
            parsed_rows.append((row_number, values))

    if not parsed_rows:
        raise ValueError("工作表为空。")

    _, header_map = parsed_rows[0]
    max_index = max(header_map)
    headers = [header_map.get(index, "") for index in range(max_index + 1)]
    records: list[dict[str, Any]] = []
    for row_number, values in parsed_rows[1:]:
        record = {row_number_name: row_number}
        for index, header in enumerate(headers):
            if header:
                record[header] = values.get(index, "")
        if any(str(value).strip() for key, value in record.items() if key != row_number_name):
            records.append(record)
    return pd.DataFrame(records)


def read_excel_with_row_numbers(path: Path, row_number_name: str) -> pd.DataFrame:
    try:
        df = pd.read_excel(path, dtype=object)
        df[row_number_name] = df.index + 2
        return df
    except Exception:
        if path.suffix.lower() == ".xlsx":
            return read_xlsx_loosely(path, row_number_name)
        raise


def standardize_shipment_date_column(df: pd.DataFrame) -> pd.DataFrame:
    if "交货日期" in df.columns:
        return df
    if "进仓日期" in df.columns:
        renamed = df.copy()
        renamed["交货日期"] = renamed["进仓日期"]
        return renamed
    raise ValueError("出货明细缺少列：交货日期（也未找到可替代的进仓日期）")


def prepare_purchase_plan(path: Path) -> pd.DataFrame:
    df = read_excel_with_row_numbers(path, "采购计划行号")
    validate_columns(df, PLAN_REQUIRED_COLUMNS, "采购计划")
    df = df.copy()
    for field in COMPARE_FIELDS:
        if field == "交货日期":
            df[field] = df[field].map(normalize_date)
        else:
            df[field] = df[field].map(normalize_text)
    for column in PLAN_CONTEXT_COLUMNS:
        if column in df.columns:
            df[column] = df[column].map(normalize_text)
    return df


def prepare_shipment(path: Path) -> pd.DataFrame:
    df = read_excel_with_row_numbers(path, "出货明细行号")
    df = standardize_shipment_date_column(df)
    validate_columns(df, ["交货日期", *SHIP_REQUIRED_COLUMNS], "出货明细")
    df = df.copy()
    for field in COMPARE_FIELDS:
        if field == "交货日期":
            df[field] = df[field].map(normalize_date)
        else:
            df[field] = df[field].map(normalize_text)
    for column in SHIP_CONTEXT_COLUMNS:
        if column in df.columns:
            df[column] = df[column].map(normalize_text)
    return df


def filter_purchase_plan(df: pd.DataFrame, purchasers: list[str], vendors: list[str]) -> pd.DataFrame:
    filtered = df.copy()
    if purchasers:
        filtered = filtered[filtered["分配采购员"].isin(purchasers)]
    if vendors:
        filtered = filtered[filtered["厂商简称"].isin(vendors)]
    return filtered.reset_index(drop=True)


def load_filter_options(path: Path) -> tuple[list[str], list[str]]:
    df = prepare_purchase_plan(path)
    purchasers = sorted(
        value for value in df["分配采购员"].dropna().astype(str).str.strip().unique() if value and value.lower() != "nan"
    )
    vendors = sorted(
        value for value in df["厂商简称"].dropna().astype(str).str.strip().unique() if value and value.lower() != "nan"
    )
    return purchasers, vendors


def shipment_scope_from_plan(ship_df: pd.DataFrame, plan_df: pd.DataFrame) -> pd.DataFrame:
    if plan_df.empty:
        return ship_df.iloc[0:0].copy()
    base_keys = {tuple(row[field] for field in BASE_FIELDS) for _, row in plan_df.iterrows()}
    mask = ship_df.apply(lambda row: tuple(row[field] for field in BASE_FIELDS) in base_keys, axis=1)
    return ship_df[mask].copy().reset_index(drop=True)


def full_key(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(row[field]) for field in COMPARE_FIELDS)


def sort_key_for_pairing(row: dict[str, Any], row_number_field: str) -> tuple[str, str, int]:
    date_value = str(row.get("交货日期", ""))
    qty_value = str(row.get("合同数量", ""))
    row_number = int(row.get(row_number_field, 0) or 0)
    return (date_value, qty_value, row_number)


def build_issue_text(ship_item: dict[str, Any] | None, plan_item: dict[str, Any] | None) -> str:
    if ship_item is not None and plan_item is not None:
        diff_fields = [field for field in COMPARE_FIELDS if ship_item.get(field, "") != plan_item.get(field, "")]
        return "字段不一致：" + "、".join(diff_fields)
    if plan_item is not None:
        return "出货明细缺少这条记录"
    return "出货明细存在采购计划中没有的记录"


def context_value(plan_item: dict[str, Any] | None, ship_item: dict[str, Any] | None, field: str) -> str:
    if plan_item and field in plan_item and str(plan_item[field]).strip():
        return str(plan_item[field])
    if ship_item and field in ship_item and str(ship_item[field]).strip():
        return str(ship_item[field])
    return ""


def build_result_record(plan_item: dict[str, Any] | None, ship_item: dict[str, Any] | None, action: str) -> dict[str, Any]:
    return {
        "处理建议": action,
        "问题说明": build_issue_text(ship_item, plan_item),
        "采购计划行号": "" if plan_item is None else int(plan_item["采购计划行号"]),
        "出货明细行号": "" if ship_item is None else int(ship_item["出货明细行号"]),
        "分配采购员": context_value(plan_item, ship_item, "分配采购员"),
        "厂商简称": context_value(plan_item, ship_item, "厂商简称"),
        "客户简称": context_value(plan_item, ship_item, "客户简称"),
        "中文品名": context_value(plan_item, ship_item, "中文品名"),
        "当前_交货日期": "" if ship_item is None else ship_item["交货日期"],
        "应改为_交货日期": "" if plan_item is None else plan_item["交货日期"],
        "当前_销售合同": "" if ship_item is None else ship_item["销售合同"],
        "应改为_销售合同": "" if plan_item is None else plan_item["销售合同"],
        "当前_客户合同": "" if ship_item is None else ship_item["客户合同"],
        "应改为_客户合同": "" if plan_item is None else plan_item["客户合同"],
        "当前_产品编号": "" if ship_item is None else ship_item["产品编号"],
        "应改为_产品编号": "" if plan_item is None else plan_item["产品编号"],
        "当前_合同数量": "" if ship_item is None else ship_item["合同数量"],
        "应改为_合同数量": "" if plan_item is None else plan_item["合同数量"],
        "出货明细_订单状态": context_value(None, ship_item, "订单状态"),
        "出货明细_备注": context_value(None, ship_item, "备注"),
    }


def build_result_dataframe(plan_df: pd.DataFrame, ship_scope_df: pd.DataFrame) -> pd.DataFrame:
    plan_groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    ship_groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)

    for _, row in plan_df.iterrows():
        plan_groups[tuple(row[field] for field in BASE_FIELDS)].append(row.to_dict())
    for _, row in ship_scope_df.iterrows():
        ship_groups[tuple(row[field] for field in BASE_FIELDS)].append(row.to_dict())

    records: list[dict[str, Any]] = []
    all_base_keys = sorted(set(plan_groups) | set(ship_groups))
    for base_key in all_base_keys:
        plan_items = plan_groups.get(base_key, [])
        ship_items = ship_groups.get(base_key, [])
        plan_counter = Counter(full_key(item) for item in plan_items)
        ship_counter = Counter(full_key(item) for item in ship_items)

        if plan_counter == ship_counter:
            continue

        plan_lookup: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        ship_lookup: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        for item in plan_items:
            plan_lookup[full_key(item)].append(item)
        for item in ship_items:
            ship_lookup[full_key(item)].append(item)

        plan_only_rows: list[dict[str, Any]] = []
        ship_only_rows: list[dict[str, Any]] = []

        for key, count in (plan_counter - ship_counter).items():
            for _ in range(count):
                plan_only_rows.append(plan_lookup[key].pop(0))
        for key, count in (ship_counter - plan_counter).items():
            for _ in range(count):
                ship_only_rows.append(ship_lookup[key].pop(0))

        plan_only_rows.sort(key=lambda item: sort_key_for_pairing(item, "采购计划行号"))
        ship_only_rows.sort(key=lambda item: sort_key_for_pairing(item, "出货明细行号"))

        pair_count = min(len(plan_only_rows), len(ship_only_rows))
        for index in range(pair_count):
            records.append(build_result_record(plan_only_rows[index], ship_only_rows[index], "修改现有行"))
        for plan_item in plan_only_rows[pair_count:]:
            records.append(build_result_record(plan_item, None, "需新增行"))
        for ship_item in ship_only_rows[pair_count:]:
            records.append(build_result_record(None, ship_item, "建议删除或核实"))

    columns = [
        "处理建议",
        "问题说明",
        "采购计划行号",
        "出货明细行号",
        "分配采购员",
        "厂商简称",
        "客户简称",
        "中文品名",
        "当前_交货日期",
        "应改为_交货日期",
        "当前_销售合同",
        "应改为_销售合同",
        "当前_客户合同",
        "应改为_客户合同",
        "当前_产品编号",
        "应改为_产品编号",
        "当前_合同数量",
        "应改为_合同数量",
        "出货明细_订单状态",
        "出货明细_备注",
    ]
    result_df = pd.DataFrame(records, columns=columns)
    if result_df.empty:
        return result_df

    action_order = {"修改现有行": 0, "需新增行": 1, "建议删除或核实": 2}
    result_df["_排序"] = result_df["处理建议"].map(action_order).fillna(9)
    result_df = result_df.sort_values(
        by=["_排序", "应改为_销售合同", "当前_销售合同", "应改为_产品编号", "当前_产品编号", "采购计划行号", "出货明细行号"],
        kind="stable",
    ).drop(columns="_排序")
    return result_df.reset_index(drop=True)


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
                max_length = max(max_length, display_length)
            sheet.column_dimensions[column_letter].width = min(max(max_length + 2, 10), 40)

        if sheet.title == "出货明细需处理":
            for row in range(2, sheet.max_row + 1):
                action = sheet.cell(row=row, column=1).value
                fill = action_fills.get(action)
                if not fill:
                    continue
                for col in range(1, sheet.max_column + 1):
                    sheet.cell(row=row, column=col).fill = fill

    workbook.save(output_path)


def build_summary_dataframe(
    purchase_path: Path,
    shipment_path: Path,
    purchasers: list[str],
    vendors: list[str],
    plan_df: pd.DataFrame,
    ship_df: pd.DataFrame,
    ship_scope_df: pd.DataFrame,
    result_df: pd.DataFrame,
) -> pd.DataFrame:
    action_counts = result_df["处理建议"].value_counts() if not result_df.empty else Counter()
    return pd.DataFrame(
        [
            ["采购计划文件", str(purchase_path)],
            ["出货明细文件", str(shipment_path)],
            ["分配采购员筛选", "、".join(purchasers) if purchasers else "未选择"],
            ["厂商简称筛选", "、".join(vendors) if vendors else "未选择"],
            ["筛选后采购计划行数", len(plan_df)],
            ["出货明细总行数", len(ship_df)],
            ["出货明细核对范围行数", len(ship_scope_df)],
            ["需要处理总行数", len(result_df)],
            ["修改现有行", int(action_counts.get("修改现有行", 0))],
            ["需新增行", int(action_counts.get("需新增行", 0))],
            ["建议删除或核实", int(action_counts.get("建议删除或核实", 0))],
            ["核对范围说明", "按筛选后采购计划的 销售合同+客户合同+产品编号 收缩出货明细范围"],
        ],
        columns=["项目", "结果"],
    )


def run_comparison(
    purchase_path: Path,
    shipment_path: Path,
    output_path: Path,
    purchasers: list[str],
    vendors: list[str],
) -> dict[str, Any]:
    plan_df = filter_purchase_plan(prepare_purchase_plan(purchase_path), purchasers, vendors)
    if plan_df.empty:
        raise ValueError("筛选后采购计划没有数据，请调整分配采购员或厂商简称。")

    ship_df = prepare_shipment(shipment_path)
    ship_scope_df = shipment_scope_from_plan(ship_df, plan_df)
    result_df = build_result_dataframe(plan_df, ship_scope_df)
    summary_df = build_summary_dataframe(
        purchase_path=purchase_path,
        shipment_path=shipment_path,
        purchasers=purchasers,
        vendors=vendors,
        plan_df=plan_df,
        ship_df=ship_df,
        ship_scope_df=ship_scope_df,
        result_df=result_df,
    )

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="汇总", index=False)
        result_df.to_excel(writer, sheet_name="出货明细需处理", index=False)
        plan_df.to_excel(writer, sheet_name="筛选后采购计划", index=False)
        ship_scope_df.to_excel(writer, sheet_name="出货明细核对范围", index=False)
    autosize_and_style(output_path)

    return {
        "plan_rows": len(plan_df),
        "ship_rows": len(ship_df),
        "ship_scope_rows": len(ship_scope_df),
        "issue_rows": len(result_df),
        "modify_rows": int((result_df["处理建议"] == "修改现有行").sum()) if not result_df.empty else 0,
        "add_rows": int((result_df["处理建议"] == "需新增行").sum()) if not result_df.empty else 0,
        "delete_rows": int((result_df["处理建议"] == "建议删除或核实").sum()) if not result_df.empty else 0,
        "output_path": str(output_path),
    }


class MultiSelectFilter(ttk.LabelFrame):
    def __init__(self, master: tk.Widget, title: str) -> None:
        super().__init__(master, text=title, padding=10)
        self.all_values: list[str] = []
        self.visible_values: list[str] = []
        self.selected_values: set[str] = set()
        self.search_var = tk.StringVar()
        self.count_var = tk.StringVar(value="已选 0 / 共 0")

        search_row = ttk.Frame(self)
        search_row.pack(fill="x")
        ttk.Label(search_row, text="搜索").pack(side="left")
        search_entry = ttk.Entry(search_row, textvariable=self.search_var)
        search_entry.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self.search_var.trace_add("write", self._refresh)

        button_row = ttk.Frame(self)
        button_row.pack(fill="x", pady=(8, 6))
        ttk.Button(button_row, text="全选", command=self.select_all).pack(side="left")
        ttk.Button(button_row, text="清空", command=self.clear_selection).pack(side="left", padx=(8, 0))
        ttk.Label(button_row, textvariable=self.count_var).pack(side="right")

        list_frame = ttk.Frame(self)
        list_frame.pack(fill="both", expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical")
        self.listbox = tk.Listbox(
            list_frame,
            selectmode=tk.EXTENDED,
            exportselection=False,
            yscrollcommand=scrollbar.set,
            height=14,
        )
        scrollbar.config(command=self.listbox.yview)
        self.listbox.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.listbox.bind("<<ListboxSelect>>", self._on_select)

    def set_values(self, values: list[str]) -> None:
        self.all_values = list(values)
        self.selected_values = {value for value in self.selected_values if value in set(self.all_values)}
        self._refresh()

    def get_selected_values(self) -> list[str]:
        self._capture_visible_selection()
        return [value for value in self.all_values if value in self.selected_values]

    def select_all(self) -> None:
        self.selected_values = set(self.all_values)
        self._refresh()

    def clear_selection(self) -> None:
        self.selected_values.clear()
        self._refresh()

    def _capture_visible_selection(self) -> None:
        for value in self.visible_values:
            self.selected_values.discard(value)
        for index in self.listbox.curselection():
            if 0 <= index < len(self.visible_values):
                self.selected_values.add(self.visible_values[index])

    def _refresh(self, *_args: object) -> None:
        self._capture_visible_selection()
        keyword = self.search_var.get().strip().lower()
        if keyword:
            self.visible_values = [value for value in self.all_values if keyword in value.lower()]
        else:
            self.visible_values = list(self.all_values)

        self.listbox.delete(0, tk.END)
        for value in self.visible_values:
            self.listbox.insert(tk.END, value)
        for index, value in enumerate(self.visible_values):
            if value in self.selected_values:
                self.listbox.selection_set(index)
        self.count_var.set(f"已选 {len(self.selected_values)} / 共 {len(self.all_values)}")

    def _on_select(self, _event: object) -> None:
        self._capture_visible_selection()
        self.count_var.set(f"已选 {len(self.selected_values)} / 共 {len(self.all_values)}")


class OrderCompareApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("订单对比工具")
        self.root.geometry("1180x760")

        self.purchase_path_var = tk.StringVar()
        self.shipment_path_var = tk.StringVar()
        self.output_path_var = tk.StringVar()
        self.status_var = tk.StringVar(value="先选择采购计划文件，再加载筛选项。")

        self._build_layout()
        self._set_default_paths()
        if self.purchase_path_var.get().strip():
            self.load_filters()

    def _build_layout(self) -> None:
        main = ttk.Frame(self.root, padding=16)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)

        file_frame = ttk.LabelFrame(main, text="文件", padding=12)
        file_frame.grid(row=0, column=0, sticky="nsew")
        file_frame.columnconfigure(1, weight=1)

        self._build_file_row(file_frame, 0, "采购计划", self.purchase_path_var, self._browse_purchase)
        self._build_file_row(file_frame, 1, "出货明细", self.shipment_path_var, self._browse_shipment)
        self._build_file_row(file_frame, 2, "保存路径", self.output_path_var, self._browse_output)

        action_row = ttk.Frame(file_frame)
        action_row.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        ttk.Button(action_row, text="加载筛选项", command=self.load_filters).pack(side="left")
        ttk.Label(
            action_row,
            text="说明：至少选择一个分配采购员或厂商简称，两个条件同时选中时按交集过滤。",
        ).pack(side="left", padx=(12, 0))

        filter_frame = ttk.Frame(main)
        filter_frame.grid(row=2, column=0, sticky="nsew", pady=(14, 14))
        filter_frame.columnconfigure(0, weight=1)
        filter_frame.columnconfigure(1, weight=1)
        filter_frame.rowconfigure(0, weight=1)

        self.purchaser_filter = MultiSelectFilter(filter_frame, "分配采购员（可多选）")
        self.purchaser_filter.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        self.vendor_filter = MultiSelectFilter(filter_frame, "厂商简称（可多选）")
        self.vendor_filter.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        bottom_row = ttk.Frame(main)
        bottom_row.grid(row=3, column=0, sticky="ew")
        ttk.Label(bottom_row, textvariable=self.status_var).pack(side="left")
        ttk.Button(bottom_row, text="开始核对并导出", command=self.run).pack(side="right")

    def _build_file_row(
        self,
        master: ttk.LabelFrame,
        row: int,
        label: str,
        variable: tk.StringVar,
        command: Callable[[], None],
    ) -> None:
        ttk.Label(master, text=label).grid(row=row, column=0, sticky="w", pady=4)
        ttk.Entry(master, textvariable=variable).grid(row=row, column=1, sticky="ew", padx=8, pady=4)
        ttk.Button(master, text="选择", command=command).grid(row=row, column=2, sticky="e", pady=4)

    def _set_default_paths(self) -> None:
        default_output = Path.cwd() / "订单对比结果.xlsx"
        self.output_path_var.set(str(default_output))

    def _browse_purchase(self) -> None:
        path = filedialog.askopenfilename(
            title="选择采购计划文件",
            filetypes=[("Excel 文件", "*.xls *.xlsx"), ("所有文件", "*.*")],
        )
        if path:
            self.purchase_path_var.set(path)
            self.load_filters()

    def _browse_shipment(self) -> None:
        path = filedialog.askopenfilename(
            title="选择出货明细文件",
            filetypes=[("Excel 文件", "*.xls *.xlsx"), ("所有文件", "*.*")],
        )
        if path:
            self.shipment_path_var.set(path)

    def _browse_output(self) -> None:
        path = filedialog.asksaveasfilename(
            title="选择导出路径",
            defaultextension=".xlsx",
            initialfile="订单对比结果.xlsx",
            filetypes=[("Excel 文件", "*.xlsx")],
        )
        if path:
            self.output_path_var.set(path)

    def load_filters(self) -> None:
        purchase_path = Path(self.purchase_path_var.get().strip()).expanduser()
        if not purchase_path.exists():
            messagebox.showerror("文件不存在", "请先选择有效的采购计划文件。")
            return
        try:
            purchasers, vendors = load_filter_options(purchase_path)
        except Exception as exc:
            messagebox.showerror("读取失败", str(exc))
            return

        self.purchaser_filter.set_values(purchasers)
        self.vendor_filter.set_values(vendors)
        self.status_var.set(f"筛选项已加载：采购员 {len(purchasers)} 个，厂商简称 {len(vendors)} 个。")

    def run(self) -> None:
        purchase_path = Path(self.purchase_path_var.get().strip()).expanduser()
        shipment_path = Path(self.shipment_path_var.get().strip()).expanduser()
        output_path = Path(self.output_path_var.get().strip()).expanduser()
        purchasers = self.purchaser_filter.get_selected_values()
        vendors = self.vendor_filter.get_selected_values()

        if not purchase_path.exists():
            messagebox.showerror("文件不存在", "采购计划文件不存在，请重新选择。")
            return
        if not shipment_path.exists():
            messagebox.showerror("文件不存在", "出货明细文件不存在，请重新选择。")
            return
        if not purchasers and not vendors:
            messagebox.showerror("未选择筛选条件", "请至少选择一个分配采购员或一个厂商简称。")
            return
        if output_path.suffix.lower() != ".xlsx":
            output_path = output_path.with_suffix(".xlsx")
            self.output_path_var.set(str(output_path))
        output_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            self.status_var.set("正在核对，请稍候...")
            self.root.update_idletasks()
            stats = run_comparison(
                purchase_path=purchase_path.resolve(),
                shipment_path=shipment_path.resolve(),
                output_path=output_path.resolve(),
                purchasers=purchasers,
                vendors=vendors,
            )
        except Exception as exc:
            self.status_var.set("核对失败，请检查文件和筛选条件。")
            messagebox.showerror("核对失败", str(exc))
            return

        self.status_var.set(
            f"已完成：需处理 {stats['issue_rows']} 行，其中修改 {stats['modify_rows']}、新增 {stats['add_rows']}、删除/核实 {stats['delete_rows']}。"
        )
        messagebox.showinfo(
            "核对完成",
            "\n".join(
                [
                    f"筛选后采购计划：{stats['plan_rows']} 行",
                    f"出货明细核对范围：{stats['ship_scope_rows']} 行",
                    f"需要处理：{stats['issue_rows']} 行",
                    f"导出文件：{stats['output_path']}",
                ]
            ),
        )


def main() -> None:
    if not TK_AVAILABLE or filedialog is None or messagebox is None:
        raise SystemExit("当前环境没有 tkinter，请通过网页工具运行，或在本地安装 tkinter 后使用桌面界面。")
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", 1.2)
    except Exception:
        pass
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    OrderCompareApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
