from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from copy import copy, deepcopy
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, PatternFill, Side
from openpyxl.worksheet.pagebreak import RowBreak, ColBreak
from pypdf import PdfReader


WORD_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
W_URI = WORD_NS["w"]
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
SHEET1_NAME = "Sheet1"
SHEET2_NAME = "BOOKING, PO, KEYCODE装车清单"
PO_KEYCODE_SUMMARY_SHEET_SUFFIX = "汇总"
RIGHT_LABEL_COLUMN_SPACES = 40
DELIVERY_TIME_UNDERLINE_SPACES = 31
DELIVERY_UNIT_LABEL_GAP_SPACES = RIGHT_LABEL_COLUMN_SPACES - DELIVERY_TIME_UNDERLINE_SPACES
TRUCK_NO_UNDERLINE_SPACES = 12
PHONE_LABEL_GAP_SPACES = RIGHT_LABEL_COLUMN_SPACES - TRUCK_NO_UNDERLINE_SPACES
EMPTY_WEIGHT_UNDERLINE_SPACES = 24
DRIVER_PHONE_LABEL_GAP_SPACES = RIGHT_LABEL_COLUMN_SPACES - EMPTY_WEIGHT_UNDERLINE_SPACES
CONTACT_UNDERLINE_SPACES = 26
OFFICE_PDF_TIMEOUT_SECONDS = 240
OFFICE_PROBE_TIMEOUT_SECONDS = 10
BLUE_OUTER_SIDE = Side(style="medium", color="FF5B9BD5")
SHEET1_BLUE_FILL = PatternFill(fill_type="solid", fgColor="FFBDD7EE")
SHEET1_WHITE_FILL = PatternFill(fill_type="solid", fgColor="FFFFFFFF")
NOTE_FILL = PatternFill(fill_type="solid", fgColor="FFF2F2F2")
NOTE_SIDE = Side(style="thin", color="FFD0D7DE")
NOTE_ALIGNMENT = Alignment(horizontal="left", vertical="center", wrap_text=True)
REQUIRED_HEADERS = [
    "进仓编号",
    "TLP#",
    "PO Number",
    "Style number / Keycode",
    "Booked Quantity",
    "Booked Outter Package",
    "Booked Gross Weight",
    "Booked Volume",
    "工厂名称",
    "中文品名",
    "Kmart Discharge Port",
]
MAX_HEADER_SCAN_COLS = 80
BLANK_ROW_STOP = 50


@dataclass
class TlpGroup:
    tlp: str
    inbound_no: str
    supplier_name: str
    rows: list[dict[str, object]]


def clean_text(value: object) -> str:
    if value is None:
        return ""
    try:
        if isinstance(value, float) and math.isnan(value):
            return ""
    except Exception:
        pass
    text = str(value).strip()
    if text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def sanitize_filename(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", value).strip()
    return cleaned or "未命名"


def normalize_identifier(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, float):
        if math.isnan(value):
            return None
        if value.is_integer():
            return int(value)
    text = clean_text(value)
    if not text:
        return None
    if re.fullmatch(r"\d+\.0", text):
        return int(float(text))
    if re.fullmatch(r"\d+", text):
        return int(text)
    return text


def format_number(value: float, decimals: int) -> str:
    text = f"{value:.{decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def infer_supplier_short_from_inbound(inbound_no: str) -> str:
    text = clean_text(inbound_no).upper()
    if not text:
        return ""
    match = re.match(r"^[A-Z]+(?:\d{4})([A-Z]+)\d{2}$", text)
    if not match:
        return ""
    return match.group(1)


def build_supplier_short_lookup(supplier_rows: list[dict[str, str]] | None) -> dict[str, set[str]]:
    lookup: dict[str, set[str]] = {}
    for row in supplier_rows or []:
        supplier_name = clean_text(row.get("供应商全称"))
        supplier_short = clean_text(row.get("供应商简称")).upper()
        if not supplier_name or not supplier_short:
            continue
        lookup.setdefault(supplier_short, set()).add(supplier_name)
    return lookup


def load_inbound_rows(inbound_path: Path) -> list[dict[str, object]]:
    workbook = load_workbook(inbound_path, data_only=True)
    try:
        worksheet = workbook.active

        header_to_column: dict[str, int] = {}
        scan_max_column = min(worksheet.max_column, MAX_HEADER_SCAN_COLS)
        for column_index in range(1, scan_max_column + 1):
            header = clean_text(worksheet.cell(1, column_index).value)
            if header:
                header_to_column[header] = column_index

        missing_headers = [header for header in REQUIRED_HEADERS if header not in header_to_column]
        if missing_headers:
            raise ValueError(f"进仓数据缺少必要列：{'、'.join(missing_headers)}")

        rows: list[dict[str, object]] = []
        data_columns = [header_to_column[header] for header in REQUIRED_HEADERS]
        blank_streak = 0
        for row_index in range(2, worksheet.max_row + 1):
            if not any(clean_text(worksheet.cell(row_index, column).value) for column in data_columns):
                blank_streak += 1
                if blank_streak >= BLANK_ROW_STOP:
                    break
                continue
            blank_streak = 0
            tlp = clean_text(worksheet.cell(row_index, header_to_column["TLP#"]).value)
            if not tlp:
                continue

            record = {
                header: worksheet.cell(row_index, header_to_column[header]).value for header in REQUIRED_HEADERS
            }
            record["_row_index"] = row_index
            record["TLP#"] = tlp
            rows.append(record)

        if not rows:
            raise ValueError("这份进仓数据表里没有找到任何已填写 TLP# 的行。")
        return rows
    finally:
        workbook.close()


def resolve_supplier_name(
    inbound_no: str,
    tlp_rows: list[dict[str, object]],
    supplier_short_lookup: dict[str, set[str]],
) -> tuple[str, str | None]:
    inbound_short = infer_supplier_short_from_inbound(inbound_no)
    if inbound_short:
        matched_names = sorted(supplier_short_lookup.get(inbound_short, set()))
        if len(matched_names) == 1:
            return matched_names[0], None
        if len(matched_names) > 1:
            return "", f"进仓编号 {inbound_no} 对应简称 {inbound_short} 匹配到多个供应商，请先检查简称维护表。"

    row_supplier_names = sorted(
        {
            clean_text(row["工厂名称"])
            for row in tlp_rows
            if clean_text(row["工厂名称"])
        }
    )
    if len(row_supplier_names) == 1:
        return row_supplier_names[0], None

    if inbound_short:
        return "", f"进仓编号 {inbound_no} 对应简称 {inbound_short} 没有在供应商简称维护表里找到唯一匹配，无法反推出送货单位。"
    return "", f"进仓编号 {inbound_no} 无法识别供应商简称，且这一组存在多个送货单位，无法生成。"


def group_rows_by_tlp(
    rows: list[dict[str, object]],
    supplier_rows: list[dict[str, str]] | None = None,
) -> tuple[list[TlpGroup], list[str]]:
    grouped: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        grouped.setdefault(clean_text(row["TLP#"]), []).append(row)

    groups: list[TlpGroup] = []
    issues: list[str] = []
    supplier_short_lookup = build_supplier_short_lookup(supplier_rows)

    for tlp, tlp_rows in grouped.items():
        inbound_numbers = {clean_text(row["进仓编号"]) for row in tlp_rows if clean_text(row["进仓编号"])}

        if len(inbound_numbers) != 1:
            issues.append(f"{tlp}：进仓编号不唯一或为空，无法生成。")
            continue

        inbound_no = next(iter(inbound_numbers))
        supplier_name, supplier_issue = resolve_supplier_name(inbound_no, tlp_rows, supplier_short_lookup)
        if supplier_issue:
            issues.append(f"{tlp}：{supplier_issue}")
            continue

        groups.append(
            TlpGroup(
                tlp=tlp,
                inbound_no=inbound_no,
                supplier_name=supplier_name,
                rows=tlp_rows,
            )
        )

    if not groups:
        raise ValueError("没有可生成的 TLP 分组，请先检查 TLP、进仓编号，以及供应商简称维护表是否完整。")

    return groups, issues


def summarize_sheet1_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {
            "中文品名": row["中文品名"],
            "款号": normalize_identifier(row["Style number / Keycode"]),
            "订单号 PO": normalize_identifier(row["PO Number"]),
            "箱数 CTNS": row["Booked Outter Package"],
            "体积 CBM": row["Booked Volume"],
        }
        for row in rows
    ]


def numeric_value(value: object) -> float:
    if value is None:
        return 0.0
    text = clean_text(value)
    if not text:
        return 0.0
    return float(value)


def compact_number(value: float) -> int | float:
    if float(value).is_integer():
        return int(value)
    return value


def summarize_po_keycode_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[tuple[object, object], dict[str, object]] = {}
    for row in rows:
        po_number = normalize_identifier(row["PO Number"])
        keycode = normalize_identifier(row["Style number / Keycode"])
        key = (po_number, keycode)

        if key not in grouped:
            grouped[key] = {
                "中文品名": [],
                "款号": keycode,
                "订单号 PO": po_number,
                "箱数 CTNS": 0.0,
                "体积 CBM": 0.0,
            }

        item = grouped[key]
        product_name = clean_text(row["中文品名"])
        product_names = item["中文品名"]
        if product_name and isinstance(product_names, list) and product_name not in product_names:
            product_names.append(product_name)

        item["箱数 CTNS"] = numeric_value(item["箱数 CTNS"]) + numeric_value(row["Booked Outter Package"])
        item["体积 CBM"] = numeric_value(item["体积 CBM"]) + numeric_value(row["Booked Volume"])

    result: list[dict[str, object]] = []
    for item in grouped.values():
        product_names = item["中文品名"]
        result.append(
            {
                "中文品名": " / ".join(product_names) if isinstance(product_names, list) else product_names,
                "款号": item["款号"],
                "订单号 PO": item["订单号 PO"],
                "箱数 CTNS": compact_number(numeric_value(item["箱数 CTNS"])),
                "体积 CBM": item["体积 CBM"],
            }
        )
    return result


def capture_row_snapshot(worksheet, row_index: int, max_column: int) -> dict[str, object]:
    return {
        "height": worksheet.row_dimensions[row_index].height,
        "styles": [copy(worksheet.cell(row_index, column)._style) for column in range(1, max_column + 1)],
    }


def apply_row_snapshot(worksheet, snapshot: dict[str, object], row_index: int, max_column: int) -> None:
    worksheet.row_dimensions[row_index].height = snapshot["height"]
    for column_index in range(1, max_column + 1):
        worksheet.cell(row_index, column_index)._style = copy(snapshot["styles"][column_index - 1])


def find_total_row(worksheet, start_row: int, formula_column: str | None = None) -> int:
    for row_index in range(start_row, worksheet.max_row + 1):
        if clean_text(worksheet[f"A{row_index}"].value) == "总计":
            return row_index
        if formula_column:
            value = worksheet[f"{formula_column}{row_index}"].value
            if isinstance(value, str) and value.startswith("=SUM("):
                return row_index
    raise ValueError(f"{worksheet.title} 里没有找到总计行。")


def capture_footer_snapshot(worksheet, start_row: int, max_column: int) -> dict[str, object]:
    footer_end_row = worksheet.max_row
    merged_ranges: list[tuple[int, int, int, int]] = []
    for merged_range in list(worksheet.merged_cells.ranges):
        if merged_range.min_row >= start_row and merged_range.max_row <= footer_end_row:
            merged_ranges.append(
                (
                    merged_range.min_row - start_row,
                    merged_range.max_row - start_row,
                    merged_range.min_col,
                    merged_range.max_col,
                )
            )
            worksheet.unmerge_cells(str(merged_range))

    rows: list[dict[str, object]] = []
    for row_index in range(start_row, footer_end_row + 1):
        rows.append(
            {
                "height": worksheet.row_dimensions[row_index].height,
                "cells": [
                    {
                        "value": worksheet.cell(row_index, column_index).value,
                        "style": copy(worksheet.cell(row_index, column_index)._style),
                    }
                    for column_index in range(1, max_column + 1)
                ],
            }
        )

    return {
        "rows": rows,
        "merged_ranges": merged_ranges,
    }


def apply_footer_snapshot(worksheet, snapshot: dict[str, object], start_row: int, max_column: int) -> None:
    for row_offset, row_snapshot in enumerate(snapshot["rows"]):
        row_index = start_row + row_offset
        worksheet.row_dimensions[row_index].height = row_snapshot["height"]
        for column_index in range(1, max_column + 1):
            cell = worksheet.cell(row_index, column_index)
            cell._style = copy(row_snapshot["cells"][column_index - 1]["style"])
            cell.value = row_snapshot["cells"][column_index - 1]["value"]

    for row_offset_start, row_offset_end, min_col, max_col in snapshot["merged_ranges"]:
        worksheet.merge_cells(
            start_row=start_row + row_offset_start,
            end_row=start_row + row_offset_end,
            start_column=min_col,
            end_column=max_col,
        )


def apply_outer_border(
    worksheet,
    start_row: int,
    end_row: int,
    start_column: int,
    end_column: int,
) -> None:
    for row_index in range(start_row, end_row + 1):
        for column_index in range(start_column, end_column + 1):
            cell = worksheet.cell(row_index, column_index)
            border = copy(cell.border)
            if row_index == start_row:
                border.top = copy(BLUE_OUTER_SIDE)
            if row_index == end_row:
                border.bottom = copy(BLUE_OUTER_SIDE)
            if column_index == start_column:
                border.left = copy(BLUE_OUTER_SIDE)
            if column_index == end_column:
                border.right = copy(BLUE_OUTER_SIDE)
            cell.border = border


def format_note_block(worksheet, start_row: int, end_row: int) -> None:
    note_rows = []
    for row_index in range(start_row, end_row + 1):
        text_parts = [
            clean_text(worksheet.cell(row_index, column_index).value)
            for column_index in range(1, 10)
        ]
        row_text = next((part for part in text_parts if part), "")
        if re.match(r"^\d+\.", row_text):
            note_rows.append((row_index, row_text))

    if not note_rows:
        return

    first_note_row = note_rows[0][0]
    last_note_row = note_rows[-1][0]
    for row_index, row_text in note_rows:
        for merged_range in list(worksheet.merged_cells.ranges):
            if merged_range.min_row == row_index and merged_range.max_row == row_index:
                worksheet.unmerge_cells(str(merged_range))

        for column_index in range(1, 9):
            cell = worksheet.cell(row_index, column_index)
            if column_index == 1:
                cell.value = row_text
            else:
                cell.value = None
            cell.fill = copy(NOTE_FILL)
            cell.alignment = copy(NOTE_ALIGNMENT)
            cell.border = Border(
                left=copy(NOTE_SIDE) if column_index == 1 else Side(style=None),
                right=copy(NOTE_SIDE) if column_index == 8 else Side(style=None),
                top=copy(NOTE_SIDE) if row_index == first_note_row else Side(style=None),
                bottom=copy(NOTE_SIDE) if row_index == last_note_row else Side(style=None),
            )

        worksheet.merge_cells(
            start_row=row_index,
            end_row=row_index,
            start_column=1,
            end_column=8,
        )

        trailing_cell = worksheet.cell(row_index, 9)
        trailing_cell.value = None
        trailing_cell.fill = PatternFill(fill_type=None)
        trailing_cell.border = Border()


def reset_sheet_view(worksheet) -> None:
    worksheet.sheet_view.view = "normal"
    worksheet.sheet_view.topLeftCell = "A1"
    if worksheet.sheet_view.selection:
        worksheet.sheet_view.selection[0].activeCell = "A1"
        worksheet.sheet_view.selection[0].sqref = "A1"


def swap_sheet_positions(workbook, first_worksheet, second_worksheet) -> None:
    sheets = list(workbook._sheets)
    first_index = sheets.index(first_worksheet)
    second_index = sheets.index(second_worksheet)
    sheets[first_index], sheets[second_index] = sheets[second_index], sheets[first_index]
    workbook._sheets = sheets


def set_active_sheet(workbook, worksheet) -> None:
    target_index = workbook.index(worksheet)
    workbook.active = target_index
    try:
        workbook.views[0].activeTab = target_index
        workbook.views[0].firstSheet = 0
    except Exception:
        pass


def copy_cell_style(source_cell, target_cell) -> None:
    target_cell._style = copy(source_cell._style)
    target_cell.font = copy(source_cell.font)
    target_cell.fill = copy(source_cell.fill)
    target_cell.border = copy(source_cell.border)
    target_cell.alignment = copy(source_cell.alignment)
    target_cell.protection = copy(source_cell.protection)
    target_cell.number_format = source_cell.number_format


def configure_dispatch_pagination(worksheet, *, start_row: int) -> None:
    """Let the print engine fill each page vertically without shrinking its width."""
    worksheet.page_setup.orientation = "landscape"
    worksheet.page_setup.paperSize = worksheet.PAPERSIZE_A4
    worksheet.page_setup.scale = None
    worksheet.page_setup.fitToWidth = 1
    worksheet.page_setup.fitToHeight = 0
    worksheet.sheet_properties.pageSetUpPr.fitToPage = True
    worksheet.print_title_rows = f"1:{start_row - 1}"
    worksheet.row_breaks = RowBreak()
    worksheet.col_breaks = ColBreak()


def write_po_keycode_summary_sheet(workbook, reference_sheet, rows: list[dict[str, object]]) -> None:
    summary_sheet_name = f"{reference_sheet.title}{PO_KEYCODE_SUMMARY_SHEET_SUFFIX}"
    if summary_sheet_name in workbook.sheetnames:
        del workbook[summary_sheet_name]

    worksheet = workbook.create_sheet(summary_sheet_name)
    summary_rows = summarize_po_keycode_rows(rows)
    start_row = 4
    max_column = 5

    for column_index in range(1, max_column + 1):
        source_letter = chr(64 + column_index)
        target_letter = chr(64 + column_index)
        worksheet.column_dimensions[target_letter].width = reference_sheet.column_dimensions[source_letter].width

    worksheet.page_setup.orientation = reference_sheet.page_setup.orientation
    worksheet.page_setup.paperSize = reference_sheet.page_setup.paperSize
    configure_dispatch_pagination(worksheet, start_row=start_row)
    worksheet.page_margins = copy(reference_sheet.page_margins)
    worksheet.sheet_view.showGridLines = reference_sheet.sheet_view.showGridLines

    for column_index in range(1, max_column + 1):
        cell = worksheet.cell(3, column_index, reference_sheet.cell(3, column_index).value)
        copy_cell_style(reference_sheet.cell(3, column_index), cell)

    total_row = start_row + len(summary_rows)
    for offset, item in enumerate(summary_rows):
        row_index = start_row + offset
        for column_index in range(1, max_column + 1):
            copy_cell_style(
                reference_sheet.cell(start_row, column_index),
                worksheet.cell(row_index, column_index),
            )
        worksheet.cell(row_index, 1, item["中文品名"])
        worksheet.cell(row_index, 2, item["款号"])
        worksheet.cell(row_index, 3, item["订单号 PO"])
        worksheet.cell(row_index, 4, item["箱数 CTNS"])
        worksheet.cell(row_index, 5, item["体积 CBM"])

    source_total_row = find_total_row(reference_sheet, start_row)
    for column_index in range(1, max_column + 1):
        copy_cell_style(
            reference_sheet.cell(source_total_row, column_index),
            worksheet.cell(total_row, column_index),
        )

    worksheet.cell(total_row, 1, "总计")
    worksheet.cell(total_row, 2, None)
    worksheet.cell(total_row, 3, None)
    worksheet.cell(total_row, 4, compact_number(sum(numeric_value(row["箱数 CTNS"]) for row in summary_rows)))
    worksheet.cell(total_row, 5, sum(numeric_value(row["体积 CBM"]) for row in summary_rows))

    apply_outer_border(worksheet, 3, total_row, 1, max_column)
    reset_sheet_view(worksheet)
    worksheet.print_area = f"A1:E{total_row}"


def write_detail_workbook(group: TlpGroup, template_path: Path, output_path: Path) -> None:
    workbook = load_workbook(template_path)

    sheet1 = workbook[SHEET1_NAME]
    sheet1_data = summarize_sheet1_rows(group.rows)
    sheet1_start_row = 4
    sheet1_total_template_row = find_total_row(sheet1, sheet1_start_row)
    sheet1_template_count = sheet1_total_template_row - sheet1_start_row
    sheet1_data_style = capture_row_snapshot(sheet1, sheet1_start_row, 5)
    sheet1_total_style = capture_row_snapshot(sheet1, sheet1_total_template_row, 5)

    if len(sheet1_data) > sheet1_template_count:
        sheet1.insert_rows(sheet1_total_template_row, len(sheet1_data) - sheet1_template_count)
    elif len(sheet1_data) < sheet1_template_count:
        sheet1.delete_rows(sheet1_start_row + len(sheet1_data), sheet1_template_count - len(sheet1_data))

    sheet1_total_row = sheet1_start_row + len(sheet1_data)
    for offset, item in enumerate(sheet1_data):
        row_index = sheet1_start_row + offset
        apply_row_snapshot(sheet1, sheet1_data_style, row_index, 5)
        sheet1[f"A{row_index}"] = item["中文品名"]
        sheet1[f"B{row_index}"] = item["款号"]
        sheet1[f"C{row_index}"] = item["订单号 PO"]
        sheet1[f"D{row_index}"] = item["箱数 CTNS"]
        sheet1[f"E{row_index}"] = item["体积 CBM"]

    apply_row_snapshot(sheet1, sheet1_total_style, sheet1_total_row, 5)
    sheet1[f"A{sheet1_total_row}"] = "总计"
    sheet1[f"B{sheet1_total_row}"] = None
    sheet1[f"C{sheet1_total_row}"] = None
    sheet1[f"D{sheet1_total_row}"] = sum(float(item["箱数 CTNS"] or 0) for item in sheet1_data)
    sheet1[f"E{sheet1_total_row}"] = sum(float(item["体积 CBM"] or 0) for item in sheet1_data)

    for column_index in range(1, 6):
        sheet1.cell(3, column_index).fill = copy(SHEET1_BLUE_FILL)
        sheet1.cell(sheet1_total_row, column_index).fill = copy(SHEET1_BLUE_FILL)

    for row_index in range(sheet1_start_row, sheet1_total_row):
        for column_index in range(1, 6):
            sheet1.cell(row_index, column_index).fill = copy(SHEET1_WHITE_FILL)

    apply_outer_border(sheet1, 3, sheet1_total_row, 1, 5)
    reset_sheet_view(sheet1)
    sheet1.print_area = f"A1:E{sheet1_total_row}"

    sheet2 = workbook[SHEET2_NAME]
    sheet2_start_row = 8
    sheet2_total_template_row = find_total_row(sheet2, sheet2_start_row, formula_column="F")
    sheet2_template_count = sheet2_total_template_row - sheet2_start_row
    sheet2_data_style = capture_row_snapshot(sheet2, sheet2_start_row, 9)
    sheet2_total_style = capture_row_snapshot(sheet2, sheet2_total_template_row, 9)
    sheet2_footer_snapshot = capture_footer_snapshot(sheet2, sheet2_total_template_row + 1, 9)

    if len(group.rows) > sheet2_template_count:
        sheet2.insert_rows(sheet2_total_template_row, len(group.rows) - sheet2_template_count)
    elif len(group.rows) < sheet2_template_count:
        sheet2.delete_rows(sheet2_start_row + len(group.rows), sheet2_template_count - len(group.rows))

    sheet2_total_row = sheet2_start_row + len(group.rows)
    for offset, row in enumerate(group.rows):
        row_index = sheet2_start_row + offset
        apply_row_snapshot(sheet2, sheet2_data_style, row_index, 9)
        sheet2[f"A{row_index}"] = row["进仓编号"]
        sheet2[f"B{row_index}"] = group.tlp
        sheet2[f"C{row_index}"] = normalize_identifier(row["PO Number"])
        sheet2[f"D{row_index}"] = normalize_identifier(row["Style number / Keycode"])
        sheet2[f"E{row_index}"] = row["Kmart Discharge Port"]
        sheet2[f"F{row_index}"] = row["Booked Outter Package"]
        sheet2[f"G{row_index}"] = row["Booked Volume"]
        sheet2[f"H{row_index}"] = row["Booked Quantity"]
        sheet2[f"I{row_index}"] = row["中文品名"]

    apply_row_snapshot(sheet2, sheet2_total_style, sheet2_total_row, 9)
    for column in ["A", "B", "C", "D", "E", "I"]:
        sheet2[f"{column}{sheet2_total_row}"] = None
    sheet2[f"F{sheet2_total_row}"] = sum(float(row["Booked Outter Package"] or 0) for row in group.rows)
    sheet2[f"G{sheet2_total_row}"] = sum(float(row["Booked Volume"] or 0) for row in group.rows)
    sheet2[f"H{sheet2_total_row}"] = sum(float(row["Booked Quantity"] or 0) for row in group.rows)
    apply_outer_border(sheet2, 7, sheet2_total_row, 1, 9)

    footer_start_row = sheet2_total_row + 1
    if sheet2.max_row >= footer_start_row:
        sheet2.delete_rows(footer_start_row, sheet2.max_row - footer_start_row + 1)
    apply_footer_snapshot(sheet2, sheet2_footer_snapshot, footer_start_row, 9)
    footer_end_row = footer_start_row + len(sheet2_footer_snapshot["rows"]) - 1
    format_note_block(sheet2, footer_start_row, footer_end_row)
    reset_sheet_view(sheet2)
    sheet2.print_area = f"A1:I{footer_end_row}"
    configure_dispatch_pagination(sheet2, start_row=sheet2_start_row)

    write_po_keycode_summary_sheet(workbook, sheet1, group.rows)
    del workbook[sheet1.title]
    set_active_sheet(workbook, sheet2)

    try:
        workbook.calculation.calcMode = "auto"
        workbook.calculation.fullCalcOnLoad = True
        workbook.calculation.forceFullCalc = True
    except Exception:
        pass

    workbook.save(output_path)


def replace_full_paragraph(text_elements: list[ET.Element], full_text: str) -> None:
    if not text_elements:
        return
    original_lengths = [len(element.text or "") for element in text_elements]
    padded_text = full_text
    original_total = sum(original_lengths)
    if len(padded_text) < original_total:
        padded_text = padded_text.ljust(original_total)

    cursor = 0
    last_index = len(text_elements) - 1
    for index, element in enumerate(text_elements):
        if index == last_index:
            segment = padded_text[cursor:]
        else:
            length = original_lengths[index]
            segment = padded_text[cursor : cursor + length]
            cursor += length
        element.text = segment


def repeated_spaces(count: int) -> str:
    return " " * max(count, 0)


def w_tag(name: str) -> str:
    return f"{{{W_URI}}}{name}"


def clone_run_properties(paragraph: ET.Element, underline: bool) -> ET.Element:
    fallback = None
    for run in paragraph.findall("w:r", WORD_NS):
        run_properties = run.find("w:rPr", WORD_NS)
        if run_properties is None:
            continue
        fallback = fallback or run_properties
        has_underline = run_properties.find("w:u", WORD_NS) is not None
        if has_underline == underline:
            cloned = deepcopy(run_properties)
            break
    else:
        cloned = deepcopy(fallback) if fallback is not None else ET.Element(w_tag("rPr"))

    for underline_element in list(cloned.findall("w:u", WORD_NS)):
        cloned.remove(underline_element)
    if underline:
        underline_element = ET.SubElement(cloned, w_tag("u"))
        underline_element.set(w_tag("val"), "single")
    return cloned


def replace_paragraph_runs(paragraph: ET.Element, segments: list[tuple[str, bool]]) -> None:
    plain_properties = clone_run_properties(paragraph, underline=False)
    underline_properties = clone_run_properties(paragraph, underline=True)

    for child in list(paragraph):
        if child.tag != w_tag("pPr"):
            paragraph.remove(child)

    for text, underline in segments:
        if not text:
            continue
        run = ET.SubElement(paragraph, w_tag("r"))
        run.append(deepcopy(underline_properties if underline else plain_properties))
        text_element = ET.SubElement(run, w_tag("t"))
        text_element.set(XML_SPACE, "preserve")
        text_element.text = text


def write_docx(group: TlpGroup, template_path: Path, output_path: Path) -> None:
    total_cartons = int(sum(float(row["Booked Outter Package"] or 0) for row in group.rows))
    total_gross_weight = sum(float(row["Booked Gross Weight"] or 0) for row in group.rows)
    total_volume = sum(float(row["Booked Volume"] or 0) for row in group.rows)

    with ZipFile(template_path) as source_zip:
        document_xml = source_zip.read("word/document.xml")
        root = ET.fromstring(document_xml)

        for paragraph in root.findall(".//w:p", WORD_NS):
            text_elements = paragraph.findall(".//w:t", WORD_NS)
            full_text = "".join(element.text or "" for element in text_elements).strip()
            if not full_text:
                continue

            if "进仓编号：" in full_text and "总件数：" in full_text and "毛重：" in full_text and "体积：" in full_text:
                replace_full_paragraph(
                    text_elements,
                    f"进仓编号：  {group.inbound_no}     总件数：  {total_cartons}CTNS    毛重：  {format_number(total_gross_weight, 2)}KGS  体积：{format_number(total_volume, 2)} CBM",
                )
            elif "送仓时间：" in full_text and "送货单位：" in full_text:
                replace_paragraph_runs(
                    paragraph,
                    [
                        ("送仓时间：", False),
                        (repeated_spaces(DELIVERY_TIME_UNDERLINE_SPACES), True),
                        (repeated_spaces(DELIVERY_UNIT_LABEL_GAP_SPACES), False),
                        ("送货单位：", False),
                        (f"  {group.supplier_name}  ", True),
                    ],
                )
            elif "送货车号：" in full_text and "联系电话：" in full_text:
                replace_paragraph_runs(
                    paragraph,
                    [
                        ("送货车号：", False),
                        (repeated_spaces(TRUCK_NO_UNDERLINE_SPACES), True),
                        (repeated_spaces(PHONE_LABEL_GAP_SPACES), False),
                        ("联系电话：", False),
                        (repeated_spaces(CONTACT_UNDERLINE_SPACES), True),
                    ],
                )
            elif "空车重量：" in full_text and "司机电话：" in full_text:
                replace_paragraph_runs(
                    paragraph,
                    [
                        ("空车重量：", False),
                        (repeated_spaces(EMPTY_WEIGHT_UNDERLINE_SPACES), True),
                        (repeated_spaces(DRIVER_PHONE_LABEL_GAP_SPACES), False),
                        ("司机电话：", False),
                        (repeated_spaces(CONTACT_UNDERLINE_SPACES), True),
                    ],
                )

        updated_xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)

        with ZipFile(output_path, "w", compression=ZIP_DEFLATED) as target_zip:
            for info in source_zip.infolist():
                data = updated_xml if info.filename == "word/document.xml" else source_zip.read(info.filename)
                target_zip.writestr(info, data)


def unique_output_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    index = 2
    while True:
        candidate = directory / f"{stem}_{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def group_output_stem(group: TlpGroup, label: str) -> str:
    supplier_short = sanitize_filename(infer_supplier_short_from_inbound(group.inbound_no))
    safe_tlp = sanitize_filename(group.tlp)
    if supplier_short:
        return f"{supplier_short}_{safe_tlp}{label}"
    return f"{safe_tlp}{label}"


def probe_office_converter(
    candidate: str,
    *,
    timeout_seconds: int = OFFICE_PROBE_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    resolved = shutil.which(candidate) or candidate
    path = Path(resolved).expanduser()
    try:
        path = path.resolve()
    except OSError:
        return False, "路径无法解析"
    if not path.is_file() or not os.access(path, os.X_OK):
        return False, "不是可执行文件"

    try:
        completed = subprocess.run(
            [str(path), "--headless", "--version"],
            cwd=path.parent,
            text=True,
            capture_output=True,
            timeout=max(int(timeout_seconds), 1),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "版本检查超时"
    except OSError as exc:
        return False, f"无法启动（{exc.__class__.__name__}）"

    output = " ".join(
        part.strip()
        for part in (completed.stdout, completed.stderr)
        if part and part.strip()
    )
    if completed.returncode != 0:
        return False, f"版本检查退出码 {completed.returncode}"
    if "libreoffice" not in output.lower():
        return False, "版本输出无法确认 LibreOffice"
    return True, output[:200]


def office_converter_candidates() -> list[str]:
    candidates = [
        os.getenv("PORTAL_OFFICE_CONVERTER", "").strip(),
        shutil.which("libreoffice") or "",
        shutil.which("soffice") or "",
        "/usr/bin/libreoffice",
        "/usr/bin/soffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ]
    candidates.extend(
        str(path)
        for path in sorted(
            Path("/opt/homebrew/Caskroom/libreoffice").glob(
                "*/LibreOffice.app/Contents/MacOS/soffice"
            ),
            reverse=True,
        )
    )
    seen: set[str] = set()
    result: list[str] = []
    for candidate in candidates:
        if not candidate:
            continue
        resolved = shutil.which(candidate) or candidate
        try:
            normalized = str(Path(resolved).expanduser().resolve())
        except OSError:
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        usable, _detail = probe_office_converter(normalized)
        if usable:
            result.append(normalized)
    return result


def _is_valid_pdf(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size <= 5:
            return False
        with path.open("rb") as handle:
            if handle.read(5) != b"%PDF-":
                return False
            handle.seek(0)
            reader = PdfReader(handle, strict=True)
            return len(reader.pages) > 0
    except Exception:
        return False


def convert_office_file_to_pdf(
    source_path: Path,
    output_dir: Path,
    *,
    converters: Sequence[str] | None = None,
) -> Path:
    source_path = Path(source_path).resolve()
    output_dir = Path(output_dir).resolve()
    expected_pdf = output_dir / f"{source_path.stem}.pdf"
    usable_converters = list(converters) if converters is not None else office_converter_candidates()
    if not usable_converters:
        raise RuntimeError(
            "没有找到可启动的 LibreOffice/soffice，无法把进仓单和装车明细另存为 PDF。"
            "请检查 LibreOffice 安装或 PORTAL_OFFICE_CONVERTER。"
        )

    errors: list[str] = []
    for converter in usable_converters:
        if expected_pdf.exists() or expected_pdf.is_symlink():
            expected_pdf.unlink()
        with tempfile.TemporaryDirectory(prefix="local_tools_lo_profile_") as profile_dir:
            command = [
                converter,
                f"-env:UserInstallation=file://{profile_dir}",
                "--headless",
                "--nologo",
                "--nofirststartwizard",
                "--norestore",
                "--convert-to",
                "pdf",
                "--outdir",
                str(output_dir),
                str(source_path),
            ]
            try:
                completed = subprocess.run(
                    command,
                    cwd=source_path.parent,
                    text=True,
                    capture_output=True,
                    timeout=OFFICE_PDF_TIMEOUT_SECONDS,
                    check=False,
                )
            except Exception as exc:
                errors.append(f"{converter}: {exc}")
                continue

            if completed.returncode == 0 and _is_valid_pdf(expected_pdf):
                return expected_pdf

            details = " ".join(
                part.strip()
                for part in [completed.stdout, completed.stderr]
                if part and part.strip()
            )
            errors.append(f"{converter}: exit {completed.returncode}; {details[:500]}")

    raise RuntimeError(f"{source_path.name} 转 PDF 失败：{' | '.join(errors)}")


def generate_purchase_dispatch_files(
    inbound_path: Path,
    detail_template_path: Path,
    doc_template_path: Path,
    output_dir: Path,
    supplier_rows: list[dict[str, str]] | None = None,
) -> tuple[list[Path], list[str], Path]:
    rows = load_inbound_rows(inbound_path)
    groups, issues = group_rows_by_tlp(rows, supplier_rows=supplier_rows)

    converters = office_converter_candidates() if groups else []
    if groups and not converters:
        raise RuntimeError(
            "没有找到可启动的 LibreOffice/soffice。"
            "请管理员检查 LibreOffice 安装或 PORTAL_OFFICE_CONVERTER。"
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    generated_files: list[Path] = []

    for group in groups:
        detail_output = unique_output_path(output_dir, group_output_stem(group, "装车明细"), ".xlsx")
        doc_output = unique_output_path(output_dir, group_output_stem(group, "进仓单"), ".docx")

        try:
            write_detail_workbook(group, detail_template_path, detail_output)
            write_docx(group, doc_template_path, doc_output)
            detail_pdf_output = convert_office_file_to_pdf(
                detail_output,
                output_dir,
                converters=converters,
            )
            doc_pdf_output = convert_office_file_to_pdf(
                doc_output,
                output_dir,
                converters=converters,
            )
            generated_files.extend([detail_output, detail_pdf_output, doc_output, doc_pdf_output])
        except Exception as exc:
            issues.append(f"{group.tlp}：生成失败，原因：{exc}")

    log_path = output_dir / "生成结果说明.txt"
    lines = [
        "工具：进仓单和装车明细",
        f"状态：{'部分成功' if issues and generated_files else '成功' if generated_files else '失败'}",
        "",
        "先看这里：",
        f"输入文件：{inbound_path.name}",
    ]
    if issues:
        lines.extend(
            [
                "这次有些 TLP 没有成功生成。每条问题前面的 TLP 就是需要回到上传表里检查的那一组。",
                "",
            ]
        )
    else:
        lines.extend(["全部已填写 TLP 的数据都生成完成。", ""])

    lines.append("已经生成的文件：")
    if generated_files:
        lines.extend(f"- {path.name}" for path in generated_files)
    else:
        lines.append("- 无")

    lines.extend(["", "没有成功生成的内容："])
    if issues:
        lines.extend(f"- {issue}" for issue in issues)
    else:
        lines.append("- 无")

    if issues:
        lines.extend(
            [
                "",
                "优先检查：",
                "- 上传的进仓数据表里，TLP# 是否填写完整、同一个 TLP 是否对应唯一的进仓编号。",
                "- 供应商简称维护表里，相关供应商是否已经维护了简称。",
                "- 如果问题里提到转 PDF 失败，通常是服务器上的 Office/PDF 转换环境需要管理员检查。",
                "- 如果问题里提到模板字段，请管理员检查进仓单模板或装车明细模板是否被改动。",
            ]
        )

    lines.append("")
    log_path.write_text("\n".join(lines), encoding="utf-8")

    return generated_files, issues, log_path
