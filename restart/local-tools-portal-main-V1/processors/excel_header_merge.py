from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet


HEADER_ROW = 1
DATA_START_ROW = 2
OUTPUT_NAME = "合并结果.xlsx"
SOURCE_HEADER = "来源"
BLANK_HEADER = "空白表头"
ALLOWED_SUFFIXES = {".xlsx", ".xlsm"}
GENERATED_OUTPUT_NAMES = {"合并结果.xlsx", "合并汇总表.xlsx"}
MAX_SCAN_COLUMNS = 512
MAX_SCAN_ROWS_FOR_COLUMNS = 300
PREFERRED_HEADERS = [
    "Bank Reference",
    "Effective Date",
    "Buyer Program Name",
    "Payment Obligation",
    "Invoice Date",
    BLANK_HEADER,
    "Original Value",
    "Certified Value",
    "Effective Discount Rate per PO",
    "Supplier Interest/Fees",
    "Net Value",
    "Supplier Days Used",
    "Rate",
]


@dataclass(frozen=True)
class ExcelHeaderMergeSourceReport:
    file_name: str
    status: str
    row_count: int
    message: str = ""


@dataclass(frozen=True)
class ExcelHeaderMergeResult:
    workbook_bytes: bytes
    output_name: str
    merged_row_count: int
    source_count: int
    skipped_count: int
    reports: list[ExcelHeaderMergeSourceReport]


def should_skip_generated_workbook(path_or_name: Path | str) -> bool:
    name = Path(path_or_name).name
    return name.startswith("~$") or name in GENERATED_OUTPUT_NAMES


def normalize_header(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\n", " ").replace("\r", " ").strip()


def header_name_for_column(value: Any) -> str:
    header_name = normalize_header(value)
    return header_name or BLANK_HEADER


def _is_merged_placeholder(cell) -> bool:
    return isinstance(cell, MergedCell)


def _is_formula_value(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("=")


def _has_non_formula_value(value: Any) -> bool:
    if value in (None, ""):
        return False
    return not _is_formula_value(value)


def get_actual_max_col(ws: Worksheet, max_scan_rows: int = MAX_SCAN_ROWS_FOR_COLUMNS) -> int:
    max_col = 1
    scan_rows = min(ws.max_row, max_scan_rows)
    scan_cols = min(ws.max_column, MAX_SCAN_COLUMNS)

    for row in ws.iter_rows(min_row=1, max_row=scan_rows, max_col=scan_cols):
        for cell in row:
            if cell.value not in (None, ""):
                max_col = max(max_col, cell.column)

    for merged_range in ws.merged_cells.ranges:
        max_col = max(max_col, min(merged_range.bounds[2], MAX_SCAN_COLUMNS))

    return max_col


def get_actual_max_row(ws: Worksheet, max_col: int) -> int:
    max_row = HEADER_ROW

    for row in range(1, ws.max_row + 1):
        if any(ws.cell(row=row, column=col).value not in (None, "") for col in range(1, max_col + 1)):
            max_row = row

    for merged_range in ws.merged_cells.ranges:
        max_row = max(max_row, merged_range.bounds[3])

    return max_row


def is_empty_data_row(ws: Worksheet, row_num: int, header_cols: list[int]) -> bool:
    return not any(
        _has_non_formula_value(ws.cell(row=row_num, column=src_col).value)
        for src_col in header_cols
    )


def copy_cell_style(src_cell, dst_cell) -> None:
    if _is_merged_placeholder(src_cell) or _is_merged_placeholder(dst_cell):
        return

    if src_cell.has_style:
        dst_cell._style = copy(src_cell._style)
    if src_cell.number_format:
        dst_cell.number_format = src_cell.number_format
    if src_cell.font:
        dst_cell.font = copy(src_cell.font)
    if src_cell.fill:
        dst_cell.fill = copy(src_cell.fill)
    if src_cell.border:
        dst_cell.border = copy(src_cell.border)
    if src_cell.alignment:
        dst_cell.alignment = copy(src_cell.alignment)
    if src_cell.protection:
        dst_cell.protection = copy(src_cell.protection)


def copy_cell_value_and_style(src_cell, dst_cell) -> None:
    if _is_merged_placeholder(src_cell) or _is_merged_placeholder(dst_cell):
        return

    dst_cell.value = src_cell.value
    copy_cell_style(src_cell, dst_cell)

    if src_cell.hyperlink:
        dst_cell._hyperlink = copy(src_cell.hyperlink)
    if src_cell.comment:
        dst_cell.comment = copy(src_cell.comment)


def copy_row_height(src_ws: Worksheet, dst_ws: Worksheet, src_row: int, dst_row: int) -> None:
    dst_ws.row_dimensions[dst_row].height = src_ws.row_dimensions[src_row].height


def copy_sheet_settings(src_ws: Worksheet, dst_ws: Worksheet) -> None:
    dst_ws.freeze_panes = src_ws.freeze_panes
    dst_ws.sheet_view.showGridLines = src_ws.sheet_view.showGridLines
    dst_ws.page_margins = copy(src_ws.page_margins)
    dst_ws.page_setup = copy(src_ws.page_setup)
    dst_ws.print_options = copy(src_ws.print_options)


def _ordered_union_headers(discovered_headers: list[str]) -> list[str]:
    seen = set(discovered_headers)
    ordered = [header for header in PREFERRED_HEADERS if header in seen]
    ordered_set = set(ordered)
    ordered.extend(header for header in discovered_headers if header not in ordered_set)
    return ordered


def read_source_infos(files: list[Path]) -> tuple[list[dict[str, Any]], list[str], list[ExcelHeaderMergeSourceReport]]:
    source_infos: list[dict[str, Any]] = []
    discovered_headers: list[str] = []
    seen_headers: set[str] = set()
    reports: list[ExcelHeaderMergeSourceReport] = []

    for file_path in files:
        display_name = file_path.name
        if should_skip_generated_workbook(display_name):
            reports.append(ExcelHeaderMergeSourceReport(display_name, "跳过", 0, "这是已生成的汇总结果或临时文件。"))
            continue
        if file_path.suffix.lower() not in ALLOWED_SUFFIXES:
            reports.append(ExcelHeaderMergeSourceReport(display_name, "跳过", 0, "只处理 .xlsx 或 .xlsm 文件。"))
            continue

        try:
            workbook = load_workbook(file_path, data_only=False)
        except Exception as exc:
            reports.append(ExcelHeaderMergeSourceReport(display_name, "失败", 0, f"打开失败：{exc}"))
            continue

        ws = workbook[workbook.sheetnames[0]]
        max_col = get_actual_max_col(ws)
        max_row = get_actual_max_row(ws, max_col)
        header_map: dict[str, int] = {}
        header_cols: list[int] = []
        header_style_map: dict[str, Any] = {}
        width_map: dict[str, float | None] = {}

        for col in range(1, max_col + 1):
            cell = ws.cell(row=HEADER_ROW, column=col)
            header_name = header_name_for_column(cell.value)
            if header_name in header_map:
                continue
            header_map[header_name] = col
            header_cols.append(col)
            header_style_map[header_name] = cell
            width_map[header_name] = ws.column_dimensions[get_column_letter(col)].width
            if header_name not in seen_headers:
                seen_headers.add(header_name)
                discovered_headers.append(header_name)

        if not header_map:
            workbook.close()
            reports.append(ExcelHeaderMergeSourceReport(display_name, "跳过", 0, "没有识别到有效表头。"))
            continue

        row_count = sum(
            1
            for row in range(DATA_START_ROW, max_row + 1)
            if not is_empty_data_row(ws, row, header_cols)
        )
        if row_count <= 0:
            workbook.close()
            reports.append(ExcelHeaderMergeSourceReport(display_name, "跳过", 0, "没有可合并的数据行。"))
            continue

        source_infos.append(
            {
                "file_path": file_path,
                "workbook": workbook,
                "worksheet": ws,
                "max_col": max_col,
                "max_row": max_row,
                "header_map": header_map,
                "header_cols": header_cols,
                "header_style_map": header_style_map,
                "width_map": width_map,
                "row_count": row_count,
            }
        )
        reports.append(ExcelHeaderMergeSourceReport(display_name, "已合并", row_count))

    return source_infos, _ordered_union_headers(discovered_headers), reports


def build_header_style_lookup(source_infos: list[dict[str, Any]], union_headers: list[str]) -> tuple[dict[str, Any], dict[str, float | None]]:
    style_lookup: dict[str, Any] = {}
    width_lookup: dict[str, float | None] = {}

    for header_name in union_headers:
        for info in source_infos:
            if header_name in info["header_style_map"]:
                style_lookup[header_name] = info["header_style_map"][header_name]
                width_lookup[header_name] = info["width_map"].get(header_name)
                break

    return style_lookup, width_lookup


def write_union_header(out_ws: Worksheet, union_headers: list[str], style_lookup: dict[str, Any], width_lookup: dict[str, float | None]) -> None:
    out_ws.row_dimensions[HEADER_ROW].height = 24

    for dst_col, header_name in enumerate(union_headers, start=1):
        dst_cell = out_ws.cell(row=HEADER_ROW, column=dst_col)
        dst_cell.value = header_name

        src_header_cell = style_lookup.get(header_name)
        if src_header_cell is not None:
            copy_cell_style(src_header_cell, dst_cell)

        width = width_lookup.get(header_name)
        if width:
            out_ws.column_dimensions[get_column_letter(dst_col)].width = width

    source_col = len(union_headers) + 1
    source_cell = out_ws.cell(row=HEADER_ROW, column=source_col)
    source_cell.value = SOURCE_HEADER

    if union_headers:
        first_header_style = style_lookup.get(union_headers[0])
        if first_header_style is not None:
            copy_cell_style(first_header_style, source_cell)

    out_ws.column_dimensions[get_column_letter(source_col)].width = 28
    last_col = get_column_letter(source_col)
    out_ws.auto_filter.ref = f"A{HEADER_ROW}:{last_col}{HEADER_ROW}"
    out_ws.freeze_panes = f"A{DATA_START_ROW}"


def build_source_to_output_column_map(header_map: dict[str, int], union_index: dict[str, int]) -> dict[int, int]:
    result: dict[int, int] = {}
    for header_name, src_col in header_map.items():
        dst_col = union_index.get(header_name)
        if dst_col is not None:
            result[src_col] = dst_col
    return result


def apply_source_merged_cells(
    src_ws: Worksheet,
    out_ws: Worksheet,
    src_to_dst_row: dict[int, int],
    src_to_dst_col: dict[int, int],
) -> None:
    for merged_range in list(src_ws.merged_cells.ranges):
        min_col, min_row, max_col, max_row = merged_range.bounds
        if max_row < DATA_START_ROW:
            continue

        dst_rows = [src_to_dst_row[src_row] for src_row in range(min_row, max_row + 1) if src_row in src_to_dst_row]
        dst_cols = [src_to_dst_col[src_col] for src_col in range(min_col, max_col + 1) if src_col in src_to_dst_col]
        if not dst_rows or not dst_cols:
            continue

        dst_min_row = min(dst_rows)
        dst_max_row = max(dst_rows)
        dst_min_col = min(dst_cols)
        dst_max_col = max(dst_cols)
        if sorted(dst_rows) != list(range(dst_min_row, dst_max_row + 1)):
            continue
        if sorted(dst_cols) != list(range(dst_min_col, dst_max_col + 1)):
            continue
        if dst_min_row == dst_max_row and dst_min_col == dst_max_col:
            continue

        start_cell = f"{get_column_letter(dst_min_col)}{dst_min_row}"
        end_cell = f"{get_column_letter(dst_max_col)}{dst_max_row}"
        try:
            out_ws.merge_cells(f"{start_cell}:{end_cell}")
        except ValueError:
            pass


def append_data_by_header(out_ws: Worksheet, source_infos: list[dict[str, Any]], union_headers: list[str]) -> int:
    union_index = {header: index for index, header in enumerate(union_headers, start=1)}
    source_col = len(union_headers) + 1
    dst_row = DATA_START_ROW

    for info in source_infos:
        file_path = info["file_path"]
        ws = info["worksheet"]
        max_row = info["max_row"]
        header_map = info["header_map"]
        header_cols = info["header_cols"]
        src_to_dst_col = build_source_to_output_column_map(header_map, union_index)
        src_to_dst_row: dict[int, int] = {}

        for src_row in range(DATA_START_ROW, max_row + 1):
            if is_empty_data_row(ws, src_row, header_cols):
                continue

            src_to_dst_row[src_row] = dst_row
            copy_row_height(ws, out_ws, src_row, dst_row)

            for header_name in union_headers:
                dst_col = union_index[header_name]
                dst_cell = out_ws.cell(row=dst_row, column=dst_col)
                src_col = header_map.get(header_name)
                if src_col is None:
                    continue
                src_cell = ws.cell(row=src_row, column=src_col)
                copy_cell_value_and_style(src_cell, dst_cell)

            source_cell = out_ws.cell(row=dst_row, column=source_col)
            source_cell.value = file_path.name
            for src_col in header_cols:
                sample_src_cell = ws.cell(row=src_row, column=src_col)
                if _has_non_formula_value(sample_src_cell.value):
                    copy_cell_style(sample_src_cell, source_cell)
                    break

            dst_row += 1

        apply_source_merged_cells(ws, out_ws, src_to_dst_row, src_to_dst_col)

    return dst_row - 1


def create_output_workbook(source_infos: list[dict[str, Any]], union_headers: list[str]) -> Workbook:
    out_wb = Workbook()
    out_ws = out_wb.active
    out_ws.title = "合并结果"

    first_ws = source_infos[0]["worksheet"]
    copy_sheet_settings(first_ws, out_ws)

    style_lookup, width_lookup = build_header_style_lookup(source_infos, union_headers)
    write_union_header(out_ws, union_headers, style_lookup, width_lookup)
    last_row = append_data_by_header(out_ws, source_infos, union_headers)

    if union_headers and last_row >= HEADER_ROW:
        last_col = get_column_letter(len(union_headers) + 1)
        out_ws.auto_filter.ref = f"A{HEADER_ROW}:{last_col}{last_row}"

    return out_wb


def build_excel_header_merge_workbook_bytes(
    files: list[Path],
    *,
    output_name: str = OUTPUT_NAME,
) -> ExcelHeaderMergeResult:
    source_infos, union_headers, reports = read_source_infos(files)
    if not source_infos:
        raise ValueError("没有任何 Excel 文件可以合并。")

    try:
        out_wb = create_output_workbook(source_infos, union_headers)
        buffer = BytesIO()
        out_wb.save(buffer)
        out_wb.close()
    finally:
        for info in source_infos:
            info["workbook"].close()

    merged_row_count = sum(int(info["row_count"]) for info in source_infos)
    skipped_count = sum(1 for report in reports if report.status != "已合并")
    return ExcelHeaderMergeResult(
        workbook_bytes=buffer.getvalue(),
        output_name=output_name,
        merged_row_count=merged_row_count,
        source_count=len(source_infos),
        skipped_count=skipped_count,
        reports=reports,
    )
