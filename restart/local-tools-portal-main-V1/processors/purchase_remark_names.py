from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet


MAX_HEADER_SCAN_ROWS = 20
MAX_HEADER_SCAN_COLS = 300
BLANK_ROW_STOP = 50
KEYCODE_IN_REMARK_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?P<prefix>(?:KC|KEYCODE|KEY[-\s]*CODE)\s*[:：#-]?\s*)(?P<code>[A-Za-z0-9][A-Za-z0-9*_-]{4,})",
    re.IGNORECASE,
)
COMPACT_KEYCODE_IN_REMARK_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?P<full>(?P<prefix>KC|KEYCODE)(?P<code>[A-Za-z0-9][A-Za-z0-9*_-]{4,}))(?![A-Za-z0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RemarkNameResult:
    workbook_bytes: bytes
    output_name: str
    matched_cells: int
    matched_keycodes: int
    product_name_count: int
    remark_columns: list[str]


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"none", "null", "nan", "undefined"}:
        return ""
    return text


def _header_key(value: Any) -> str:
    return re.sub(r"\s+", "", clean_text(value)).lower()


def _normalize_identifier(value: str) -> str:
    return re.sub(r"[^0-9A-Z]+", "", clean_text(value).upper())


def _column_lookup(ws: Worksheet, header_row: int) -> dict[str, int]:
    lookup: dict[str, int] = {}
    for col in range(1, min(ws.max_column, MAX_HEADER_SCAN_COLS) + 1):
        key = _header_key(ws.cell(header_row, col).value)
        if key and key not in lookup:
            lookup[key] = col
    return lookup


def _row_has_values(ws: Worksheet, row: int, columns: list[int]) -> bool:
    return any(clean_text(ws.cell(row=row, column=column).value) for column in columns)


def _find_header_row(ws: Worksheet, required_headers: tuple[str, ...]) -> tuple[int, dict[str, int]]:
    required = tuple(_header_key(item) for item in required_headers)
    for row in range(1, min(ws.max_row, MAX_HEADER_SCAN_ROWS) + 1):
        lookup = _column_lookup(ws, row)
        if all(header in lookup for header in required):
            return row, lookup
    readable = " / ".join(required_headers)
    raise ValueError(f"{ws.title} 找不到表头：{readable}")


def _extract_identifier_tokens(value: Any) -> set[str]:
    text = clean_text(value)
    if not text:
        return set()

    candidates: set[str] = set()
    before_parenthesis = re.split(r"[（(]", text, maxsplit=1)[0].strip()
    if before_parenthesis:
        candidates.add(before_parenthesis)
    candidates.add(text)
    candidates.update(re.findall(r"[A-Za-z0-9]+(?:[*_-][A-Za-z0-9]+)*", text))

    normalized: set[str] = set()
    for candidate in candidates:
        key = _normalize_identifier(candidate)
        if len(key) >= 5:
            normalized.add(key)
    return normalized


def _collect_product_names_from_sheet(
    ws: Worksheet,
    *,
    code_header: str = "产品编号",
    name_header: str = "中文品名",
    extra_code_headers: tuple[str, ...] = (),
) -> dict[str, str]:
    header_row, lookup = _find_header_row(ws, (code_header, name_header))
    name_col = lookup[_header_key(name_header)]
    code_cols = [lookup[_header_key(code_header)]]
    for header in extra_code_headers:
        col = lookup.get(_header_key(header))
        if col is not None:
            code_cols.append(col)

    buckets: dict[str, set[str]] = {}
    needed_cols = sorted({name_col, *code_cols})
    min_col = needed_cols[0]
    max_col = needed_cols[-1]
    blank_streak = 0
    for values in ws.iter_rows(
        min_row=header_row + 1,
        max_row=ws.max_row,
        min_col=min_col,
        max_col=max_col,
        values_only=True,
    ):
        if not values or not any(clean_text(value) for value in values):
            blank_streak += 1
            if blank_streak >= BLANK_ROW_STOP:
                break
            continue
        blank_streak = 0
        by_col = {
            col: values[col - min_col] if 0 <= col - min_col < len(values) else None
            for col in needed_cols
        }
        name = clean_text(by_col.get(name_col))
        if not name:
            continue
        for col in code_cols:
            for key in _extract_identifier_tokens(by_col.get(col)):
                buckets.setdefault(key, set()).add(name)

    product_names: dict[str, str] = {}
    for key, names in buckets.items():
        if len(names) == 1:
            product_names[key] = next(iter(names))
    return product_names


def _single_name_map(buckets: dict[str, set[str]]) -> dict[str, str]:
    product_names: dict[str, str] = {}
    for key, names in buckets.items():
        if len(names) == 1:
            product_names[key] = next(iter(names))
    return product_names


def _collect_purchase_product_context(purchase_ws: Worksheet) -> tuple[dict[str, str], dict[int, dict[str, str]]]:
    try:
        header_row, lookup = _find_header_row(purchase_ws, ("产品编号", "中文品名"))
    except ValueError:
        return {}, {}

    name_col = lookup[_header_key("中文品名")]
    code_cols = [lookup[_header_key("产品编号")]]
    for header in ("客户货号", "产品条码", "工厂货号"):
        col = lookup.get(_header_key(header))
        if col is not None:
            code_cols.append(col)
    group_cols = [
        col
        for header in ("采购计划", "销售合同", "客户合同")
        if (col := lookup.get(_header_key(header))) is not None
    ]

    global_buckets: dict[str, set[str]] = {}
    group_buckets: dict[tuple[str, ...], dict[str, set[str]]] = {}
    row_groups: dict[int, tuple[str, ...]] = {}

    context_cols = sorted({name_col, *code_cols, *group_cols})
    blank_streak = 0
    for row in range(header_row + 1, purchase_ws.max_row + 1):
        if not _row_has_values(purchase_ws, row, context_cols):
            blank_streak += 1
            if blank_streak >= BLANK_ROW_STOP:
                break
            continue
        blank_streak = 0
        group_key = tuple(clean_text(purchase_ws.cell(row, col).value) for col in group_cols)
        if not any(group_key):
            group_key = (f"row:{row}",)
        row_groups[row] = group_key

        name = clean_text(purchase_ws.cell(row, name_col).value)
        if not name:
            continue
        group_bucket = group_buckets.setdefault(group_key, {})
        for col in code_cols:
            for key in _extract_identifier_tokens(purchase_ws.cell(row, col).value):
                global_buckets.setdefault(key, set()).add(name)
                group_bucket.setdefault(key, set()).add(name)

    global_map = _single_name_map(global_buckets)
    group_maps = {group_key: _single_name_map(bucket) for group_key, bucket in group_buckets.items()}
    row_maps = {row: group_maps.get(group_key, {}) for row, group_key in row_groups.items()}
    return global_map, row_maps


def _collect_product_names(product_path: Path | None, purchase_ws: Worksheet) -> tuple[dict[str, str], dict[int, dict[str, str]]]:
    product_map: dict[str, str] = {}
    if product_path is not None:
        product_wb = load_workbook(product_path, data_only=True, read_only=True)
        try:
            for ws in product_wb.worksheets:
                try:
                    product_map.update(
                        _collect_product_names_from_sheet(
                            ws,
                            extra_code_headers=("客户产品编号",),
                        )
                    )
                except ValueError:
                    continue
        finally:
            product_wb.close()

    purchase_map, row_maps = _collect_purchase_product_context(purchase_ws)
    for key, name in purchase_map.items():
        product_map.setdefault(key, name)
    return product_map, row_maps


def _remark_columns(ws: Worksheet) -> tuple[int, dict[str, int], list[int]]:
    for row in range(1, min(ws.max_row, MAX_HEADER_SCAN_ROWS) + 1):
        lookup = _column_lookup(ws, row)
        remark_cols = [col for key, col in lookup.items() if "备注" in key]
        if remark_cols:
            return row, lookup, sorted(remark_cols)
    raise ValueError(f"{ws.title} 找不到备注列，表头需要包含“备注”，例如“合同备注”。")


def _already_has_name_after(text: str, end: int, name: str) -> bool:
    tail = text[end : end + max(80, len(name) + 20)]
    compact_tail = tail.lstrip()
    if name and compact_tail.startswith(name):
        return True
    parenthesized = re.match(r"\s*[（(]([^）)]*)[）)]", tail)
    if parenthesized and re.search(r"[\u4e00-\u9fff]", parenthesized.group(1)):
        return True
    return False


def _append_names_to_remark(
    text: str,
    product_names: dict[str, str],
    scoped_product_names: dict[str, str] | None = None,
) -> tuple[str, int]:
    matched = 0
    scoped_product_names = scoped_product_names or {}

    def replace_compact(match: re.Match[str]) -> str:
        nonlocal matched
        full_text = match.group("full")
        code = match.group("code")
        key = _normalize_identifier(code)
        name = scoped_product_names.get(key) or product_names.get(key, "")
        if not name or _already_has_name_after(text, match.end("full"), name):
            return full_text
        matched += 1
        return f"{full_text}（{name}）"

    compact_updated = COMPACT_KEYCODE_IN_REMARK_PATTERN.sub(replace_compact, text)

    def replace_labeled(match: re.Match[str]) -> str:
        nonlocal matched
        full_text = match.group(0)
        code = match.group("code")
        key = _normalize_identifier(code)
        name = scoped_product_names.get(key) or product_names.get(key, "")
        if not name or _already_has_name_after(compact_updated, match.end("code"), name):
            return full_text
        matched += 1
        return f"{full_text}（{name}）"

    updated = KEYCODE_IN_REMARK_PATTERN.sub(replace_labeled, compact_updated)
    return updated, matched


def _output_name(source_path: Path) -> str:
    suffix = source_path.suffix if source_path.suffix.lower() in {".xlsx", ".xlsm"} else ".xlsx"
    stem = source_path.stem or "采购计划"
    return f"{stem}_备注补中文品名{suffix}"


def add_chinese_names_to_purchase_remarks(product_path: Path | None, purchase_path: Path) -> RemarkNameResult:
    if product_path is not None and product_path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("产品资料需要是 .xlsx 或 .xlsm 文件。")
    if purchase_path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("采购计划需要是 .xlsx 或 .xlsm 文件。")

    purchase_wb = load_workbook(purchase_path, data_only=False, keep_vba=purchase_path.suffix.lower() == ".xlsm")
    try:
        purchase_ws = purchase_wb.active
        header_row, lookup, remark_cols = _remark_columns(purchase_ws)
        product_names, row_maps = _collect_product_names(product_path, purchase_ws)
        if not product_names:
            raise ValueError("没有从采购计划本身读到“产品编号 + 中文品名”映射，请同时上传产品资料。")

        matched_cells = 0
        matched_keycodes = 0
        data_cols = sorted(set(lookup.values()))
        blank_streak = 0
        for row in range(header_row + 1, purchase_ws.max_row + 1):
            if not _row_has_values(purchase_ws, row, data_cols):
                blank_streak += 1
                if blank_streak >= BLANK_ROW_STOP:
                    break
                continue
            blank_streak = 0
            for col in remark_cols:
                cell = purchase_ws.cell(row, col)
                original = cell.value
                if original in (None, ""):
                    continue
                text = str(original)
                updated, count = _append_names_to_remark(text, product_names, row_maps.get(row))
                if count and updated != text:
                    cell.value = updated
                    matched_cells += 1
                    matched_keycodes += count

        output = BytesIO()
        purchase_wb.save(output)
        output.seek(0)
        reverse_lookup = {value: key for key, value in lookup.items()}
        return RemarkNameResult(
            workbook_bytes=output.getvalue(),
            output_name=_output_name(purchase_path),
            matched_cells=matched_cells,
            matched_keycodes=matched_keycodes,
            product_name_count=len(product_names),
            remark_columns=[reverse_lookup.get(col, f"第 {col} 列") for col in remark_cols],
        )
    finally:
        purchase_wb.close()
