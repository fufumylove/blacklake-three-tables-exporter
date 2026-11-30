from __future__ import annotations

import argparse
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


REQUIRED_HEADERS = ["发起人姓名", "请假类型", "时长", "开始时间", "结束时间"]
APPROVAL_STATUS_HEADERS = ["审批状态", "审批结果"]
EXCLUDED_APPROVAL_KEYWORDS = ["撤销", "拒绝"]
OUTPUT_HEADERS = ["姓名", "请假类型", "合计时长", "时长", "开始时间", "结束时间"]
SUMMARY_SHEET_NAME = "精简明细"
DAY_HOURS = Decimal("7.5")
DURATION_PATTERN = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*(天|小时|时|分钟|分)")
NUMBER_PATTERN = re.compile(r"[+-]?\d+(?:\.\d+)?")
HOUR_MINUTE_PATTERN = re.compile(r"(小时|时|分钟|分)")


def _cell_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _normalize_sort_time(value: Any) -> str:
    text = _cell_text(value)
    return (
        text.replace(" 上午", " 08:30")
        .replace(" 下午", " 13:00")
        .replace("上午", "08:30")
        .replace("下午", "13:00")
    )


def _parse_decimal(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation:
        return Decimal("0")


def _parse_duration_hours(value: Any) -> Decimal:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return Decimal(str(value))

    text = _cell_text(value)
    if not text:
        return Decimal("0")

    total = Decimal("0")
    matched = False
    for amount_text, unit in DURATION_PATTERN.findall(text):
        amount = _parse_decimal(amount_text)
        if unit == "天":
            total += amount * DAY_HOURS
        elif unit in {"小时", "时"}:
            total += amount
        else:
            total += amount / Decimal("60")
        matched = True

    if matched:
        return total

    number_match = NUMBER_PATTERN.search(text)
    if not number_match:
        return Decimal("0")
    return _parse_decimal(number_match.group(0))


def _format_hours(hours: Decimal) -> str:
    rounded = hours.quantize(Decimal("0.01"))
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text or '0'}小时"


def _format_days(hours: Decimal) -> str:
    days = (hours / DAY_HOURS).quantize(Decimal("0.01"))
    text = format(days, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text or '0'}天"


def _format_group_duration(rows: list[dict[str, str]]) -> str:
    total_hours = sum((_parse_duration_hours(row["时长"]) for row in rows), Decimal("0"))
    has_rows = bool(rows)
    uses_days_only = has_rows and all("天" in row["时长"] and not HOUR_MINUTE_PATTERN.search(row["时长"]) for row in rows)
    if uses_days_only:
        return _format_days(total_hours)
    return _format_hours(total_hours)


def _safe_output_name(input_path: Path) -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", input_path.stem).strip("_")
    return f"{stem or '请假'}-精简明细.xlsx"


def _find_header_row(worksheet) -> tuple[int, dict[str, int]]:
    for row_index, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
        header_map = {_cell_text(value): index for index, value in enumerate(row, start=1) if _cell_text(value)}
        if all(header in header_map for header in REQUIRED_HEADERS):
            return row_index, header_map
    raise ValueError("未找到请假导出表头，请确认文件包含：发起人姓名、请假类型、时长、开始时间、结束时间。")


def _source_sheet(workbook):
    for worksheet in workbook.worksheets:
        if worksheet.title != SUMMARY_SHEET_NAME:
            return worksheet
    return workbook.active


def _is_excluded_approval_row(row: tuple[Any, ...], header_map: dict[str, int]) -> bool:
    for header in APPROVAL_STATUS_HEADERS:
        column_index = header_map.get(header)
        if not column_index or column_index > len(row):
            continue
        status_text = _cell_text(row[column_index - 1])
        if any(keyword in status_text for keyword in EXCLUDED_APPROVAL_KEYWORDS):
            return True
    return False


def _extract_rows(workbook) -> list[dict[str, str]]:
    worksheet = _source_sheet(workbook)
    header_row, header_map = _find_header_row(worksheet)
    rows: list[dict[str, str]] = []

    for row in worksheet.iter_rows(min_row=header_row + 1, values_only=True):
        if _is_excluded_approval_row(row, header_map):
            continue

        name = _cell_text(row[header_map["发起人姓名"] - 1])
        leave_type = _cell_text(row[header_map["请假类型"] - 1])
        duration = _cell_text(row[header_map["时长"] - 1])
        start_time = _cell_text(row[header_map["开始时间"] - 1])
        end_time = _cell_text(row[header_map["结束时间"] - 1])

        if not any([name, leave_type, duration, start_time, end_time]):
            continue
        if not name:
            continue

        rows.append(
            {
                "姓名": name,
                "请假类型": leave_type,
                "时长": duration,
                "开始时间": start_time,
                "结束时间": end_time,
            }
        )

    rows.sort(key=lambda item: (item["姓名"], _normalize_sort_time(item["开始时间"]), _normalize_sort_time(item["结束时间"])))
    return rows


def _summary_rows(rows: list[dict[str, str]]) -> tuple[list[list[str]], list[tuple[int, int, int]]]:
    summary_rows: list[list[str]] = []
    merge_ranges: list[tuple[int, int, int]] = []
    name_groups: list[tuple[str, list[dict[str, str]]]] = []
    for item in rows:
        if not name_groups or name_groups[-1][0] != item["姓名"]:
            name_groups.append((item["姓名"], []))
        name_groups[-1][1].append(item)

    for name, name_rows in name_groups:
        name_start_row = len(summary_rows) + 2
        type_groups: list[tuple[str, list[dict[str, str]]]] = []
        type_index: dict[str, int] = {}
        for item in name_rows:
            leave_type = item["请假类型"]
            if leave_type not in type_index:
                type_index[leave_type] = len(type_groups)
                type_groups.append((leave_type, []))
            type_groups[type_index[leave_type]][1].append(item)

        for leave_type, type_rows in type_groups:
            type_start_row = len(summary_rows) + 2
            type_total = _format_group_duration(type_rows)
            for item in type_rows:
                summary_rows.append(
                    [
                        name,
                        leave_type,
                        type_total,
                        item["时长"],
                        item["开始时间"],
                        item["结束时间"],
                    ]
                )
            type_end_row = len(summary_rows) + 1
            if type_end_row > type_start_row:
                merge_ranges.append((type_start_row, type_end_row, 2))
                merge_ranges.append((type_start_row, type_end_row, 3))

        name_end_row = len(summary_rows) + 1
        if name_end_row > name_start_row:
            merge_ranges.append((name_start_row, name_end_row, 1))

    return summary_rows, merge_ranges


def _style_summary_sheet(worksheet, row_count: int, merge_ranges: list[tuple[int, int, int]]) -> None:
    header_fill = PatternFill(fill_type="solid", fgColor="DDEBF7")
    header_font = Font(name="宋体", size=11, bold=True, color="000000")
    body_font = Font(name="宋体", size=11, color="000000")
    center = Alignment(horizontal="center", vertical="center")

    widths = [13, 12, 10, 10, 20, 20]
    for index, width in enumerate(widths, start=1):
        worksheet.column_dimensions[get_column_letter(index)].width = width

    for cell in worksheet[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center

    if row_count >= 2:
        for row in worksheet.iter_rows(min_row=2, max_row=row_count, min_col=1, max_col=6):
            for cell in row:
                cell.font = body_font
                cell.alignment = center

    for row_index in range(1, row_count + 1):
        worksheet.row_dimensions[row_index].height = 20

    for start_row, end_row, column in merge_ranges:
        worksheet.merge_cells(start_row=start_row, end_row=end_row, start_column=column, end_column=column)

    worksheet.freeze_panes = "A2"


def build_leave_summary(input_file: str | Path, output_file: str | Path | None = None) -> Path:
    input_path = Path(input_file).expanduser().resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"输入文件不存在：{input_path}")

    if output_file:
        output_path = Path(output_file).expanduser().resolve()
    else:
        output_path = input_path.with_name(_safe_output_name(input_path))

    workbook = load_workbook(input_path)
    rows, merge_ranges = _summary_rows(_extract_rows(workbook))

    if SUMMARY_SHEET_NAME in workbook.sheetnames:
        del workbook[SUMMARY_SHEET_NAME]
    summary_sheet = workbook.create_sheet(SUMMARY_SHEET_NAME)
    summary_sheet.append(OUTPUT_HEADERS)
    for row in rows:
        summary_sheet.append(row)
    _style_summary_sheet(summary_sheet, len(rows) + 1, merge_ranges)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="把请假导出表整理为原表 + 精简明细格式。")
    parser.add_argument("--input", "-i", required=True, help="请假导出 Excel 文件")
    parser.add_argument("--output", "-o", help="输出 Excel 文件，默认保存在输入文件同目录")
    args = parser.parse_args()

    output_path = build_leave_summary(args.input, args.output)
    print(f"已生成：{output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
