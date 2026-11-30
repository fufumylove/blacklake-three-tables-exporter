from __future__ import annotations

import re
import unicodedata
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet


MAX_HEADER_SCAN_ROWS = 25
MAX_HEADER_SCAN_COLS = 300
MAX_TASK_HEADER_SCAN_ROWS = 500
BLANK_ROW_STOP = 50
SUPPLIER_ADDRESS_BOOK_HEADERS = ["供应商名称", "公司地址"]
INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
CELL_REF_RE = re.compile(r"^([A-Z]+)([0-9]+)$")
SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CELL_OPEN_TAG_RE = re.compile(r"<c\b[^>]*(?:/>|>)", re.DOTALL)
CELL_REF_ATTR_RE = re.compile(r"\br=(['\"])([A-Z]+[0-9]+)\1")
SHEET_DATA_RE = re.compile(r"(<sheetData\b[^>]*>)(.*?)(</sheetData>)", re.DOTALL)

ET.register_namespace("", SPREADSHEET_NS)
ET.register_namespace("r", OFFICE_REL_NS)


@dataclass(frozen=True)
class SupplierAddressBookRow:
    supplier_name: str
    address: str


@dataclass(frozen=True)
class SupplierAddressImportResult:
    source_sheet: str
    supplier_header: str
    address_header: str
    imported_count: int
    skipped_count: int
    total_data_rows: int
    rows: list[SupplierAddressBookRow]


@dataclass(frozen=True)
class SupplierAddressBookUpdateResult:
    workbook_path: Path
    total_count: int
    added_count: int
    updated_count: int
    imported_count: int
    skipped_count: int
    source_sheet: str
    supplier_header: str
    address_header: str


@dataclass(frozen=True)
class ProductionTaskAddressResult:
    workbook_bytes: bytes
    output_name: str
    sheet_name: str
    header_block_count: int
    supplier_row_count: int
    updated_count: int
    matched_supplier_count: int
    missing_supplier_count: int
    missing_suppliers: list[str]


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"none", "null", "nan", "undefined"}:
        return ""
    return re.sub(r"\s+", " ", text)


def _header_key(value: Any) -> str:
    text = unicodedata.normalize("NFKC", clean_text(value)).lower()
    return re.sub(r"[\s:：,，.。/／\\()（）\[\]【】_-]+", "", text)


def _match_key(value: Any) -> str:
    text = unicodedata.normalize("NFKC", clean_text(value)).lower()
    return re.sub(r"[\s:：,，.。/／\\()（）\[\]【】_-]+", "", text)


def _supplier_name_header_score(value: Any) -> int:
    key = _header_key(value)
    if not key:
        return 0
    blocked = {"供应商编码", "供应商分类", "供应商类别", "供应商简称", "默认供应商"}
    if key in blocked or key.endswith("编码"):
        return 0
    exact_scores = {
        "供应商名称": 100,
        "供应商全称": 100,
        "供应商名": 95,
        "供应商公司": 90,
        "公司名称": 88,
        "单位名称": 84,
        "供应商": 80,
        "名称": 50,
    }
    if key in exact_scores:
        return exact_scores[key]
    if "供应商" in key and "名称" in key:
        return 90
    if key.endswith("名称") and "公司" in key:
        return 75
    return 0


def _address_header_score(value: Any) -> int:
    key = _header_key(value)
    if not key:
        return 0
    blocked_keywords = {"交货", "付款", "物流", "收货", "仓库"}
    if any(keyword in key for keyword in blocked_keywords):
        return 0
    exact_scores = {
        "公司地址": 100,
        "供应商地址": 98,
        "联系地址": 92,
        "注册地址": 90,
        "办公地址": 88,
        "详细地址": 86,
        "地址": 78,
    }
    if key in exact_scores:
        return exact_scores[key]
    if "地址" in key:
        return 70
    return 0


def _best_header_column(ws: Worksheet, row: int, scorer) -> tuple[int, str, int] | None:
    best: tuple[int, str, int] | None = None
    max_col = min(ws.max_column, MAX_HEADER_SCAN_COLS)
    for col in range(1, max_col + 1):
        label = clean_text(ws.cell(row=row, column=col).value)
        score = scorer(label)
        if score <= 0:
            continue
        if best is None or score > best[2]:
            best = (col, label, score)
    return best


def _row_has_values(ws: Worksheet, row: int, columns: list[int]) -> bool:
    return any(clean_text(ws.cell(row=row, column=column).value) for column in columns)


def _find_supplier_address_table(ws: Worksheet) -> tuple[int, int, int, str, str]:
    max_row = min(ws.max_row, MAX_HEADER_SCAN_ROWS)
    for row in range(1, max_row + 1):
        supplier = _best_header_column(ws, row, _supplier_name_header_score)
        address = _best_header_column(ws, row, _address_header_score)
        if supplier is None or address is None:
            continue
        if supplier[0] == address[0]:
            continue
        return row, supplier[0], address[0], supplier[1], address[1]
    raise ValueError("供应商列表里没有找到“供应商名称”和“公司地址”两列。")


def _validate_workbook_path(path: Path, label: str) -> None:
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError(f"{label}请上传 .xlsx 或 .xlsm 格式。")


def extract_supplier_address_rows(path: Path) -> SupplierAddressImportResult:
    _validate_workbook_path(path, "供应商列表")
    workbook = load_workbook(path, data_only=True)
    try:
        last_error: Exception | None = None
        for ws in workbook.worksheets:
            try:
                header_row, supplier_col, address_col, supplier_header, address_header = _find_supplier_address_table(ws)
            except ValueError as exc:
                last_error = exc
                continue

            rows: list[SupplierAddressBookRow] = []
            skipped_count = 0
            total_data_rows = 0
            data_columns = [supplier_col, address_col]
            blank_streak = 0
            for row in range(header_row + 1, ws.max_row + 1):
                if not _row_has_values(ws, row, data_columns):
                    blank_streak += 1
                    if blank_streak >= BLANK_ROW_STOP:
                        break
                    continue
                blank_streak = 0
                supplier_name = clean_text(ws.cell(row=row, column=supplier_col).value)
                address = clean_text(ws.cell(row=row, column=address_col).value)
                if not supplier_name and not address:
                    continue
                total_data_rows += 1
                if not supplier_name or not address:
                    skipped_count += 1
                    continue
                rows.append(SupplierAddressBookRow(supplier_name=supplier_name, address=address))

            if rows:
                return SupplierAddressImportResult(
                    source_sheet=ws.title,
                    supplier_header=supplier_header,
                    address_header=address_header,
                    imported_count=len(rows),
                    skipped_count=skipped_count,
                    total_data_rows=total_data_rows,
                    rows=rows,
                )
            last_error = ValueError("供应商列表里找到列名，但没有可导入的供应商地址。")

        if last_error is not None:
            raise last_error
        raise ValueError("供应商列表里没有可读取的工作表。")
    finally:
        workbook.close()


def default_supplier_address_rows() -> list[SupplierAddressBookRow]:
    return []


def save_supplier_address_rows(path: Path, rows: list[SupplierAddressBookRow]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    ws = workbook.active
    ws.title = "供应商地址"
    ws.append(SUPPLIER_ADDRESS_BOOK_HEADERS)
    header_fill = PatternFill(fill_type="solid", fgColor="FFEAF2FF")
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
    for row in rows:
        ws.append([row.supplier_name, row.address])
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:B{max(ws.max_row, 1)}"
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 58
    workbook.save(path)
    workbook.close()


def load_supplier_address_rows(path: Path) -> list[SupplierAddressBookRow]:
    if not path.exists():
        return default_supplier_address_rows()
    workbook = load_workbook(path, data_only=True)
    try:
        ws = workbook.active
        try:
            header_row, supplier_col, address_col, _, _ = _find_supplier_address_table(ws)
        except ValueError:
            header_row, supplier_col, address_col = 1, 1, 2
        rows: list[SupplierAddressBookRow] = []
        seen_keys: set[str] = set()
        data_columns = [supplier_col, address_col]
        blank_streak = 0
        for row in range(header_row + 1, ws.max_row + 1):
            if not _row_has_values(ws, row, data_columns):
                blank_streak += 1
                if blank_streak >= BLANK_ROW_STOP:
                    break
                continue
            blank_streak = 0
            supplier_name = clean_text(ws.cell(row=row, column=supplier_col).value)
            address = clean_text(ws.cell(row=row, column=address_col).value)
            key = _match_key(supplier_name)
            if not key or not address or key in seen_keys:
                continue
            rows.append(SupplierAddressBookRow(supplier_name=supplier_name, address=address))
            seen_keys.add(key)
        return rows
    finally:
        workbook.close()


def supplier_address_book_stats(rows: list[SupplierAddressBookRow]) -> dict[str, int]:
    return {
        "total": len(rows),
        "with_address": sum(1 for row in rows if row.address),
    }


def update_supplier_address_book(book_path: Path, source_path: Path) -> SupplierAddressBookUpdateResult:
    imported = extract_supplier_address_rows(source_path)
    current_rows = load_supplier_address_rows(book_path)
    ordered_keys: list[str] = []
    row_by_key: dict[str, SupplierAddressBookRow] = {}
    for row in current_rows:
        key = _match_key(row.supplier_name)
        if not key:
            continue
        if key not in row_by_key:
            ordered_keys.append(key)
        row_by_key[key] = row

    added_count = 0
    updated_count = 0
    for row in imported.rows:
        key = _match_key(row.supplier_name)
        if not key:
            continue
        previous = row_by_key.get(key)
        if previous is None:
            ordered_keys.append(key)
            added_count += 1
        elif previous.address != row.address:
            updated_count += 1
        row_by_key[key] = row

    merged_rows = [row_by_key[key] for key in ordered_keys if key in row_by_key]
    save_supplier_address_rows(book_path, merged_rows)
    return SupplierAddressBookUpdateResult(
        workbook_path=book_path,
        total_count=len(merged_rows),
        added_count=added_count,
        updated_count=updated_count,
        imported_count=imported.imported_count,
        skipped_count=imported.skipped_count,
        source_sheet=imported.source_sheet,
        supplier_header=imported.supplier_header,
        address_header=imported.address_header,
    )


def _build_address_lookup(rows: list[SupplierAddressBookRow]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for row in rows:
        key = _match_key(row.supplier_name)
        if key and row.address:
            lookup[key] = row.address
    return lookup


@dataclass(frozen=True)
class _TaskHeaderBlock:
    row: int
    supplier_col: int
    address_col: int


def _row_header_values(ws: Worksheet, row: int) -> list[tuple[int, str]]:
    max_col = min(ws.max_column, MAX_HEADER_SCAN_COLS)
    return [
        (col, clean_text(ws.cell(row=row, column=col).value))
        for col in range(1, max_col + 1)
        if clean_text(ws.cell(row=row, column=col).value)
    ]


def _find_task_header_blocks(ws: Worksheet) -> list[_TaskHeaderBlock]:
    blocks: list[_TaskHeaderBlock] = []
    max_row = min(ws.max_row, MAX_TASK_HEADER_SCAN_ROWS)
    for row in range(1, max_row + 1):
        header_values = _row_header_values(ws, row)
        if not header_values:
            continue
        supplier_cols = [col for col, label in header_values if _header_key(label) == "供应商"]
        if not supplier_cols:
            continue
        address_cols = [
            col
            for col, label in header_values
            if col > supplier_cols[0] and _address_header_score(label) > 0
        ]
        if address_cols:
            blocks.append(_TaskHeaderBlock(row=row, supplier_col=supplier_cols[0], address_col=address_cols[0]))
            continue

        ordered_cols = [col for col, _ in header_values]
        for supplier_col in supplier_cols:
            try:
                index = ordered_cols.index(supplier_col)
            except ValueError:
                continue
            if index == len(ordered_cols) - 2:
                blocks.append(
                    _TaskHeaderBlock(row=row, supplier_col=supplier_col, address_col=ordered_cols[index + 1])
                )
                break
    return blocks


def _safe_output_name(source_name: str) -> str:
    stem = Path(source_name).stem or "生产任务单"
    safe_stem = INVALID_FILENAME_CHARS.sub("_", stem).strip(" ._") or "生产任务单"
    return f"{safe_stem}-供应商地址已补齐.xlsx"


def _column_index_from_cell_ref(cell_ref: str) -> int:
    match = CELL_REF_RE.match(cell_ref.upper())
    if not match:
        return 0
    column_letters = match.group(1)
    value = 0
    for char in column_letters:
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value


def _worksheet_archive_name(task_path: Path, sheet_name: str) -> str:
    with zipfile.ZipFile(task_path, "r") as archive:
        workbook_root = ET.fromstring(archive.read("xl/workbook.xml"))
        sheet_node = None
        for candidate in workbook_root.findall(f".//{{{SPREADSHEET_NS}}}sheet"):
            if candidate.attrib.get("name") == sheet_name:
                sheet_node = candidate
                break
        if sheet_node is None:
            raise ValueError(f"生产任务单里没有找到工作表：{sheet_name}")

        relationship_id = sheet_node.attrib.get(f"{{{OFFICE_REL_NS}}}id")
        if not relationship_id:
            raise ValueError(f"生产任务单工作表 {sheet_name} 缺少关系 ID。")

        rels_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        for relationship in rels_root.findall(f"{{{PACKAGE_REL_NS}}}Relationship"):
            if relationship.attrib.get("Id") != relationship_id:
                continue
            target = relationship.attrib.get("Target", "")
            if target.startswith("/"):
                return target.lstrip("/")
            if target.startswith("xl/"):
                return target
            return f"xl/{target}"
    raise ValueError(f"生产任务单工作表 {sheet_name} 没有对应的 XML 文件。")


def _inline_string_cell_xml(cell_ref: str, value: str) -> str:
    return f'<c r="{cell_ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'


def _cell_xml_pattern(cell_ref: str) -> re.Pattern[str]:
    escaped_ref = re.escape(cell_ref)
    return re.compile(
        rf"(<c\b(?=[^>]*\br=(['\"]){escaped_ref}\2)[^>]*(?:/>|>.*?</c>))",
        re.DOTALL,
    )


def _row_xml_pattern(row_index: int) -> re.Pattern[str]:
    return re.compile(
        rf"(<row\b(?=[^>]*\br=(['\"]){row_index}\2)[^>]*>)(.*?)(</row>)",
        re.DOTALL,
    )


def _cell_column_from_open_tag(open_tag: str) -> int:
    match = CELL_REF_ATTR_RE.search(open_tag)
    if not match:
        return 0
    return _column_index_from_cell_ref(match.group(2))


def _inline_open_cell_tag(open_tag: str) -> str:
    tag = open_tag[:-2] if open_tag.rstrip().endswith("/>") else open_tag[:-1]
    tag = re.sub(r"\s+t=(['\"]).*?\1", "", tag.rstrip(), count=1)
    return f'{tag} t="inlineStr">'


def _replace_cell_xml_value(cell_xml: str, value: str) -> str:
    open_tag_match = CELL_OPEN_TAG_RE.match(cell_xml)
    if open_tag_match is None:
        raise ValueError("生产任务单工作表 XML 单元格结构异常，无法写入地址。")
    return f"{_inline_open_cell_tag(open_tag_match.group(0))}<is><t>{escape(value)}</t></is></c>"


def _patch_existing_cell_xml(sheet_xml: str, row_index: int, column_index: int, value: str) -> tuple[str, bool]:
    cell_ref = f"{get_column_letter(column_index)}{row_index}"
    patched, count = _cell_xml_pattern(cell_ref).subn(
        lambda match: _replace_cell_xml_value(match.group(1), value),
        sheet_xml,
        count=1,
    )
    return patched, count > 0


def _insert_cell_into_row_xml(row_match: re.Match[str], column_index: int, value: str) -> str:
    row_start, row_body, row_end = row_match.group(1), row_match.group(3), row_match.group(4)
    row_index_match = re.search(r"\br=(['\"])([0-9]+)\1", row_start)
    if row_index_match is None:
        raise ValueError("生产任务单工作表 XML 行结构异常，无法写入地址。")
    row_index = int(row_index_match.group(2))
    cell_ref = f"{get_column_letter(column_index)}{row_index}"
    new_cell = _inline_string_cell_xml(cell_ref, value)

    for cell_match in CELL_OPEN_TAG_RE.finditer(row_body):
        if _cell_column_from_open_tag(cell_match.group(0)) > column_index:
            return f"{row_start}{row_body[:cell_match.start()]}{new_cell}{row_body[cell_match.start():]}{row_end}"
    return f"{row_start}{row_body}{new_cell}{row_end}"


def _insert_missing_cell_xml(sheet_xml: str, row_index: int, column_index: int, value: str) -> str:
    row_pattern = _row_xml_pattern(row_index)
    patched, count = row_pattern.subn(
        lambda match: _insert_cell_into_row_xml(match, column_index, value),
        sheet_xml,
        count=1,
    )
    if count:
        return patched

    sheet_data_match = SHEET_DATA_RE.search(sheet_xml)
    if sheet_data_match is None:
        raise ValueError("生产任务单工作表 XML 缺少 sheetData，无法写入地址。")

    cell_ref = f"{get_column_letter(column_index)}{row_index}"
    new_row = f'<row r="{row_index}">{_inline_string_cell_xml(cell_ref, value)}</row>'
    sheet_data_body = sheet_data_match.group(2)
    for existing_row in re.finditer(r"<row\b[^>]*\br=(['\"])([0-9]+)\1[^>]*(?:/>|>.*?</row>)", sheet_data_body, re.DOTALL):
        if int(existing_row.group(2)) > row_index:
            new_body = f"{sheet_data_body[:existing_row.start()]}{new_row}{sheet_data_body[existing_row.start():]}"
            break
    else:
        new_body = f"{sheet_data_body}{new_row}"
    return f"{sheet_xml[:sheet_data_match.start(2)]}{new_body}{sheet_xml[sheet_data_match.end(2):]}"


def _patch_workbook_values(task_path: Path, sheet_name: str, updates: dict[tuple[int, int], str]) -> bytes:
    if not updates:
        return task_path.read_bytes()

    sheet_archive_name = _worksheet_archive_name(task_path, sheet_name)
    with zipfile.ZipFile(task_path, "r") as source_archive:
        worksheet_xml = source_archive.read(sheet_archive_name).decode("utf-8")
        for (row_index, column_index), value in updates.items():
            worksheet_xml, patched_existing = _patch_existing_cell_xml(
                worksheet_xml,
                row_index,
                column_index,
                value,
            )
            if not patched_existing:
                worksheet_xml = _insert_missing_cell_xml(worksheet_xml, row_index, column_index, value)

        patched_sheet = worksheet_xml.encode("utf-8")
        output = BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target_archive:
            for item in source_archive.infolist():
                data = patched_sheet if item.filename == sheet_archive_name else source_archive.read(item.filename)
                target_archive.writestr(item, data)
        return output.getvalue()


def fill_production_task_supplier_addresses(
    task_path: Path,
    address_rows: list[SupplierAddressBookRow],
) -> ProductionTaskAddressResult:
    _validate_workbook_path(task_path, "生产任务单")
    address_lookup = _build_address_lookup(address_rows)
    if not address_lookup:
        raise ValueError("供应商地址库为空，请先上传供应商列表更新地址库。")

    workbook = load_workbook(task_path, data_only=False)
    try:
        ws = workbook.active
        sheet_name = ws.title
        header_blocks = _find_task_header_blocks(ws)
        if not header_blocks:
            raise ValueError("生产任务单里没有找到“供应商 / 供应商地址”表头。")

        updated_count = 0
        supplier_row_count = 0
        matched_suppliers: set[str] = set()
        missing_suppliers: set[str] = set()
        block_rows = [block.row for block in header_blocks]
        updates: dict[tuple[int, int], str] = {}

        for index, block in enumerate(header_blocks):
            end_row = block_rows[index + 1] if index + 1 < len(block_rows) else ws.max_row + 1
            blank_streak = 0
            for row in range(block.row + 1, end_row):
                supplier_name = clean_text(ws.cell(row=row, column=block.supplier_col).value)
                address_text = clean_text(ws.cell(row=row, column=block.address_col).value)
                if not supplier_name and not address_text:
                    blank_streak += 1
                    if blank_streak >= BLANK_ROW_STOP:
                        break
                    continue
                blank_streak = 0
                if not supplier_name or _header_key(supplier_name) == "供应商":
                    continue
                supplier_row_count += 1
                address = address_lookup.get(_match_key(supplier_name))
                if not address:
                    missing_suppliers.add(supplier_name)
                    continue
                target_cell = ws.cell(row=row, column=block.address_col)
                if address_text != address:
                    updates[(row, block.address_col)] = address
                    updated_count += 1
                matched_suppliers.add(supplier_name)
    finally:
        workbook.close()

    workbook_bytes = _patch_workbook_values(task_path, sheet_name, updates)
    missing_list = sorted(missing_suppliers)
    return ProductionTaskAddressResult(
        workbook_bytes=workbook_bytes,
        output_name=_safe_output_name(task_path.name),
        sheet_name=sheet_name,
        header_block_count=len(header_blocks),
        supplier_row_count=supplier_row_count,
        updated_count=updated_count,
        matched_supplier_count=len(matched_suppliers),
        missing_supplier_count=len(missing_list),
        missing_suppliers=missing_list,
    )
