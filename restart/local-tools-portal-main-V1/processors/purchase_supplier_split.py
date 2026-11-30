from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.utils.datetime import from_excel
from openpyxl.worksheet.worksheet import Worksheet


MAX_HEADER_SCAN_ROWS = 20
MAX_HEADER_SCAN_COLS = 300
BLANK_ROW_STOP = 50
SUPPLIER_HEADER = "供应商"
SUMMARY_ROW_LABELS = {"汇总", "合计", "总计"}
UPDATE_SUFFIX_PATTERN = re.compile(r"(?P<suffix>[（(]\s*更新[^）)]*[）)])\s*$")
INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
TABLE_AUTOFILTER_PATTERN = re.compile(
    rb"<autoFilter\b[^>]*/>|<autoFilter\b[^>]*>.*?</autoFilter>",
    re.DOTALL,
)


@dataclass(frozen=True)
class SupplierSplitResult:
    archive_bytes: bytes
    output_name: str
    output_names: list[str]
    sheet_name: str
    supplier_count: int
    row_count: int
    skipped_row_count: int


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"none", "null", "nan", "undefined"}:
        return ""
    return text


def _header_key(value: Any) -> str:
    return re.sub(r"\s+", "", clean_text(value)).lower()


def _is_skipped_supplier(value: Any) -> bool:
    text = clean_text(value)
    if not text:
        return True
    compact = re.sub(r"[^A-Z0-9]+", "", text.upper())
    return compact == "NA"


def _safe_member_name(name: str) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", clean_text(name))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    return cleaned or "拆分结果.xlsx"


def _dedupe_name(name: str, used_names: set[str]) -> str:
    safe_name = _safe_member_name(name)
    if safe_name not in used_names:
        used_names.add(safe_name)
        return safe_name

    path = Path(safe_name)
    stem = path.stem or "拆分结果"
    suffix = path.suffix or ".xlsx"
    index = 2
    while True:
        candidate = f"{stem}-{index}{suffix}"
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
        index += 1


def _supplier_output_name(source_name: str, supplier: str) -> str:
    path = Path(source_name)
    suffix = path.suffix if path.suffix.lower() in {".xlsx", ".xlsm"} else ".xlsx"
    stem = path.stem or "出货明细"
    match = UPDATE_SUFFIX_PATTERN.search(stem)
    if match:
        base = stem[: match.start()].rstrip(" -_")
        return f"{base}-{supplier}{match.group('suffix')}{suffix}"
    return f"{stem}-{supplier}{suffix}"


def _archive_output_name(source_name: str) -> str:
    stem = Path(source_name).stem or "出货明细"
    return _safe_member_name(f"{stem}-按供应商拆分.zip")


def _find_supplier_sheet(workbook) -> tuple[Worksheet, int, int, int]:
    for ws in workbook.worksheets:
        max_col = min(ws.max_column, MAX_HEADER_SCAN_COLS)
        for row in range(1, min(ws.max_row, MAX_HEADER_SCAN_ROWS) + 1):
            header_cols = [
                col
                for col in range(1, max_col + 1)
                if clean_text(ws.cell(row, col).value)
            ]
            if not header_cols:
                continue
            supplier_col = next(
                (
                    col
                    for col in header_cols
                    if _header_key(ws.cell(row, col).value) == _header_key(SUPPLIER_HEADER)
                ),
                None,
            )
            if supplier_col is None:
                continue
            return ws, row, supplier_col, max(header_cols)
    raise ValueError("没有找到表头为“供应商”的工作表。")


def _row_has_values(ws: Worksheet, row: int, max_col: int) -> bool:
    return any(clean_text(ws.cell(row, col).value) for col in range(1, max_col + 1))


def _is_summary_row(ws: Worksheet, row: int, max_col: int) -> bool:
    for col in range(1, max_col + 1):
        label = re.sub(r"\s+", "", clean_text(ws.cell(row, col).value)).rstrip(":：")
        if label in SUMMARY_ROW_LABELS:
            return True
    return False


def _collect_supplier_rows(
    ws: Worksheet,
    *,
    header_row: int,
    supplier_col: int,
    max_col: int,
) -> tuple[dict[str, list[int]], int, int]:
    candidate_rows: list[tuple[int, str]] = []
    blank_streak = 0
    for row in range(header_row + 1, ws.max_row + 1):
        if not _row_has_values(ws, row, max_col):
            blank_streak += 1
            if blank_streak >= BLANK_ROW_STOP:
                break
            continue
        blank_streak = 0
        supplier = clean_text(ws.cell(row, supplier_col).value)
        candidate_rows.append((row, supplier))

    if candidate_rows and _is_summary_row(ws, candidate_rows[-1][0], max_col):
        candidate_rows.pop()

    supplier_rows: dict[str, list[int]] = {}
    skipped_count = 0
    for row, supplier in candidate_rows:
        if _is_skipped_supplier(supplier):
            skipped_count += 1
            continue
        supplier_rows.setdefault(supplier, []).append(row)

    last_data_row = candidate_rows[-1][0] if candidate_rows else header_row
    return supplier_rows, skipped_count, last_data_row


def _cell_has_formula(value: Any, data_type: str) -> bool:
    return data_type == "f" or (isinstance(value, str) and value.startswith("="))


def _replace_formulas_with_cached_values(
    formula_ws: Worksheet,
    values_ws: Worksheet,
    *,
    max_col: int,
    max_row: int,
) -> int:
    replaced_count = 0
    for row in formula_ws.iter_rows(
        min_row=1,
        max_row=max_row,
        min_col=1,
        max_col=max_col,
    ):
        for cell in row:
            if not _cell_has_formula(cell.value, cell.data_type):
                continue
            cell.value = values_ws.cell(row=cell.row, column=cell.column).value
            replaced_count += 1
    return replaced_count


def _trim_extra_columns(source_ws: Worksheet, *, max_col: int) -> None:
    if source_ws.max_column > max_col:
        source_ws.delete_cols(max_col + 1, source_ws.max_column - max_col)


def _trim_extra_rows(source_ws: Worksheet, *, max_row: int) -> None:
    cells = getattr(source_ws, "_cells", None)
    if isinstance(cells, dict):
        for key in list(cells):
            row_index = key[0]
            if row_index > max_row:
                del cells[key]
        for row_index in list(source_ws.row_dimensions):
            if row_index > max_row:
                del source_ws.row_dimensions[row_index]
        return

    if source_ws.max_row > max_row:
        source_ws.delete_rows(max_row + 1, source_ws.max_row - max_row)


def _strip_table_auto_filters(workbook_bytes: bytes) -> bytes:
    input_buffer = BytesIO(workbook_bytes)
    output_buffer = BytesIO()
    with zipfile.ZipFile(input_buffer, "r") as source_archive:
        with zipfile.ZipFile(output_buffer, "w", compression=zipfile.ZIP_DEFLATED) as target_archive:
            for member in source_archive.infolist():
                data = source_archive.read(member.filename)
                if member.filename.startswith("xl/tables/") and member.filename.endswith(".xml"):
                    data = TABLE_AUTOFILTER_PATTERN.sub(b"", data)
                target_archive.writestr(member, data)
    output_buffer.seek(0)
    return output_buffer.getvalue()


def _keep_only_sheet(workbook, sheet_name: str) -> Worksheet:
    target_ws = workbook[sheet_name]
    for worksheet in list(workbook.worksheets):
        if worksheet.title != sheet_name:
            workbook.remove(worksheet)
    return target_ws


def _delete_rows_except(source_ws: Worksheet, *, header_row: int, rows: list[int]) -> None:
    last_row = source_ws.max_row
    for source_row in sorted(rows, reverse=True):
        if source_row > last_row:
            continue
        if last_row > source_row:
            source_ws.delete_rows(source_row + 1, last_row - source_row)
        last_row = source_row - 1
    if last_row > header_row:
        source_ws.delete_rows(header_row + 1, last_row - header_row)


def _unhide_rows_and_columns(source_ws: Worksheet, *, max_col: int) -> None:
    for row_dimension in source_ws.row_dimensions.values():
        row_dimension.hidden = False
    for col in range(1, max_col + 1):
        source_ws.column_dimensions[get_column_letter(col)].hidden = False


def _update_table_ranges(source_ws: Worksheet, *, header_row: int, max_col: int, row_count: int) -> None:
    source_ws.auto_filter.ref = None
    last_row = header_row + row_count
    for table in source_ws.tables.values():
        min_col, min_row, table_max_col, max_row = range_boundaries(table.ref)
        if not (min_row <= header_row <= max_row):
            continue
        capped_max_col = min(table_max_col, max_col)
        table.totalsRowCount = 0
        table.totalsRowShown = False
        for table_column in table.tableColumns:
            table_column.totalsRowFunction = None
            table_column.totalsRowLabel = None
            table_column.totalsRowFormula = None
            table_column.totalsRowDxfId = None
            table_column.totalsRowCellStyle = None
        table.ref = f"{get_column_letter(min_col)}{min_row}:{get_column_letter(capped_max_col)}{last_row}"


def _build_supplier_workbook_from_source(
    source_workbook_bytes: bytes,
    *,
    sheet_name: str,
    header_row: int,
    max_col: int,
    rows: list[int],
) -> bytes:
    output_wb = load_workbook(BytesIO(source_workbook_bytes), data_only=False)
    try:
        output_ws = _keep_only_sheet(output_wb, sheet_name)
        if output_ws.max_column > max_col:
            output_ws.delete_cols(max_col + 1, output_ws.max_column - max_col)
        _delete_rows_except(output_ws, header_row=header_row, rows=rows)
        _unhide_rows_and_columns(output_ws, max_col=max_col)
        _update_table_ranges(output_ws, header_row=header_row, max_col=max_col, row_count=len(rows))
        buffer = BytesIO()
        output_wb.save(buffer)
        workbook_bytes = buffer.getvalue()
    finally:
        output_wb.close()
    return _strip_table_auto_filters(workbook_bytes)


def _update_date(value: Any, epoch) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            parsed = from_excel(value, epoch=epoch)
            return parsed.date() if isinstance(parsed, datetime) else None
        except (ValueError, OverflowError):
            return None
    text = clean_text(value)
    text = text.replace("年", "-").replace("月", "-").replace("日", "")
    text = re.sub(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})", r"\1-\2-\3", text.replace("/", "-"))
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?", text)
    if match:
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError:
            pass
    return None


def split_shipment_workbook_by_supplier(
    path: Path, *, date_filter: str = "all", filter_date: str = ""
) -> SupplierSplitResult:
    if date_filter not in {"all", "before", "after"}:
        raise ValueError("请选择全部供应商、日期之前或日期之后。")
    cutoff = None
    if date_filter != "all":
        try:
            cutoff = date.fromisoformat(filter_date)
        except (ValueError, TypeError):
            raise ValueError("启用更新日期筛选时，请选择有效的日期。") from None
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("请上传 .xlsx 或 .xlsm 格式的出货明细。")

    workbook = load_workbook(path, data_only=False)
    values_workbook = load_workbook(path, data_only=True)
    try:
        source_ws, header_row, supplier_col, max_col = _find_supplier_sheet(workbook)
        sheet_name = source_ws.title
        values_ws = values_workbook[sheet_name]
        supplier_rows, skipped_count, last_data_row = _collect_supplier_rows(
            values_ws,
            header_row=header_row,
            supplier_col=supplier_col,
            max_col=max_col,
        )
        if not supplier_rows:
            raise ValueError("没有可拆分的供应商行，空供应商和 N/A 行不会生成文件。")

        if cutoff is not None:
            date_cols = [
                col for col in range(1, max_col + 1)
                if _header_key(source_ws.cell(header_row, col).value) == "更新日期"
            ]
            if len(date_cols) != 1:
                raise ValueError("启用日期筛选需要在供应商所在表头行找到唯一的“更新日期”列。")
            selected = {}
            for supplier, rows in supplier_rows.items():
                for row in rows:
                    updated = _update_date(values_ws.cell(row, date_cols[0]).value, workbook.epoch)
                    if updated is not None and (
                        (date_filter == "before" and updated <= cutoff)
                        or (date_filter == "after" and updated >= cutoff)
                    ):
                        selected[supplier] = rows
                        break
            supplier_rows = selected
            if not supplier_rows:
                raise ValueError("所选更新日期范围内没有供应商，不生成拆分包。请检查日期条件；空白或无法识别的更新日期不参与筛选。")

        _replace_formulas_with_cached_values(source_ws, values_ws, max_col=max_col, max_row=last_data_row)
        _trim_extra_columns(source_ws, max_col=max_col)
        _trim_extra_rows(source_ws, max_row=last_data_row)
        source_buffer = BytesIO()
        workbook.save(source_buffer)
        value_source_bytes = source_buffer.getvalue()

        zip_buffer = BytesIO()
        output_names: list[str] = []
        used_names: set[str] = set()
        with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for supplier, rows in supplier_rows.items():
                output_name = _dedupe_name(_supplier_output_name(path.name, supplier), used_names)
                archive.writestr(
                    output_name,
                    _build_supplier_workbook_from_source(
                        value_source_bytes,
                        sheet_name=sheet_name,
                        header_row=header_row,
                        max_col=max_col,
                        rows=rows,
                    ),
                )
                output_names.append(output_name)

        zip_buffer.seek(0)
        return SupplierSplitResult(
            archive_bytes=zip_buffer.getvalue(),
            output_name=_archive_output_name(path.name),
            output_names=output_names,
            sheet_name=sheet_name,
            supplier_count=len(output_names),
            row_count=sum(len(rows) for rows in supplier_rows.values()),
            skipped_row_count=skipped_count,
        )
    finally:
        workbook.close()
        values_workbook.close()
