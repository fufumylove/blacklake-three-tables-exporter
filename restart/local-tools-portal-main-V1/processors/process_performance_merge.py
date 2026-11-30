from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from difflib import get_close_matches
from io import BytesIO
from pathlib import Path
import math
import re
import zipfile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


PROCESS_REQUIRED_HEADERS = ("序号", "工序编号", "工序名称")
PERFORMANCE_REQUIRED_HEADERS = (
    "序号",
    "产品编号",
    "产品名称",
    "工序名称",
    "工资单价（元）",
    "更新时间",
)
NAME_ALIASES = {
    "包装.吹灰": "包装+吹灰",
    "过针检": "过检针",
    "套PE袋": "套袋",
    "袋口车主拉链": "袋车主拉链",
    "装箱打箱": "装箱+打箱",
}
MAX_ARCHIVE_MEMBERS = 20_000
MAX_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
THIN = Side(style="thin", color="D8DEE8")
BODY_BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEADER_FILL = PatternFill(fill_type="solid", fgColor="1F4E78")
HEADER_FONT = Font(name="宋体", size=11, bold=True, color="FFFFFF")
BODY_FONT = Font(name="宋体", size=11)
UNMATCHED_FILL = PatternFill(fill_type="solid", fgColor="FFF2CC")


@dataclass(frozen=True)
class ProcessPerformanceMergeResult:
    workbook_bytes: bytes
    output_name: str
    process_rows: int
    matched_rows: int
    unmatched_rows: int
    duplicate_keys: int


def process_performance_output_name() -> str:
    return "工序绩效合并结果.xlsx"


def _validate_xlsx_package(path: Path, label: str) -> None:
    if path.suffix.lower() != ".xlsx":
        raise ValueError(f"{label}只支持 .xlsx 格式。")
    if not zipfile.is_zipfile(path):
        raise ValueError(f"{label}不是有效的 .xlsx 工作簿，请重新导出后上传。")

    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise ValueError(f"{label}包含的文件数量异常，已停止处理。")
            total_size = 0
            for member in members:
                member_path = Path(member.filename)
                if member.flag_bits & 0x1:
                    raise ValueError(f"{label}已加密，暂时无法处理。")
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise ValueError(f"{label}内部路径异常，已停止处理。")
                total_size += member.file_size
                if total_size > MAX_UNCOMPRESSED_BYTES:
                    raise ValueError(f"{label}解压后超过 250 MB，请拆分后再处理。")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{label}不是有效的 .xlsx 工作簿，请重新导出后上传。") from exc


def _normalize_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    text = str(value).strip().replace("\u3000", " ")
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"\s+", " ", text)
    for old, new in NAME_ALIASES.items():
        text = text.replace(old, new)
    return text


def _header_text(value: object) -> str:
    return str(value or "").strip().replace("\u3000", " ")


def _extract_product_code(process_code: object) -> str:
    text = _normalize_text(process_code)
    return text.rsplit("-", 1)[0] if "-" in text else text


def _number(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _sort_number(value: object) -> float:
    number = _number(value)
    return number if number is not None else float("-inf")


def _timestamp(value: object) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    text = _normalize_text(value)
    if not text:
        return float("-inf")
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return float("-inf")


def _price_text(values: list[object]) -> str:
    formatted: list[str] = []
    for value in values:
        number = _number(value)
        if number is None:
            continue
        text = str(int(number)) if number.is_integer() else f"{number:.6g}"
        if text not in formatted:
            formatted.append(text)
    return ", ".join(formatted)


def _read_rows(path: Path, label: str, required_headers: tuple[str, ...]) -> tuple[list[str], list[dict[str, object]]]:
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError(f"无法读取{label}：{exc}") from exc
    try:
        sheet = workbook.worksheets[0]
        headers = [_header_text(cell.value) for cell in sheet[1]]
        missing = [header for header in required_headers if header not in headers]
        if missing:
            raise ValueError(f"{label}缺少必要列：{'、'.join(missing)}。")
        if len(headers) != len(set(headers)):
            raise ValueError(f"{label}第一行存在重复表头，请先整理后再上传。")

        rows: list[dict[str, object]] = []
        for values in sheet.iter_rows(min_row=2, values_only=True):
            if not any(value not in (None, "") for value in values):
                continue
            rows.append({header: value for header, value in zip(headers, values)})
        if not rows:
            raise ValueError(f"{label}没有可处理的数据行。")
        return headers, rows
    finally:
        workbook.close()


def _preferred_performance_row(group: list[dict[str, object]]) -> tuple[dict[str, object], str]:
    non_zero = [row for row in group if (_number(row.get("工资单价（元）")) or 0) != 0]
    candidates = non_zero or group
    preferred = max(
        candidates,
        key=lambda row: (_timestamp(row.get("更新时间")), _sort_number(row.get("序号"))),
    )
    prices = {
        round(number, 6)
        for row in group
        if (number := _number(row.get("工资单价（元）"))) is not None
    }
    non_zero_prices = {value for value in prices if value != 0}
    if len(group) == 1:
        note = "唯一配置"
    elif len(prices) == 1:
        note = "重复配置但单价一致，保留最新一条"
    elif len(non_zero_prices) == 1 and 0 in prices:
        note = "重复配置同时存在 0 和非 0 单价，优先保留非 0 单价"
    else:
        note = "重复配置存在多个单价，已优先保留最新记录，请人工复核"
    return preferred, note


def _build_performance_lookup(rows: list[dict[str, object]]):
    grouped: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        product_code = _normalize_text(row.get("产品编号"))
        process_name = _normalize_text(row.get("工序名称"))
        grouped[(product_code, process_name)].append(row)

    resolved: dict[tuple[str, str], dict[str, object]] = {}
    duplicates: list[dict[str, object]] = []
    suggestions: dict[str, list[str]] = defaultdict(list)
    for key, group in grouped.items():
        preferred, note = _preferred_performance_row(group)
        product_code, process_name = key
        candidate_text = _price_text([row.get("工资单价（元）") for row in group])
        resolved[key] = {
            "产品名称": preferred.get("产品名称"),
            "绩效工序名称": preferred.get("工序名称"),
            "工资单价（元）": _number(preferred.get("工资单价（元）")),
            "绩效配置行数": len(group),
            "绩效单价候选": candidate_text,
            "绩效处理说明": note,
            "绩效更新时间": preferred.get("更新时间"),
        }
        suggestions[product_code].append(process_name)
        if len(group) > 1:
            original_names = list(dict.fromkeys(_normalize_text(row.get("工序名称")) for row in group))
            duplicates.append(
                {
                    "产品编号": product_code,
                    "产品名称": preferred.get("产品名称"),
                    "规范化工序名称": process_name,
                    "原始绩效工序名称": " | ".join(original_names),
                    "重复条数": len(group),
                    "单价候选": candidate_text,
                    "保留单价": _number(preferred.get("工资单价（元）")),
                    "处理说明": note,
                }
            )
    return resolved, duplicates, suggestions


def _format_workbook(workbook: Workbook) -> None:
    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        sheet.sheet_view.showGridLines = False
        sheet.row_dimensions[1].height = 28
        for cell in sheet[1]:
            cell.fill = HEADER_FILL
            cell.font = HEADER_FONT
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = BODY_BORDER

        for row in sheet.iter_rows(min_row=2):
            status = ""
            for cell in row:
                cell.font = BODY_FONT
                cell.alignment = Alignment(vertical="center", wrap_text=False)
                cell.border = BODY_BORDER
                if sheet.cell(1, cell.column).value == "匹配状态":
                    status = str(cell.value or "")
            if status == "未匹配":
                for cell in row:
                    cell.fill = UNMATCHED_FILL

        for column_index in range(1, sheet.max_column + 1):
            header = str(sheet.cell(1, column_index).value or "")
            max_length = len(header)
            for row_index in range(2, min(sheet.max_row, 200) + 1):
                value = sheet.cell(row_index, column_index).value
                max_length = max(max_length, len(str(value or "")))
            width = min(max(max_length * 1.1 + 2, 10), 42)
            sheet.column_dimensions[get_column_letter(column_index)].width = width


def merge_process_performance_workbooks(
    process_path: Path,
    performance_path: Path,
) -> ProcessPerformanceMergeResult:
    process_path = Path(process_path).expanduser().resolve()
    performance_path = Path(performance_path).expanduser().resolve()
    _validate_xlsx_package(process_path, "工序文件")
    _validate_xlsx_package(performance_path, "绩效工资配置文件")

    process_headers, process_rows = _read_rows(
        process_path, "工序文件", PROCESS_REQUIRED_HEADERS
    )
    _, performance_rows = _read_rows(
        performance_path, "绩效工资配置文件", PERFORMANCE_REQUIRED_HEADERS
    )
    lookup, duplicates, suggestions = _build_performance_lookup(performance_rows)
    performance_products = {key[0] for key in lookup}

    extra_headers = [
        "工资单价（元）",
        "匹配状态",
        "未匹配原因",
        "相近绩效工序建议",
        "绩效配置行数",
        "绩效单价候选",
        "绩效处理说明",
        "绩效更新时间",
    ]
    output_headers = list(PROCESS_REQUIRED_HEADERS) + extra_headers
    result_rows: list[dict[str, object]] = []
    for source_row in process_rows:
        product_code = _extract_product_code(source_row.get("工序编号"))
        normalized_name = _normalize_text(source_row.get("工序名称"))
        performance = lookup.get((product_code, normalized_name))
        matched = performance is not None and performance.get("工资单价（元）") is not None
        row = dict(source_row)
        row.update({"产品编号": product_code, "规范化工序名称": normalized_name})
        if performance:
            row.update(performance)
        row["匹配状态"] = "已匹配" if matched else "未匹配"
        row["未匹配原因"] = ""
        row["相近绩效工序建议"] = ""
        if not matched:
            if re.search(r"[\u4e00-\u9fff]", product_code):
                row["未匹配原因"] = "工序编号前段包含中文，产品编号提取结果可疑"
            elif product_code not in performance_products:
                row["未匹配原因"] = "绩效表缺少该产品编号"
            else:
                row["未匹配原因"] = "该产品下缺少对应工序配置"
                matches = get_close_matches(
                    normalized_name,
                    suggestions.get(product_code, []),
                    n=1,
                    cutoff=0.55,
                )
                row["相近绩效工序建议"] = matches[0] if matches else ""
        result_rows.append(row)

    matched_rows = sum(row["匹配状态"] == "已匹配" for row in result_rows)
    unmatched = [row for row in result_rows if row["匹配状态"] == "未匹配"]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "匹配结果"
    sheet.append(output_headers)
    for row in result_rows:
        sheet.append([row.get(header, "") for header in output_headers])
    unmatched_sheet = workbook.create_sheet("未匹配工序")
    unmatched_sheet.append(output_headers)
    for row in unmatched:
        unmatched_sheet.append([row.get(header, "") for header in output_headers])
    duplicate_sheet = workbook.create_sheet("绩效重复配置")
    duplicate_headers = [
        "产品编号", "产品名称", "规范化工序名称", "原始绩效工序名称",
        "重复条数", "单价候选", "保留单价", "处理说明",
    ]
    duplicate_sheet.append(duplicate_headers)
    for row in duplicates or [{"处理说明": "绩效表没有重复配置键。"}]:
        duplicate_sheet.append([row.get(header, "") for header in duplicate_headers])
    _format_workbook(workbook)

    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return ProcessPerformanceMergeResult(
        workbook_bytes=output.getvalue(),
        output_name=process_performance_output_name(),
        process_rows=len(process_rows),
        matched_rows=matched_rows,
        unmatched_rows=len(unmatched),
        duplicate_keys=len(duplicates),
    )
