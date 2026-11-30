from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Sequence

import pdfplumber
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


MAX_EXCEL_CELL_LENGTH = 32767
MAX_LAYOUT_PAGES = 200
MAX_SEPARATE_TABLE_SHEETS = 80
INVALID_SHEET_NAME_CHARS = re.compile(r"[\[\]\:\*\?\/\\]")
LAYOUT_COLUMN_UNIT = 18.0
LAYOUT_ROW_UNIT = 10.0
CUSTOMS_COLUMN_WIDTHS = [
    9.05,
    2.16,
    5.54,
    5.09,
    5.36,
    5.36,
    6.15,
    6.15,
    5.05,
    5.05,
    10.26,
    6.56,
    6.75,
    5.96,
    4.54,
]
CUSTOMS_TABLE_BOUNDARY_COLUMNS = [
    (37.50, 1),
    (161.69, 5),
    (190.98, 6),
    (220.25, 7),
    (256.61, 8),
    (292.96, 9),
    (323.25, 10),
    (353.54, 11),
    (415.13, 12),
    (454.51, 13),
    (557.50, 16),
]
CUSTOMS_PRODUCT_SEGMENTS = [
    (1, 3, 37.5, 130.0),
    (4, 6, 130.0, 222.0),
    (7, 8, 222.0, 292.96),
    (9, 10, 292.96, 353.54),
    (11, 11, 353.54, 415.13),
    (12, 13, 415.13, 507.5),
    (14, 15, 507.5, 557.5),
]
CUSTOMS_FONT_NAME = "SimHei"


@dataclass
class PdfSummary:
    source_file: str
    page_count: int
    table_count: int
    text_line_count: int
    status: str
    note: str


@dataclass
class PdfTable:
    source_file: str
    page_number: int
    table_number: int
    rows: list[list[str]]


@dataclass
class PdfTextLine:
    source_file: str
    page_number: int
    line_number: int
    text: str


@dataclass
class PdfLayoutText:
    text: str
    x0: float
    top: float


@dataclass
class PdfLayoutCell:
    x0: float
    top: float
    x1: float
    bottom: float


@dataclass
class PdfPageLayout:
    source_file: str
    page_number: int
    width: float
    height: float
    texts: list[PdfLayoutText]
    cells: list[PdfLayoutCell]


@dataclass(frozen=True)
class PdfExcelOutputFile:
    filename: str
    content: bytes


def _natural_sort_key(path: Path) -> list[object]:
    parts = re.split(r"(\d+)", path.name.lower())
    return [int(part) if part.isdigit() else part for part in parts]


def _normalize_cell(value: object) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    normalized = "\n".join(line for line in lines if line)
    if len(normalized) > MAX_EXCEL_CELL_LENGTH:
        return f"{normalized[: MAX_EXCEL_CELL_LENGTH - 12]}...(已截断)"
    return normalized


def _text_lines(text: str) -> list[str]:
    return [line for line in (_normalize_cell(line) for line in text.splitlines()) if line]


def _normalize_table(raw_table: Sequence[Sequence[object | None]] | None) -> list[list[str]]:
    rows: list[list[str]] = []
    for raw_row in raw_table or []:
        row = [_normalize_cell(cell) for cell in raw_row]
        if any(row):
            rows.append(row)
    return rows


def _layout_row(top: float) -> int:
    return max(int(float(top) / LAYOUT_ROW_UNIT) + 1, 1)


def _layout_column(x0: float) -> int:
    return max(int(float(x0) / LAYOUT_COLUMN_UNIT) + 1, 1)


def _safe_sheet_name(name: str, used_names: set[str]) -> str:
    cleaned = INVALID_SHEET_NAME_CHARS.sub("_", name).strip().strip("'") or "Sheet"
    cleaned = cleaned[:31]
    candidate = cleaned
    index = 2
    while candidate in used_names:
        suffix = f"_{index}"
        candidate = f"{cleaned[: 31 - len(suffix)]}{suffix}"
        index += 1
    used_names.add(candidate)
    return candidate


def _autosize_worksheet(worksheet) -> None:
    for column_cells in worksheet.columns:
        max_len = 0
        for cell in column_cells:
            if cell.value is None:
                continue
            parts = str(cell.value).splitlines() or [""]
            max_len = max(max_len, max(len(part) for part in parts))
            cell.alignment = Alignment(vertical="top", wrap_text=True)
        worksheet.column_dimensions[column_cells[0].column_letter].width = min(max(max_len + 2, 10), 60)


def _write_sheet(worksheet, headers: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
    worksheet.append(list(headers))
    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="EEF2FF")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for row in rows:
        worksheet.append(list(row))
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    _autosize_worksheet(worksheet)


def _with_border_side(current_side, replacement_side):
    return replacement_side if replacement_side.style else current_side


def _apply_layout_border(worksheet, layout_cell: PdfLayoutCell, thin_side: Side) -> None:
    start_row = _layout_row(layout_cell.top)
    end_row = max(_layout_row(layout_cell.bottom), start_row)
    start_col = _layout_column(layout_cell.x0)
    end_col = max(_layout_column(layout_cell.x1), start_col)

    for row_index in range(start_row, end_row + 1):
        for column_index in range(start_col, end_col + 1):
            cell = worksheet.cell(row=row_index, column=column_index)
            current = cell.border
            cell.border = Border(
                left=_with_border_side(current.left, thin_side if column_index == start_col else Side()),
                right=_with_border_side(current.right, thin_side if column_index == end_col else Side()),
                top=_with_border_side(current.top, thin_side if row_index == start_row else Side()),
                bottom=_with_border_side(current.bottom, thin_side if row_index == end_row else Side()),
            )


def _write_layout_sheet(workbook: Workbook, layout: PdfPageLayout, used_sheet_names: set[str], sequence: int) -> None:
    stem = Path(layout.source_file).stem
    sheet_name = _safe_sheet_name(f"版式{sequence:03d}_{stem}_P{layout.page_number}", used_sheet_names)
    worksheet = workbook.create_sheet(sheet_name)
    worksheet.sheet_view.showGridLines = False
    worksheet.page_setup.orientation = "landscape" if layout.width > layout.height else "portrait"
    worksheet.page_setup.fitToWidth = 1
    worksheet.page_setup.fitToHeight = 1
    worksheet.sheet_properties.pageSetUpPr.fitToPage = True
    worksheet.freeze_panes = None

    max_row = max(_layout_row(layout.height) + 2, 10)
    max_col = max(_layout_column(layout.width) + 2, 10)
    for column_index in range(1, max_col + 1):
        worksheet.column_dimensions[worksheet.cell(row=1, column=column_index).column_letter].width = 3.2
    for row_index in range(1, max_row + 1):
        worksheet.row_dimensions[row_index].height = 12

    thin_side = Side(style="thin", color="A0A7B4")
    for cell_box in layout.cells:
        _apply_layout_border(worksheet, cell_box, thin_side)

    for text in layout.texts:
        row_index = min(_layout_row(text.top), max_row)
        column_index = min(_layout_column(text.x0), max_col)
        cell = worksheet.cell(row=row_index, column=column_index)
        cell.value = text.text if cell.value in (None, "") else f"{cell.value} {text.text}"
        cell.font = Font(name="Arial", size=8)
        cell.alignment = Alignment(vertical="top", wrap_text=False)


def _pdf_files(pdf_dir: Path) -> list[Path]:
    return sorted(
        [
            path
            for path in Path(pdf_dir).iterdir()
            if path.is_file() and path.suffix.lower() == ".pdf" and not path.name.startswith("._")
        ],
        key=_natural_sort_key,
    )


def _extract_pdf(pdf_path: Path) -> tuple[PdfSummary, list[PdfTable], list[PdfTextLine], list[PdfPageLayout]]:
    tables: list[PdfTable] = []
    text_lines: list[PdfTextLine] = []
    layouts: list[PdfPageLayout] = []
    table_count = 0
    page_count = 0
    notes: list[str] = []

    try:
        with pdfplumber.open(pdf_path) as pdf:
            page_count = len(pdf.pages)
            for page_number, page in enumerate(pdf.pages, start=1):
                page_text = page.extract_text() or ""
                for line_number, line in enumerate(_text_lines(page_text), start=1):
                    text_lines.append(
                        PdfTextLine(
                            source_file=pdf_path.name,
                            page_number=page_number,
                            line_number=line_number,
                            text=line,
                        )
                    )

                layout_texts: list[PdfLayoutText] = []
                layout_cells: list[PdfLayoutCell] = []
                try:
                    for word in page.extract_words(x_tolerance=1, y_tolerance=3, keep_blank_chars=False) or []:
                        text = _normalize_cell(word.get("text"))
                        if text:
                            layout_texts.append(
                                PdfLayoutText(
                                    text=text,
                                    x0=float(word.get("x0") or 0),
                                    top=float(word.get("top") or 0),
                                )
                            )
                except Exception as exc:
                    notes.append(f"第 {page_number} 页版式文字提取失败：{exc}")

                try:
                    found_tables = page.find_tables() or []
                    page_tables = [table.extract() for table in found_tables]
                    for table in found_tables:
                        for cell_box in table.cells or []:
                            if not cell_box or len(cell_box) != 4 or any(value is None for value in cell_box):
                                continue
                            layout_cells.append(
                                PdfLayoutCell(
                                    x0=float(cell_box[0]),
                                    top=float(cell_box[1]),
                                    x1=float(cell_box[2]),
                                    bottom=float(cell_box[3]),
                                )
                            )
                except Exception as exc:
                    try:
                        page_tables = page.extract_tables() or []
                    except Exception:
                        page_tables = []
                    notes.append(f"第 {page_number} 页表格线提取失败：{exc}")

                for page_table_number, raw_table in enumerate(page_tables, start=1):
                    rows = _normalize_table(raw_table)
                    if not rows:
                        continue
                    table_count += 1
                    tables.append(
                        PdfTable(
                            source_file=pdf_path.name,
                            page_number=page_number,
                            table_number=page_table_number,
                            rows=rows,
                        )
                    )

                layouts.append(
                    PdfPageLayout(
                        source_file=pdf_path.name,
                        page_number=page_number,
                        width=float(page.width),
                        height=float(page.height),
                        texts=layout_texts,
                        cells=layout_cells,
                    )
                )

        if table_count or text_lines:
            status = "已提取"
        else:
            status = "未识别"
            notes.append("未提取到可选中文本或表格，可能是扫描件或图片型 PDF。")
    except Exception as exc:
        status = "失败"
        notes.append(str(exc))

    summary = PdfSummary(
        source_file=pdf_path.name,
        page_count=page_count,
        table_count=table_count,
        text_line_count=len(text_lines),
        status=status,
        note="；".join(notes),
    )
    return summary, tables, text_lines, layouts


def pdf_to_excel_output_name(folder_name: str) -> str:
    safe_name = _safe_output_stem(folder_name)
    return f"{safe_name}.xlsx"


def pdf_to_excel_archive_name(folder_name: str) -> str:
    safe_name = _safe_output_stem(folder_name)
    return f"{safe_name}_PDF转Excel.zip"


def _safe_output_stem(name: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff\-]+", "", name, flags=re.UNICODE) or "PDF"


def _words_from_page(page) -> list[dict[str, object]]:
    return page.extract_words(x_tolerance=1, y_tolerance=3, keep_blank_chars=False) or []


def _group_words_by_line(words: Sequence[dict[str, object]], tolerance: float = 3.5) -> list[list[dict[str, object]]]:
    lines: list[list[dict[str, object]]] = []
    for word in sorted(words, key=lambda item: (float(item.get("top") or 0), float(item.get("x0") or 0))):
        top = float(word.get("top") or 0)
        if not lines:
            lines.append([word])
            continue
        line_top = sum(float(item.get("top") or 0) for item in lines[-1]) / len(lines[-1])
        if abs(top - line_top) <= tolerance:
            lines[-1].append(word)
        else:
            lines.append([word])
    for line in lines:
        line.sort(key=lambda item: float(item.get("x0") or 0))
    return lines


def _line_text(words: Sequence[dict[str, object]]) -> str:
    pieces: list[str] = []
    previous_x1: float | None = None
    for word in sorted(words, key=lambda item: float(item.get("x0") or 0)):
        text = _normalize_cell(word.get("text"))
        if not text:
            continue
        if previous_x1 is not None:
            gap = float(word.get("x0") or 0) - previous_x1
            spaces = 1 if gap < 8 else min(max(int(gap / 4), 2), 28)
            pieces.append(" " * spaces)
        pieces.append(text)
        previous_x1 = float(word.get("x1") or word.get("x0") or 0)
    return "".join(pieces).strip()


def _text_from_words(words: Sequence[dict[str, object]]) -> str:
    lines = [_line_text(line) for line in _group_words_by_line(words)]
    return _normalize_cell("\n".join(line for line in lines if line))


def _words_in_region(
    words: Sequence[dict[str, object]],
    x0: float,
    x1: float,
    top: float,
    bottom: float,
    *,
    x_margin: float = 1.5,
    y_margin: float = 1.5,
) -> list[dict[str, object]]:
    selected: list[dict[str, object]] = []
    for word in words:
        word_x0 = float(word.get("x0") or 0)
        word_x1 = float(word.get("x1") or word_x0)
        word_top = float(word.get("top") or 0)
        word_bottom = float(word.get("bottom") or word_top)
        center_x = (word_x0 + word_x1) / 2
        center_y = (word_top + word_bottom) / 2
        if x0 - x_margin <= center_x <= x1 + x_margin and top - y_margin <= center_y <= bottom + y_margin:
            selected.append(word)
    return selected


def _set_customs_column_widths(worksheet) -> None:
    for column_index, width in enumerate(CUSTOMS_COLUMN_WIDTHS, start=1):
        worksheet.column_dimensions[get_column_letter(column_index)].width = width


def _customs_font(size: float = 8) -> Font:
    return Font(name=CUSTOMS_FONT_NAME, size=size)


def _outline_border(row_index: int, column_index: int, start_row: int, end_row: int, start_col: int, end_col: int) -> Border:
    thin = Side(style="thin", color="000000")
    return Border(
        left=thin if column_index == start_col else Side(),
        right=thin if column_index == end_col else Side(),
        top=thin if row_index == start_row else Side(),
        bottom=thin if row_index == end_row else Side(),
    )


def _write_merged_range(
    worksheet,
    start_row: int,
    start_col: int,
    end_row: int,
    end_col: int,
    value: str = "",
    *,
    font_size: float = 8,
    horizontal: str = "left",
    vertical: str = "top",
    border: bool = True,
) -> None:
    start_col = max(1, min(start_col, len(CUSTOMS_COLUMN_WIDTHS)))
    end_col = max(start_col, min(end_col, len(CUSTOMS_COLUMN_WIDTHS)))
    end_row = max(start_row, end_row)
    if end_row > start_row or end_col > start_col:
        worksheet.merge_cells(
            start_row=start_row,
            start_column=start_col,
            end_row=end_row,
            end_column=end_col,
        )
    top_left = worksheet.cell(row=start_row, column=start_col)
    top_left.value = value or None
    top_left.font = _customs_font(font_size)
    top_left.alignment = Alignment(horizontal=horizontal, vertical=vertical, wrap_text=True)

    for row_index in range(start_row, end_row + 1):
        for column_index in range(start_col, end_col + 1):
            cell = worksheet.cell(row=row_index, column=column_index)
            cell.font = _customs_font(font_size)
            cell.alignment = Alignment(horizontal=horizontal, vertical=vertical, wrap_text=True)
            if border:
                cell.border = _outline_border(row_index, column_index, start_row, end_row, start_col, end_col)


def _table_boundary_index(x_value: float) -> int:
    _, column_boundary = min(CUSTOMS_TABLE_BOUNDARY_COLUMNS, key=lambda item: abs(item[0] - x_value))
    return column_boundary


def _column_range_for_table_box(x0: float, x1: float) -> tuple[int, int]:
    start_col = _table_boundary_index(x0)
    end_col = max(start_col, _table_boundary_index(x1) - 1)
    return start_col, min(end_col, len(CUSTOMS_COLUMN_WIDTHS))


def _page_has_customs_declaration(words: Sequence[dict[str, object]]) -> bool:
    text = " ".join(str(word.get("text") or "") for word in words)
    return "中华人民共和国海关出口货物报关单" in text or "海关出口货物报关单" in text


def _looks_like_item_row(words: Sequence[dict[str, object]]) -> bool:
    left_words = [
        str(word.get("text") or "")
        for word in sorted(words, key=lambda item: float(item.get("x0") or 0))
        if float(word.get("x0") or 0) < 140
    ]
    joined = " ".join(left_words)
    return bool(re.search(r"(^|\s)\d{1,3}\s+\d{8,12}($|\s)", joined))


def _write_product_row(worksheet, row_index: int, words: Sequence[dict[str, object]], top: float, bottom: float) -> None:
    for start_col, end_col, x0, x1 in CUSTOMS_PRODUCT_SEGMENTS:
        segment_words = _words_in_region(words, x0, x1, top, bottom, x_margin=3)
        value = _text_from_words(segment_words)
        horizontal = "center" if start_col >= 4 else "left"
        _write_merged_range(
            worksheet,
            row_index,
            start_col,
            row_index,
            end_col,
            value,
            horizontal=horizontal,
            border=True,
        )


def _write_regular_table_row(
    worksheet,
    row_index: int,
    words: Sequence[dict[str, object]],
    cells: Sequence[tuple[float, float, float, float]],
    top: float,
    bottom: float,
) -> None:
    row_cells = [
        cell
        for cell in cells
        if abs(float(cell[1]) - top) <= 1.0 and abs(float(cell[3]) - bottom) <= 1.0
    ]
    if not row_cells:
        value = _text_from_words(_words_in_region(words, 37.5, 557.5, top, bottom, x_margin=3))
        _write_merged_range(worksheet, row_index, 1, row_index, 15, value, border=True)
        return

    for cell_box in row_cells:
        start_col, end_col = _column_range_for_table_box(float(cell_box[0]), float(cell_box[2]))
        value = _text_from_words(
            _words_in_region(
                words,
                float(cell_box[0]),
                float(cell_box[2]),
                float(cell_box[1]),
                float(cell_box[3]),
                x_margin=3,
            )
        )
        _write_merged_range(worksheet, row_index, start_col, row_index, end_col, value, border=True)


def _write_signature_block(
    worksheet,
    start_row: int,
    words: Sequence[dict[str, object]],
    y_bounds: Sequence[float],
    footer_start: float,
    footer_bottom: float,
) -> int:
    footer_bounds = [bound for bound in y_bounds if footer_start - 0.1 <= bound <= footer_bottom + 0.1]
    if len(footer_bounds) < 2:
        footer_bounds = [footer_start, footer_start + 44, footer_start + 56, footer_start + 88, footer_bottom]

    row_count = len(footer_bounds) - 1
    for offset in range(row_count):
        height = max(10.5, round(footer_bounds[offset + 1] - footer_bounds[offset], 2))
        worksheet.row_dimensions[start_row + offset].height = height

    first_bottom = footer_bounds[1]
    second_bottom = footer_bounds[2] if len(footer_bounds) > 2 else first_bottom
    third_bottom = footer_bounds[3] if len(footer_bounds) > 3 else footer_bottom
    last_row = start_row + row_count - 1

    _write_merged_range(
        worksheet,
        start_row,
        1,
        start_row,
        4,
        _text_from_words(_words_in_region(words, 37.5, 161.69, footer_start, first_bottom, x_margin=3)),
        border=True,
    )
    if row_count > 1:
        _write_merged_range(
            worksheet,
            start_row + 1,
            1,
            last_row,
            4,
            _text_from_words(_words_in_region(words, 37.5, 161.69, first_bottom, footer_bottom, x_margin=3)),
            border=True,
        )

    _write_merged_range(
        worksheet,
        start_row,
        5,
        last_row,
        10,
        _text_from_words(_words_in_region(words, 161.69, 353.54, footer_start, footer_bottom, x_margin=3)),
        horizontal="center",
        border=True,
    )
    _write_merged_range(
        worksheet,
        start_row,
        11,
        min(start_row + 1, last_row),
        15,
        _text_from_words(_words_in_region(words, 353.54, 557.5, footer_start, second_bottom, x_margin=3)),
        horizontal="center",
        border=True,
    )
    if row_count >= 3:
        _write_merged_range(
            worksheet,
            start_row + 2,
            11,
            start_row + 2,
            15,
            _text_from_words(_words_in_region(words, 353.54, 557.5, second_bottom, third_bottom, x_margin=3)),
            horizontal="center",
            border=True,
        )
    if row_count >= 4:
        _write_merged_range(
            worksheet,
            start_row + 3,
            11,
            last_row,
            15,
            _text_from_words(_words_in_region(words, 353.54, 557.5, third_bottom, footer_bottom, x_margin=3)),
            horizontal="center",
            border=True,
        )
    return start_row + row_count


def _write_page_header(worksheet, start_row: int, words: Sequence[dict[str, object]], table_top: float) -> int:
    header_lines = _group_words_by_line([word for word in words if float(word.get("top") or 0) < table_top - 2])
    header_values = [_line_text(line) for line in header_lines[:4]]
    while len(header_values) < 4:
        header_values.append("")

    heights = [12.75, 13.93, 20.25, 10.5]
    for offset, height in enumerate(heights):
        worksheet.row_dimensions[start_row + offset].height = height

    _write_merged_range(worksheet, start_row, 1, start_row, 1, header_values[0], font_size=10, border=False)
    _write_merged_range(worksheet, start_row + 1, 1, start_row + 1, 15, header_values[1], font_size=11, border=False)
    _write_merged_range(worksheet, start_row + 2, 1, start_row + 2, 15, header_values[2], font_size=15, border=False)
    _write_merged_range(worksheet, start_row + 3, 3, start_row + 3, 15, header_values[3], font_size=8, border=False)
    return start_row + 4


def _write_page_footer(worksheet, row_index: int, words: Sequence[dict[str, object]], table_bottom: float) -> int:
    footer_bottom = table_bottom + 42
    worksheet.row_dimensions[row_index].height = 21
    _write_merged_range(
        worksheet,
        row_index,
        1,
        row_index,
        4,
        _text_from_words(_words_in_region(words, 37.5, 161.69, table_bottom, footer_bottom, x_margin=3)),
        border=False,
    )
    _write_merged_range(worksheet, row_index, 5, row_index, 10, "", border=False)
    _write_merged_range(worksheet, row_index, 11, row_index, 12, "", border=False)
    _write_merged_range(
        worksheet,
        row_index,
        13,
        row_index,
        15,
        _text_from_words(_words_in_region(words, 454.51, 557.5, table_bottom, footer_bottom, x_margin=3)),
        border=False,
    )
    return row_index + 1


def _largest_table(page):
    tables = page.find_tables() or []
    if not tables:
        return None
    return max(tables, key=lambda table: (float(table.bbox[2]) - float(table.bbox[0])) * (float(table.bbox[3]) - float(table.bbox[1])))


def _write_customs_page(
    worksheet,
    start_row: int,
    page,
    words: Sequence[dict[str, object]],
    *,
    full_header: bool,
    include_page_footer: bool,
) -> int:
    table = _largest_table(page)
    if table is None:
        return _write_generic_page(worksheet, start_row, words)

    cells = [
        (float(cell[0]), float(cell[1]), float(cell[2]), float(cell[3]))
        for cell in table.cells or []
        if cell and len(cell) == 4 and not any(value is None for value in cell)
    ]
    if not cells:
        return _write_generic_page(worksheet, start_row, words)

    y_bounds = sorted({round(value, 2) for cell in cells for value in (cell[1], cell[3])})
    if len(y_bounds) < 2:
        return _write_generic_page(worksheet, start_row, words)

    current_row = start_row
    interval_index = 0
    if full_header:
        current_row = _write_page_header(worksheet, start_row, words, y_bounds[0])
    else:
        for index in range(len(y_bounds) - 1):
            row_words = _words_in_region(words, 37.5, 557.5, y_bounds[index], y_bounds[index + 1], x_margin=4)
            row_text = " ".join(str(word.get("text") or "") for word in row_words)
            if "合同协议号" in row_text:
                interval_index = index
                break

    while interval_index < len(y_bounds) - 1:
        top = y_bounds[interval_index]
        bottom = y_bounds[interval_index + 1]
        row_words = _words_in_region(words, 37.5, 557.5, top, bottom, x_margin=4)
        row_text = " ".join(str(word.get("text") or "") for word in row_words)

        if "录入员" in row_text and "录入单位" in row_text:
            current_row = _write_signature_block(worksheet, current_row, words, y_bounds, top, y_bounds[-1])
            break

        worksheet.row_dimensions[current_row].height = max(10.5, round(bottom - top, 2))
        if _looks_like_item_row(row_words):
            _write_product_row(worksheet, current_row, words, top, bottom)
        else:
            _write_regular_table_row(worksheet, current_row, words, cells, top, bottom)
        current_row += 1
        interval_index += 1

    if include_page_footer:
        return _write_page_footer(worksheet, current_row, words, y_bounds[-1])
    return current_row


def _write_generic_page(worksheet, start_row: int, words: Sequence[dict[str, object]]) -> int:
    current_row = start_row
    for line in _group_words_by_line(words):
        value = _line_text(line)
        if not value:
            continue
        worksheet.row_dimensions[current_row].height = 18
        _write_merged_range(worksheet, current_row, 1, current_row, 15, value, border=False)
        current_row += 1
    return current_row + 1


def _build_target_workbook_for_pdf(pdf_path: Path) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Sheet1"
    worksheet.sheet_view.showGridLines = False
    worksheet.page_setup.orientation = "portrait"
    worksheet.page_setup.fitToWidth = 1
    worksheet.page_setup.fitToHeight = 0
    worksheet.sheet_properties.pageSetUpPr.fitToPage = True
    worksheet.freeze_panes = None
    _set_customs_column_widths(worksheet)

    current_row = 1
    with pdfplumber.open(pdf_path) as pdf:
        total_pages = len(pdf.pages)
        for page_index, page in enumerate(pdf.pages):
            words = _words_from_page(page)
            if _page_has_customs_declaration(words):
                current_row = _write_customs_page(
                    worksheet,
                    current_row,
                    page,
                    words,
                    full_header=page_index < 2,
                    include_page_footer=page_index == 0 or page_index == total_pages - 1,
                )
            else:
                current_row = _write_generic_page(worksheet, current_row, words)

    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def build_pdf_to_excel_output_files(pdf_dir: Path) -> list[PdfExcelOutputFile]:
    pdf_files = _pdf_files(pdf_dir)
    if not pdf_files:
        raise ValueError("没有收到 PDF 文件。")

    used_names: set[str] = set()
    outputs: list[PdfExcelOutputFile] = []
    for pdf_path in pdf_files:
        base_name = pdf_to_excel_output_name(pdf_path.stem)
        filename = base_name
        index = 2
        while filename in used_names:
            filename = f"{Path(base_name).stem}_{index}.xlsx"
            index += 1
        used_names.add(filename)
        outputs.append(PdfExcelOutputFile(filename=filename, content=_build_target_workbook_for_pdf(pdf_path)))
    return outputs


def build_pdf_to_excel_workbook_bytes(pdf_dir: Path) -> bytes:
    pdf_files = _pdf_files(pdf_dir)
    if not pdf_files:
        raise ValueError("没有收到 PDF 文件。")
    if len(pdf_files) > 1:
        raise ValueError("当前格式为一一对应导出：一个 PDF 生成一个 Excel。请使用批量导出结果。")
    return _build_target_workbook_for_pdf(pdf_files[0])
