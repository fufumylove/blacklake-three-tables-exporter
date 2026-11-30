from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
import re
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet


PREFERRED_HEADERS = [
    "验货报告",
    "验货号码",
    "合同编号",
    "PO#",
    "客户",
    "产品编号",
    "Target",
    "中文品名",
    "英文品名",
    "数量",
    "单位",
    "厂商简称",
    "分配采购员",
    "验货日期",
    "验货地点",
    "验货员",
    "货物到位",
    "备注",
]
SOURCE_FILE_HEADER = "文件来源"
REQUIRED_HEADER_KEYS = {"验货号码", "合同编号", "产品编号", "数量"}
MAX_HEADER_SCAN_ROWS = 12
MAX_HEADER_SCAN_COLS = 80
BLANK_ROW_STOP = 50
EXCEL_SUFFIXES = {".xlsx", ".xlsm"}
TITLE_DATE_PATTERNS = (
    re.compile(r"(?P<year>19\d{2}|20\d{2})\s*年\s*(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日?"),
    re.compile(r"(?P<year>19\d{2}|20\d{2})[./-](?P<month>\d{1,2})[./-](?P<day>\d{1,2})"),
    re.compile(r"(?P<year>19\d{2}|20\d{2})(?P<month>\d{2})(?P<day>\d{2})"),
)


@dataclass(frozen=True)
class InspectionApplicationSourceReport:
    file_name: str
    status: str
    row_count: int
    message: str = ""


@dataclass(frozen=True)
class _CellStyle:
    font: Any
    fill: Any
    border: Any
    alignment: Any
    protection: Any
    number_format: str


@dataclass(frozen=True)
class _CellData:
    value: Any
    style: _CellStyle


@dataclass(frozen=True)
class _SourceRowData:
    cells: dict[str, _CellData]
    fallback_style: _CellStyle
    height: float | None


@dataclass(frozen=True)
class _SourceData:
    path: Path
    file_name: str
    sheet_name: str
    header_row: int
    header_labels: dict[str, str]
    rows: list[_SourceRowData]
    title_date: date | None
    input_order: int


@dataclass(frozen=True)
class InspectionApplicationMergeResult:
    workbook_bytes: bytes
    output_name: str
    merged_row_count: int
    source_count: int
    skipped_count: int
    reports: list[InspectionApplicationSourceReport]


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\u00a0", " ").strip()
    if text.lower() in {"none", "null", "nan", "undefined"}:
        return ""
    return text


def _header_key(value: Any) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", clean_text(value).lower())


def _canonical_header_label(value: Any) -> str:
    text = clean_text(value)
    key = _header_key(text)
    for header in PREFERRED_HEADERS:
        if _header_key(header) == key:
            return header
    return text


def _parse_title_date(text: str) -> date | None:
    for pattern in TITLE_DATE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        try:
            return date(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        except ValueError:
            continue
    return None


def _source_sort_key(source: _SourceData) -> tuple[object, ...]:
    if source.title_date is not None:
        return (0, source.title_date, source.file_name.casefold(), source.input_order)
    return (1, date.max, "", source.input_order)


def _row_has_values(ws: Worksheet, row: int, columns: list[int]) -> bool:
    return any(clean_text(ws.cell(row=row, column=column).value) for column in columns)


def _find_application_sheet(workbook) -> tuple[Worksheet, int, dict[str, int], dict[str, str]]:
    required_keys = {_header_key(header) for header in REQUIRED_HEADER_KEYS}
    best_match: tuple[int, Worksheet, int, dict[str, int], dict[str, str]] | None = None

    for ws in workbook.worksheets:
        max_col = min(ws.max_column, MAX_HEADER_SCAN_COLS)
        for row in range(1, min(ws.max_row, MAX_HEADER_SCAN_ROWS) + 1):
            header_cols: dict[str, int] = {}
            header_labels: dict[str, str] = {}
            for col in range(1, max_col + 1):
                label = _canonical_header_label(ws.cell(row=row, column=col).value)
                if not label:
                    continue
                key = _header_key(label)
                if not key or key in header_cols:
                    continue
                header_cols[key] = col
                header_labels[key] = label

            score = len(required_keys.intersection(header_cols))
            if score >= 3:
                if best_match is None or score > best_match[0] or len(header_cols) > len(best_match[3]):
                    best_match = (score, ws, row, header_cols, header_labels)

    if best_match is None:
        raise ValueError("没有找到验货申请明细表头。")
    return best_match[1], best_match[2], best_match[3], best_match[4]


def _extract_source_data(path: Path, *, input_order: int) -> _SourceData:
    if path.suffix.lower() not in EXCEL_SUFFIXES:
        raise ValueError("只支持 .xlsx 或 .xlsm 文件。")

    workbook = load_workbook(path, data_only=False)
    values_workbook = load_workbook(path, data_only=True)
    try:
        ws, header_row, header_cols, header_labels = _find_application_sheet(workbook)
        values_ws = values_workbook[ws.title]
        data_columns = sorted(header_cols.values())
        rows: list[_SourceRowData] = []
        blank_streak = 0
        for row in range(header_row + 1, ws.max_row + 1):
            if not _row_has_values(values_ws, row, data_columns):
                blank_streak += 1
                if blank_streak >= BLANK_ROW_STOP:
                    break
                continue
            blank_streak = 0
            cells: dict[str, _CellData] = {}
            for key, column in header_cols.items():
                cells[key] = _CellData(
                    value=values_ws.cell(row=row, column=column).value,
                    style=_snapshot_cell_style(ws.cell(row=row, column=column)),
                )
            fallback_column = next(
                (
                    column
                    for column in data_columns
                    if clean_text(values_ws.cell(row=row, column=column).value)
                ),
                data_columns[0],
            )
            rows.append(
                _SourceRowData(
                    cells=cells,
                    fallback_style=_snapshot_cell_style(ws.cell(row=row, column=fallback_column)),
                    height=ws.row_dimensions[row].height,
                )
            )
    finally:
        workbook.close()
        values_workbook.close()

    if not rows:
        raise ValueError("找到了表头，但没有可合并的明细行。")

    return _SourceData(
        path=path,
        file_name=path.name,
        sheet_name=ws.title,
        header_row=header_row,
        header_labels=header_labels,
        rows=rows,
        title_date=_parse_title_date(path.stem),
        input_order=input_order,
    )


def _ordered_output_headers(sources: list[_SourceData]) -> list[str]:
    seen_keys: set[str] = set()
    first_labels: dict[str, str] = {}
    extras: list[str] = []
    source_header_key = _header_key(SOURCE_FILE_HEADER)

    for source in sources:
        for key, label in source.header_labels.items():
            if key == source_header_key:
                continue
            if key in seen_keys:
                continue
            seen_keys.add(key)
            first_labels[key] = label
            if all(_header_key(header) != key for header in PREFERRED_HEADERS):
                extras.append(label)

    headers = [header for header in PREFERRED_HEADERS if _header_key(header) in seen_keys]
    headers.extend(extras)
    headers.append(SOURCE_FILE_HEADER)
    return headers


def _copy_cell_style(source_cell, target_cell) -> None:
    _apply_cell_style(_snapshot_cell_style(source_cell), target_cell)


def _snapshot_cell_style(source_cell) -> _CellStyle:
    return _CellStyle(
        font=copy(source_cell.font),
        fill=copy(source_cell.fill),
        border=copy(source_cell.border),
        alignment=copy(source_cell.alignment),
        protection=copy(source_cell.protection),
        number_format=str(source_cell.number_format or "General"),
    )


def _apply_cell_style(style: _CellStyle, target_cell) -> None:
    target_cell.font = copy(style.font)
    target_cell.fill = copy(style.fill)
    target_cell.border = copy(style.border)
    target_cell.alignment = copy(style.alignment)
    target_cell.protection = copy(style.protection)
    target_cell.number_format = style.number_format


def _base_style_maps(ws: Worksheet, header_row: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, float]]:
    header_styles: dict[str, Any] = {}
    data_styles: dict[str, Any] = {}
    widths: dict[str, float] = {}
    fallback_header = ws.cell(row=header_row, column=1)
    fallback_data = ws.cell(row=header_row + 1, column=1)
    fallback_width = ws.column_dimensions[get_column_letter(1)].width or 14

    for col in range(1, min(ws.max_column, MAX_HEADER_SCAN_COLS) + 1):
        key = _header_key(ws.cell(row=header_row, column=col).value)
        if not key:
            continue
        header_styles[key] = ws.cell(row=header_row, column=col)
        data_styles[key] = ws.cell(row=header_row + 1, column=col)
        widths[key] = ws.column_dimensions[get_column_letter(col)].width or fallback_width

    return (
        {"by_key": header_styles, "fallback": fallback_header},
        {"by_key": data_styles, "fallback": fallback_data},
        {"by_key": widths, "fallback": fallback_width},
    )


def _prepare_output_sheet(
    ws: Worksheet,
    *,
    header_row: int,
    output_headers: list[str],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, float]]:
    header_style_map, data_style_map, width_map = _base_style_maps(ws, header_row)

    if ws.max_row > header_row:
        ws.delete_rows(header_row + 1, ws.max_row - header_row)
    if ws.max_column > len(output_headers):
        ws.delete_cols(len(output_headers) + 1, ws.max_column - len(output_headers))

    for col, header in enumerate(output_headers, start=1):
        key = _header_key(header)
        header_cell = ws.cell(row=header_row, column=col, value=header)
        _copy_cell_style(header_style_map["by_key"].get(key) or header_style_map["fallback"], header_cell)
        width = width_map["by_key"].get(key) or width_map["fallback"] or 14
        if key == _header_key(SOURCE_FILE_HEADER):
            width = max(float(width), 32)
        ws.column_dimensions[get_column_letter(col)].width = max(float(width), 10)

    return header_style_map, data_style_map, width_map


def _write_output_rows(
    ws: Worksheet,
    *,
    header_row: int,
    output_headers: list[str],
    sources: list[_SourceData],
) -> int:
    output_keys = [_header_key(header) for header in output_headers]
    source_header_key = _header_key(SOURCE_FILE_HEADER)
    row_index = header_row + 1
    for source in sources:
        for source_row in source.rows:
            ws.row_dimensions[row_index].height = source_row.height
            for col, key in enumerate(output_keys, start=1):
                if key == source_header_key:
                    target_cell = ws.cell(row=row_index, column=col, value=source.file_name)
                    _apply_cell_style(source_row.fallback_style, target_cell)
                    continue
                cell_data = source_row.cells.get(key)
                target_cell = ws.cell(row=row_index, column=col, value=cell_data.value if cell_data else None)
                _apply_cell_style(cell_data.style if cell_data else source_row.fallback_style, target_cell)
            row_index += 1
    return row_index - header_row - 1


def _write_summary_sheet(
    workbook,
    *,
    reports: list[InspectionApplicationSourceReport],
    merged_row_count: int,
) -> None:
    if "合并说明" in workbook.sheetnames:
        del workbook["合并说明"]
    ws = workbook.create_sheet("合并说明")
    ws.append(["验货申请合并结果"])
    ws.append(["合并明细行数", merged_row_count])
    ws.append([])
    ws.append(["文件名", "状态", "有效行数", "说明"])
    for report in reports:
        ws.append([report.file_name, report.status, report.row_count, report.message])
    ws.column_dimensions["A"].width = 44
    ws.column_dimensions["B"].width = 12
    ws.column_dimensions["C"].width = 12
    ws.column_dimensions["D"].width = 62
    for row in (ws[1], ws[4]):
        for cell in row:
            font = copy(cell.font)
            font.bold = True
            cell.font = font


def build_inspection_application_merge_workbook_bytes(
    source_paths: list[Path],
    *,
    skipped_reports: list[InspectionApplicationSourceReport] | None = None,
) -> InspectionApplicationMergeResult:
    reports: list[InspectionApplicationSourceReport] = list(skipped_reports or [])
    sources: list[_SourceData] = []

    for input_order, path in enumerate(source_paths):
        try:
            source = _extract_source_data(path, input_order=input_order)
        except Exception as exc:
            reports.append(
                InspectionApplicationSourceReport(
                    file_name=path.name,
                    status="失败",
                    row_count=0,
                    message=str(exc),
                )
            )
            continue
        sources.append(source)
        reports.append(
            InspectionApplicationSourceReport(
                file_name=source.file_name,
                status="已合并",
                row_count=len(source.rows),
            )
        )

    if not sources:
        details = "；".join(report.message for report in reports if report.message)
        raise ValueError(details or "没有找到可合并的验货申请明细。")

    sources = sorted(sources, key=_source_sort_key)
    base_source = max(sources, key=lambda item: (len(item.header_labels), len(item.rows)))
    output_headers = _ordered_output_headers(sources)
    workbook = load_workbook(base_source.path)
    try:
        ws = workbook[base_source.sheet_name]
        _find_application_sheet(workbook)
        _header_style_map, _data_style_map, _width_map = _prepare_output_sheet(
            ws,
            header_row=base_source.header_row,
            output_headers=output_headers,
        )
        merged_row_count = _write_output_rows(
            ws,
            header_row=base_source.header_row,
            output_headers=output_headers,
            sources=sources,
        )
        last_column = get_column_letter(len(output_headers))
        last_row = base_source.header_row + max(merged_row_count, 1)
        ws.auto_filter.ref = f"A{base_source.header_row}:{last_column}{last_row}"
        _write_summary_sheet(workbook, reports=reports, merged_row_count=merged_row_count)

        buffer = BytesIO()
        workbook.save(buffer)
        workbook_bytes = buffer.getvalue()
    finally:
        workbook.close()

    skipped_count = sum(1 for report in reports if report.status != "已合并")
    return InspectionApplicationMergeResult(
        workbook_bytes=workbook_bytes,
        output_name="验货申请合并.xlsx",
        merged_row_count=merged_row_count,
        source_count=len(sources),
        skipped_count=skipped_count,
        reports=reports,
    )
