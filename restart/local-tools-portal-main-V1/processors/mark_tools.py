from __future__ import annotations

import re
import math
from copy import copy
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

import openpyxl
from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell


STANDARD_REQUIRED_COLUMNS = [
    "销售合同",
    "客户合同",
    "客户简称",
    "中文品名",
    "产品编号",
    "英文品名",
    "合同数量",
    "单箱",
]
STANDARD_OPTIONAL_COLUMNS = ("交货日期", "毛重", "长", "宽", "高", "髙")

CHRISTMAS_ORDER_COLUMN_ALIASES = {
    "delivery_date": ("交货日期", "交期", "出货日期"),
    "sales_contract": ("销售合同", "合同编号"),
    "customer_order": ("客户合同", "PO#", "PO", "客户合同号", "客户订单"),
    "customer_short": ("客户简称", "客户"),
    "chinese_name": ("中文品名", "产品名称"),
    "product_code": ("产品编号", "KEYCODE", "Keycode"),
    "english_name": ("英文品名", "PRODUCT DESCRIPTION", "PRODUCT DESCRIPTION\xa0"),
    "quantity_total": ("合同数量", "数量"),
    "unit": ("计量单位", "单位"),
    "pieces_each": ("装量", "单箱装量", "单箱"),
    "carton_count": ("箱数",),
    "length": ("长",),
    "width": ("宽",),
    "height": ("高", "髙"),
    "gross_weight": ("毛重", "GRS.WT.", "GRS WT"),
    "net_weight": ("净重", "NET WT"),
    "volume": ("体积", "CBM", "外箱体积"),
}
CHRISTMAS_REQUIRED_FIELDS = (
    "sales_contract",
    "customer_order",
    "customer_short",
    "chinese_name",
    "product_code",
    "english_name",
    "quantity_total",
)
CAMBODIA_COLUMN_ALIASES = {
    "delivery_date": CHRISTMAS_ORDER_COLUMN_ALIASES["delivery_date"],
    "sales_contract": CHRISTMAS_ORDER_COLUMN_ALIASES["sales_contract"],
    "customer_order": CHRISTMAS_ORDER_COLUMN_ALIASES["customer_order"],
    "chinese_name": CHRISTMAS_ORDER_COLUMN_ALIASES["chinese_name"],
    "product_code": CHRISTMAS_ORDER_COLUMN_ALIASES["product_code"],
    "english_name": CHRISTMAS_ORDER_COLUMN_ALIASES["english_name"],
    "pieces_each": CHRISTMAS_ORDER_COLUMN_ALIASES["pieces_each"],
    "carton_count": CHRISTMAS_ORDER_COLUMN_ALIASES["carton_count"],
    "length": CHRISTMAS_ORDER_COLUMN_ALIASES["length"],
    "width": CHRISTMAS_ORDER_COLUMN_ALIASES["width"],
    "height": CHRISTMAS_ORDER_COLUMN_ALIASES["height"],
    "gross_weight": CHRISTMAS_ORDER_COLUMN_ALIASES["gross_weight"],
    "net_weight": CHRISTMAS_ORDER_COLUMN_ALIASES["net_weight"],
}
CAMBODIA_REQUIRED_FIELDS = (
    "sales_contract",
    "customer_order",
    "chinese_name",
    "product_code",
    "english_name",
    "pieces_each",
    "carton_count",
)
CAMBODIA_OPTIONAL_FIELDS = ("length", "width", "height", "gross_weight", "net_weight")
CHRISTMAS_READABLE_FIELDS = {
    "sales_contract": "销售合同/合同编号",
    "customer_order": "客户合同/PO#",
    "customer_short": "客户简称/客户",
    "chinese_name": "中文品名/产品名称",
    "product_code": "产品编号/KEYCODE",
    "english_name": "英文品名/PRODUCT DESCRIPTION",
    "quantity_total": "合同数量/数量",
}
CAMBODIA_READABLE_FIELDS = {
    "sales_contract": "销售合同/合同编号",
    "customer_order": "客户合同/PO#",
    "chinese_name": "中文品名/产品名称",
    "product_code": "产品编号/KEYCODE",
    "english_name": "英文品名/PRODUCT DESCRIPTION",
    "pieces_each": "单箱/装量",
    "carton_count": "箱数",
}
MARK_FILENAME_FIELD_OPTIONS = (
    {"key": "delivery_date", "label": "交货日期"},
    {"key": "sales_contract", "label": "销售合同"},
    {"key": "customer_order", "label": "客户合同"},
    {"key": "product_code", "label": "产品编号"},
    {"key": "chinese_name", "label": "中文品名"},
)
MARK_FILENAME_FIELD_KEYS = tuple(str(option["key"]) for option in MARK_FILENAME_FIELD_OPTIONS)


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    return str(value).strip()


def single_line_text(value: Any) -> str:
    return re.sub(r"\s+", " ", clean_text(value)).strip()


def filename_component_text(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    return single_line_text(value)


def filename_market_code(value: Any) -> str:
    text = clean_text(value)
    return "TG" if text.upper() == "TARGET" else text


def mark_output_suffix(label: str, market: Any) -> str:
    market_code = filename_market_code(market)
    suffix_label = single_line_text(label)
    if not market_code:
        return suffix_label
    return f"{suffix_label}（{market_code}）"


def custom_mark_output_name(
    default_name: str,
    values: dict[str, Any],
    filename_fields: Iterable[str] | None,
    filename_suffix: str = "",
) -> str:
    if not filename_fields:
        return default_name

    parts: list[str] = []
    seen: set[str] = set()
    for field in filename_fields:
        if field not in MARK_FILENAME_FIELD_KEYS or field in seen:
            continue
        seen.add(field)
        value = values.get(field)
        text = filename_component_text(value)
        if text:
            parts.append(text)

    if not parts:
        return default_name

    suffix_text = single_line_text(filename_suffix)
    if suffix_text:
        parts.append(suffix_text)
    return f"{' '.join(parts)}.xlsx"


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", str(name)).strip()


def unique_path(dirpath: Path, filename: str) -> Path:
    base = Path(filename).stem
    suffix = Path(filename).suffix
    candidate = dirpath / filename
    counter = 2
    while candidate.exists():
        candidate = dirpath / f"{base}-{counter}{suffix}"
        counter += 1
    return candidate


def extract_inside_brackets(text: Any) -> str:
    content = clean_text(text)
    if not content:
        return ""
    matched = re.search(r"[（(]([^）)]+)[)）]", content)
    return matched.group(1).strip() if matched else ""


def before_bracket_digits(text: Any) -> str:
    value = clean_text(text)
    for bracket in ("（", "("):
        if bracket in value:
            value = value.split(bracket)[0]
            break
    return re.sub(r"[^0-9]", "", value)


def last_three_digits_padded(text: Any) -> str:
    digits = "".join(re.findall(r"\d", clean_text(text)))
    return digits[-3:].zfill(3) if digits else "000"


def fmt_intlike(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return ""
    matched = re.fullmatch(r"(\d+)\.0+", text)
    if matched:
        return matched.group(1)
    try:
        number = float(text.replace(",", ""))
    except Exception:
        return text
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return text


def fmt_dim(value: Any) -> str:
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    raw_clean = raw.replace(",", "")
    try:
        number = float(raw_clean)
    except Exception:
        return raw
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    rendered = f"{number}"
    if "e" in rendered or "E" in rendered:
        rendered = f"{number:.10f}"
    return rendered.rstrip("0").rstrip(".")


def is_blank_row(values: list[Any]) -> bool:
    return all(clean_text(value) == "" for value in values)


def find_standard_header_mapping(worksheet, max_scan_rows: int = 12, max_scan_columns: int = 200) -> tuple[int, dict[str, int]]:
    best_header_row = 0
    best_columns: dict[str, int] = {}
    best_score = 0
    scan_columns = min(worksheet.max_column, max_scan_columns)

    for row_index in range(1, min(worksheet.max_row, max_scan_rows) + 1):
        columns: dict[str, int] = {}
        for column_index in range(1, scan_columns + 1):
            header = clean_text(worksheet.cell(row_index, column_index).value)
            if header and header not in columns:
                columns[header] = column_index

        score = sum(1 for column in STANDARD_REQUIRED_COLUMNS if column in columns)
        if score > best_score:
            best_header_row = row_index
            best_columns = columns
            best_score = score

    missing_columns = [column for column in STANDARD_REQUIRED_COLUMNS if column not in best_columns]
    if missing_columns:
        raise ValueError(f"输入文件缺少必要列：{'、'.join(missing_columns)}")
    return best_header_row, best_columns


def build_standard_row_data(worksheet, row_index: int, columns: dict[str, int]) -> dict[str, Any]:
    row_data: dict[str, Any] = {}
    for column_name in [*STANDARD_REQUIRED_COLUMNS, *STANDARD_OPTIONAL_COLUMNS]:
        column_index = columns.get(column_name)
        if column_index:
            row_data[column_name] = worksheet.cell(row_index, column_index).value
    return row_data


def standard_row_has_content(row_data: dict[str, Any]) -> bool:
    return any(clean_text(value) for value in row_data.values())


def standard_row_contains_keywords(row_data: dict[str, Any], keywords: tuple[str, ...] = ("汇总", "合计", "总计")) -> bool:
    joined = "".join(clean_text(value) for value in row_data.values())
    return any(keyword in joined for keyword in keywords)


def iter_standard_mark_rows(
    worksheet,
    header_row: int,
    columns: dict[str, int],
    *,
    blank_row_stop: int = 50,
):
    blank_streak = 0
    seen_content = False

    for row_index in range(header_row + 1, worksheet.max_row + 1):
        row_data = build_standard_row_data(worksheet, row_index, columns)
        has_content = standard_row_has_content(row_data)

        if seen_content and standard_row_contains_keywords(row_data):
            break

        if not has_content:
            blank_streak += 1
            if blank_streak >= blank_row_stop:
                break
            continue

        seen_content = True
        blank_streak = 0
        yield row_index, row_data


def read_standard_marks_input(path: Path) -> list[tuple[int, dict[str, Any]]]:
    workbook = openpyxl.load_workbook(path, data_only=True)
    worksheet = workbook.active
    header_row, columns = find_standard_header_mapping(worksheet)
    return list(iter_standard_mark_rows(worksheet, header_row, columns))


def append_keycode_to_a10(worksheet, code: str) -> None:
    if not code:
        return
    cell = worksheet["A10"]
    original = "" if cell.value is None else str(cell.value)
    if "KEYCODE" not in original.upper():
        cell.value = f"KEYCODE: {code}"
        return
    if code in original:
        return
    if original.rstrip().endswith((":", "：")):
        cell.value = original + code
    else:
        cell.value = (original + " " + code).strip()


def generate_standard_mark_files(
    input_path: Path,
    kmart_template_path: Path,
    target_template_path: Path,
    output_dir: Path,
    filename_fields: Iterable[str] | None = None,
) -> tuple[list[Path], list[str]]:
    rows = read_standard_marks_input(input_path)
    output_dir.mkdir(parents=True, exist_ok=True)

    outputs: list[Path] = []
    issues: list[str] = []

    for excel_row, row in rows:
        sales_contract = clean_text(row.get("销售合同"))
        if not sales_contract:
            continue

        try:
            customer_order = clean_text(row.get("客户合同"))
            customer_short = clean_text(row.get("客户简称"))
            chinese_name = clean_text(row.get("中文品名"))
            product_code = clean_text(row.get("产品编号"))
            english_name = clean_text(row.get("英文品名"))
            gross_weight = clean_text(row.get("毛重", ""))
            delivery_date = row.get("交货日期")

            quantity_total = coerce_float(row.get("合同数量"))
            pieces_each = coerce_float(row.get("单箱"))
            if quantity_total is not None and pieces_each is not None and pieces_each != 0:
                carton_count: str | float = round(quantity_total / pieces_each, 2)
            else:
                carton_count = ""

            length_value = fmt_dim(row.get("长", ""))
            width_value = fmt_dim(row.get("宽", ""))
            height_source = row.get("高", row.get("髙", ""))
            height_value = fmt_dim(height_source)
            department_digits = last_three_digits_padded(customer_short)
            is_kmart = "KMART" in customer_short.upper()

            if is_kmart:
                workbook = load_workbook(kmart_template_path)
                worksheet = workbook[workbook.sheetnames[0]]

                market_code = "NZ" if "NZ" in sales_contract.upper() else "AU"
                key_digits = before_bracket_digits(product_code)

                worksheet["A7"].value = market_code
                worksheet["A8"].value = f"DEPARTMENT NO.:{department_digits}"
                worksheet["B9"].value = fmt_intlike(customer_order)
                worksheet["A10"].value = f"KEYCODE: {key_digits}" if key_digits else "KEYCODE:"
                worksheet["A11"].value = f"DESCRIPTION：{english_name}" if english_name else "DESCRIPTION："
                worksheet["A12"].value = f"QTY ISSUE PACK: {fmt_intlike(pieces_each)} pcs Only"
                worksheet["A13"].value = f"QTY SHIPPER PACK: {fmt_intlike(pieces_each)} pcs Only"
                worksheet["E9"].value = f"GRS.WT.: {gross_weight} KGS"
                worksheet["E10"].value = f"D:{length_value}×{width_value}×{height_value}CMS"
                worksheet["C14"].value = carton_count

                output_name = f"{sales_contract} {key_digits}#{chinese_name} 唛头（{market_code}）.xlsx"
            else:
                workbook = load_workbook(target_template_path)
                worksheet = workbook[workbook.sheetnames[0]]
                market_code = "TG"

                worksheet["A8"].value = f"DEPARTMENT NO.:{department_digits}"
                worksheet["B9"].value = fmt_intlike(customer_order)
                append_keycode_to_a10(worksheet, extract_inside_brackets(product_code))
                worksheet["A11"].value = f"DESCRIPTION：{english_name}" if english_name else "DESCRIPTION："
                if gross_weight:
                    worksheet["E9"].value = f"GRS.WT.: {gross_weight} KGS"
                worksheet["E10"].value = f"D:{length_value}×{width_value}×{height_value}CMS"
                worksheet["C12"].value = carton_count

                output_name = f"{sales_contract} {product_code}#{chinese_name} 唛头（TG）.xlsx"

            output_name = custom_mark_output_name(
                output_name,
                {
                    "delivery_date": delivery_date,
                    "sales_contract": sales_contract,
                    "customer_order": customer_order,
                    "product_code": product_code,
                    "chinese_name": chinese_name,
                },
                filename_fields,
                mark_output_suffix("唛头", market_code),
            )
            output_path = unique_path(output_dir, sanitize_filename(output_name))
            workbook.save(output_path)
            outputs.append(output_path)
        except Exception as exc:
            issues.append(f"第 {excel_row} 行生成失败：{exc}")

    if not outputs:
        if issues:
            raise ValueError("；".join(issues[:3]))
        raise ValueError("输入文件里没有找到可生成的有效数据行。")

    return outputs, issues


def writable_cell(worksheet, address: str):
    cell = worksheet[address]
    if isinstance(cell, MergedCell):
        for merged_range in worksheet.merged_cells.ranges:
            if address in merged_range:
                top_left = str(merged_range).split(":")[0]
                return worksheet[top_left]
    return cell


def set_cell(worksheet, address: str, value: Any) -> None:
    writable_cell(worksheet, address).value = value


def set_single_line_cell(worksheet, address: str, value: Any) -> None:
    cell = writable_cell(worksheet, address)
    cell.value = value
    alignment = copy(cell.alignment)
    alignment.wrap_text = False
    alignment.shrink_to_fit = True
    cell.alignment = alignment


def get_cell(worksheet, address: str) -> Any:
    return writable_cell(worksheet, address).value


def normalize_colon_space(text: Any) -> str:
    return re.sub(r"([：:])\s*", r"\1 ", "" if text is None else str(text)).strip()


def normalize_header_key(value: Any) -> str:
    return re.sub(r"[\s\u3000\xa0]+", "", clean_text(value)).lower()


def first_keycode_digits(value: Any) -> str:
    before_bracket = before_bracket_digits(value)
    if before_bracket:
        return before_bracket
    digits = "".join(re.findall(r"\d", clean_text(value)))
    return digits


def target_keycode(value: Any) -> str:
    return extract_inside_brackets(value) or first_keycode_digits(value)


def coerce_float(value: Any) -> float | None:
    text = clean_text(value)
    if not text:
        return None
    try:
        parsed = float(text.replace(",", ""))
    except Exception:
        return None
    if math.isnan(parsed):
        return None
    return parsed


def value_by_alias(worksheet, row_index: int, columns: dict[str, int], key: str) -> Any:
    column_index = columns.get(key)
    if not column_index:
        return None
    return worksheet.cell(row_index, column_index).value


def build_christmas_row_data(worksheet, row_index: int, columns: dict[str, int]) -> dict[str, Any]:
    return {
        key: value_by_alias(worksheet, row_index, columns, key)
        for key in CHRISTMAS_ORDER_COLUMN_ALIASES
    }


def row_data_contains_keywords(row_data: dict[str, Any], keywords: tuple[str, ...] = ("汇总", "合计", "总计")) -> bool:
    joined = "".join(clean_text(value) for value in row_data.values())
    return any(keyword in joined for keyword in keywords)


def christmas_row_has_content(row_data: dict[str, Any]) -> bool:
    return any(clean_text(value) for value in row_data.values())


def iter_christmas_order_rows(
    worksheet,
    header_row: int,
    columns: dict[str, int],
    *,
    blank_row_stop: int = 50,
):
    blank_streak = 0
    seen_content = False

    for row_index in range(header_row + 1, worksheet.max_row + 1):
        row_data = build_christmas_row_data(worksheet, row_index, columns)
        sales_contract = clean_text(row_data.get("sales_contract"))
        product_code = clean_text(row_data.get("product_code"))
        has_content = christmas_row_has_content(row_data)

        if seen_content and row_data_contains_keywords(row_data) and not (sales_contract and product_code):
            break

        if not has_content:
            blank_streak += 1
            if blank_streak >= blank_row_stop:
                break
            continue

        seen_content = True
        blank_streak = 0
        yield row_index, row_data


def find_alias_header_mapping(
    worksheet,
    column_aliases: dict[str, tuple[str, ...]],
    required_fields: tuple[str, ...],
    readable_fields: dict[str, str],
    error_label: str,
    *,
    max_scan_rows: int = 12,
) -> tuple[int, dict[str, int]]:
    alias_map = {
        key: {normalize_header_key(alias) for alias in aliases}
        for key, aliases in column_aliases.items()
    }
    best_header_row = 0
    best_columns: dict[str, int] = {}
    best_score = 0

    for row_index in range(1, min(worksheet.max_row, max_scan_rows) + 1):
        normalized_cells: dict[str, int] = {}
        for column_index in range(1, worksheet.max_column + 1):
            normalized = normalize_header_key(worksheet.cell(row_index, column_index).value)
            if normalized and normalized not in normalized_cells:
                normalized_cells[normalized] = column_index

        columns: dict[str, int] = {}
        for key, aliases in alias_map.items():
            for alias in aliases:
                if alias in normalized_cells:
                    columns[key] = normalized_cells[alias]
                    break

        score = sum(2 for field in required_fields if field in columns)
        score += len(columns)
        if score > best_score:
            best_header_row = row_index
            best_columns = columns
            best_score = score

    missing = [field for field in required_fields if field not in best_columns]
    if missing:
        raise ValueError(f"{error_label}数据表缺少必要列：{'、'.join(readable_fields.get(field, field) for field in missing)}")
    return best_header_row, best_columns


def find_header_mapping(worksheet, max_scan_rows: int = 12) -> tuple[int, dict[str, int]]:
    return find_alias_header_mapping(
        worksheet,
        CHRISTMAS_ORDER_COLUMN_ALIASES,
        CHRISTMAS_REQUIRED_FIELDS,
        CHRISTMAS_READABLE_FIELDS,
        "圣诞唛头",
        max_scan_rows=max_scan_rows,
    )


def find_cambodia_header_mapping(worksheet, max_scan_rows: int = 12) -> tuple[int, dict[str, int]]:
    return find_alias_header_mapping(
        worksheet,
        CAMBODIA_COLUMN_ALIASES,
        CAMBODIA_REQUIRED_FIELDS,
        CAMBODIA_READABLE_FIELDS,
        "柬埔寨唛头",
        max_scan_rows=max_scan_rows,
    )


def select_christmas_order_sheet(workbook) -> tuple[Any, int, dict[str, int]]:
    candidates = []
    for worksheet in workbook.worksheets:
        try:
            header_row, columns = find_header_mapping(worksheet)
        except ValueError:
            continue
        score = sum(1 for field in CHRISTMAS_REQUIRED_FIELDS if field in columns)
        score += sum(1 for field in ("pieces_each", "carton_count") if field in columns)
        preferred = 2 if worksheet.title == "汇总" else 1 if worksheet.title == "工作表1" else 0
        candidates.append((score, preferred, worksheet, header_row, columns))
    if not candidates:
        raise ValueError("没有在上传文件里找到圣诞唛头订单明细表。请确认表头包含销售合同、客户合同、客户简称、中文品名、产品编号、英文品名、合同数量。")
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, worksheet, header_row, columns = candidates[0]
    return worksheet, header_row, columns


def read_christmas_carton_markings(path: Path) -> dict[str, str]:
    workbook = openpyxl.load_workbook(path, data_only=True)
    worksheet = workbook.active
    header_row = 1
    headers = {
        normalize_header_key(worksheet.cell(header_row, column_index).value): column_index
        for column_index in range(1, worksheet.max_column + 1)
    }
    key_column = headers.get("keycode")
    marking_column = headers.get("cartonmarkings")
    if not key_column or not marking_column:
        raise ValueError("圣诞唛头红色行对照表缺少 KEYCODE 或 CARTON MARKINGS 列。")

    markings: dict[str, str] = {}
    for row_index in range(header_row + 1, worksheet.max_row + 1):
        key = first_keycode_digits(worksheet.cell(row_index, key_column).value)
        marking = clean_text(worksheet.cell(row_index, marking_column).value)
        if key and marking:
            markings[key] = marking
    if not markings:
        raise ValueError("圣诞唛头红色行对照表没有可用的 keycode 对照内容。")
    return markings


def christmas_carton_count(row_data: dict[str, Any]) -> str:
    existing = clean_text(row_data.get("carton_count"))
    if existing:
        return fmt_intlike(existing)

    quantity_total = coerce_float(row_data.get("quantity_total"))
    pieces_each = coerce_float(row_data.get("pieces_each"))
    if quantity_total is None or pieces_each in {None, 0}:
        return ""
    cartons = quantity_total / pieces_each
    if abs(cartons - round(cartons)) < 1e-9:
        return str(int(round(cartons)))
    return f"{cartons:.2f}".rstrip("0").rstrip(".")


def christmas_market(row_data: dict[str, Any]) -> str:
    sales_contract = clean_text(row_data.get("sales_contract")).upper()
    customer_short = clean_text(row_data.get("customer_short")).upper()
    if "TARGET" in customer_short or "TG" in sales_contract:
        return "Target"
    if "NZ" in sales_contract:
        return "NZ"
    return "AU"


def xmas_market(row_data: dict[str, Any]) -> str:
    sales_contract = clean_text(row_data.get("sales_contract")).upper()
    customer_short = clean_text(row_data.get("customer_short")).upper()
    if "TARGET" in customer_short or "TARGET" in sales_contract or "TG" in sales_contract:
        return "TG"
    if "NZ" in sales_contract:
        return "NZ"
    return "AU"


def weight_line(label_text: Any, number_text: str) -> str:
    base = clean_text(label_text)
    matched = re.match(r"^\s*(.*?[：:])", base)
    label = matched.group(1).strip() if matched else base.strip()
    return f"{label or 'WT:'} {number_text} KGS".strip()


def carton_line(label_text: Any, carton_count: str) -> str:
    base = clean_text(label_text) or "CARTON NO.:          OF"
    if not carton_count:
        return base
    if re.search(r"\bOF\b", base, flags=re.IGNORECASE):
        return re.sub(r"\bOF\b.*$", f"OF {carton_count}", base, flags=re.IGNORECASE).strip()
    return f"{base} OF {carton_count}".strip()


def fill_christmas_mark(worksheet, row_data: dict[str, Any], carton_marking: str, market: str) -> None:
    product_code = row_data.get("product_code")
    base_keycode = first_keycode_digits(product_code)
    display_keycode = target_keycode(product_code) if market == "Target" else base_keycode
    department_digits = last_three_digits_padded(row_data.get("customer_short"))
    customer_order = fmt_intlike(row_data.get("customer_order"))
    english_name = single_line_text(row_data.get("english_name"))
    pieces_each = fmt_intlike(row_data.get("pieces_each"))
    carton_count = christmas_carton_count(row_data)

    set_cell(worksheet, "A6", carton_marking)
    set_cell(worksheet, "D6", carton_marking)
    set_cell(worksheet, "A8", "ANKO")
    set_cell(worksheet, "E8", "ANKO")
    set_cell(worksheet, "A9", "NZ" if market == "NZ" else "AU")
    set_cell(worksheet, "E9", "NZ" if market == "NZ" else "AU")
    set_cell(worksheet, "A10", f"DEPARTMENT NO.:{department_digits}")
    set_cell(worksheet, "E10", "MADE IN CAMBODIA")
    set_cell(worksheet, "A11", "ORDER NO.:")
    set_cell(worksheet, "B11", customer_order)
    set_cell(worksheet, "A12", f"KEYCODE:{display_keycode}" if display_keycode else "KEYCODE:")
    set_single_line_cell(worksheet, "A13", f"BRIEF PRODUCT DESCRIPTION:{english_name}" if english_name else "BRIEF PRODUCT DESCRIPTION:")

    gross_weight = fmt_dim(row_data.get("gross_weight"))
    net_weight = fmt_dim(row_data.get("net_weight"))
    e11_base = get_cell(worksheet, "E11")
    e12_base = get_cell(worksheet, "E12")
    set_cell(worksheet, "E11", weight_line(e11_base, gross_weight) if gross_weight else clean_text(e11_base))
    set_cell(worksheet, "E12", weight_line(e12_base, net_weight) if net_weight else clean_text(e12_base))

    length_value = fmt_dim(row_data.get("length"))
    width_value = fmt_dim(row_data.get("width"))
    height_value = fmt_dim(row_data.get("height"))
    if length_value or width_value or height_value:
        set_cell(worksheet, "E13", f"D:{length_value}×{width_value}×{height_value}CMS")
    else:
        set_cell(worksheet, "E13", clean_text(get_cell(worksheet, "E13")) or "D:     ×    ×    CMS")

    if market == "Target":
        set_cell(worksheet, "A14", "CARTON NO.:          OF")
        set_cell(worksheet, "C14", carton_count)
    else:
        set_cell(worksheet, "A14", f"QTY ISSUE PACK:{pieces_each}pcs Only" if pieces_each else "QTY ISSUE PACK:")
        set_cell(worksheet, "A15", f"QTY SHIPPER PACK:{pieces_each}pcs Only" if pieces_each else "QTY SHIPPER PACK:")
        set_cell(worksheet, "A16", "CARTON NO.:          OF")
        set_cell(worksheet, "C16", carton_count)


def fill_xmas_mark(worksheet, row_data: dict[str, Any], market: str) -> None:
    product_code = row_data.get("product_code")
    base_keycode = first_keycode_digits(product_code)
    display_keycode = target_keycode(product_code) if market == "TG" else base_keycode
    department_digits = last_three_digits_padded(row_data.get("customer_short"))
    customer_order = fmt_intlike(row_data.get("customer_order"))
    english_name = single_line_text(row_data.get("english_name"))
    pieces_each = fmt_intlike(row_data.get("pieces_each"))
    carton_count = christmas_carton_count(row_data)
    market_label = "NZ" if market == "NZ" else "AU"

    set_cell(worksheet, "B9", "ANKO")
    set_cell(worksheet, "E9", "ANKO")
    set_cell(worksheet, "B10", market_label)
    set_cell(worksheet, "E10", market_label)
    set_cell(worksheet, "B11", f"DEPARTMENT NO.:{department_digits}")
    set_cell(worksheet, "B12", f"ORDER NO.:{customer_order}" if customer_order else "ORDER NO.:")
    set_cell(worksheet, "B13", f"KEYCODE:{display_keycode}" if display_keycode else "KEYCODE:")
    set_single_line_cell(worksheet, "B14", f"BRIEF PRODUCT DESCRIPTION:{english_name}" if english_name else "BRIEF PRODUCT DESCRIPTION:")

    gross_weight = fmt_dim(row_data.get("gross_weight"))
    e12_base = get_cell(worksheet, "E12")
    set_cell(worksheet, "E12", weight_line(e12_base, gross_weight) if gross_weight else clean_text(e12_base))

    length_value = fmt_dim(row_data.get("length"))
    width_value = fmt_dim(row_data.get("width"))
    height_value = fmt_dim(row_data.get("height"))
    if length_value or width_value or height_value:
        set_cell(worksheet, "E13", f"D:{length_value}×{width_value}×{height_value}CMS")
    else:
        set_cell(worksheet, "E13", clean_text(get_cell(worksheet, "E13")) or "D:     ×    ×    CMS")

    if market == "TG":
        set_cell(worksheet, "B15", carton_line(get_cell(worksheet, "B15"), carton_count))
    else:
        set_cell(worksheet, "B15", f"QTY ISSUE PACK:{pieces_each}pcs Only" if pieces_each else "QTY ISSUE PACK:")
        set_cell(worksheet, "B16", f"QTY SHIPPER PACK:{pieces_each}pcs Only" if pieces_each else "QTY SHIPPER PACK:")
        set_cell(worksheet, "B17", carton_line(get_cell(worksheet, "B17"), carton_count))


def generate_christmas_mark_files(
    input_path: Path,
    au_template_path: Path,
    nz_template_path: Path,
    target_template_path: Path,
    carton_markings_path: Path,
    output_dir: Path,
    filename_fields: Iterable[str] | None = None,
) -> tuple[list[Path], list[str]]:
    if input_path.suffix.lower() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        raise ValueError("柬埔寨圣诞唛头请上传 .xlsx / .xlsm 这类 Excel 文件。")

    workbook_data = openpyxl.load_workbook(input_path, data_only=True)
    worksheet_data, header_row, columns = select_christmas_order_sheet(workbook_data)
    carton_markings = read_christmas_carton_markings(carton_markings_path)
    output_dir.mkdir(parents=True, exist_ok=True)

    outputs: list[Path] = []
    issues: list[str] = []

    template_paths = {
        "AU": au_template_path,
        "NZ": nz_template_path,
        "Target": target_template_path,
    }

    for row_index, row_data in iter_christmas_order_rows(worksheet_data, header_row, columns):
        sales_contract = clean_text(row_data.get("sales_contract"))
        product_code = clean_text(row_data.get("product_code"))
        if not sales_contract and not product_code:
            continue
        if not sales_contract or not product_code:
            issues.append(f"第 {row_index} 行缺少销售合同或产品编号，已跳过。")
            continue

        try:
            market = christmas_market(row_data)
            template_path = template_paths[market]
            base_keycode = first_keycode_digits(product_code)
            carton_marking = carton_markings.get(base_keycode, "")
            if not carton_marking:
                issues.append(f"第 {row_index} 行 keycode {base_keycode or product_code} 未在固定红色行对照表中找到。")

            template_workbook = openpyxl.load_workbook(template_path, data_only=False)
            template_worksheet = template_workbook.active
            fill_christmas_mark(template_worksheet, row_data, carton_marking, market)

            filename_keycode = target_keycode(product_code) if market == "Target" else base_keycode
            chinese_name = clean_text(row_data.get("chinese_name"))
            output_name = f"{sales_contract} {filename_keycode}#{chinese_name} 圣诞唛头（{market}）.xlsx"
            output_name = custom_mark_output_name(
                output_name,
                {
                    "delivery_date": row_data.get("delivery_date"),
                    "sales_contract": sales_contract,
                    "customer_order": row_data.get("customer_order"),
                    "product_code": product_code,
                    "chinese_name": chinese_name,
                },
                filename_fields,
                mark_output_suffix("柬埔寨圣诞唛头", market),
            )
            output_path = unique_path(output_dir, sanitize_filename(output_name))
            template_workbook.save(output_path)
            outputs.append(output_path)
        except Exception as exc:
            issues.append(f"第 {row_index} 行生成失败：{exc}")

    if not outputs:
        if issues:
            raise ValueError("；".join(issues[:3]))
        raise ValueError("输入文件里没有找到可生成的有效数据行。")

    return outputs, issues


def generate_xmas_mark_files(
    input_path: Path,
    au_template_path: Path,
    nz_template_path: Path,
    tg_template_path: Path,
    output_dir: Path,
    filename_fields: Iterable[str] | None = None,
) -> tuple[list[Path], list[str]]:
    if input_path.suffix.lower() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        raise ValueError("圣诞唛头请上传 .xlsx / .xlsm 这类 Excel 文件。")

    workbook_data = openpyxl.load_workbook(input_path, data_only=True)
    worksheet_data, header_row, columns = select_christmas_order_sheet(workbook_data)
    output_dir.mkdir(parents=True, exist_ok=True)

    outputs: list[Path] = []
    issues: list[str] = []

    template_paths = {
        "AU": au_template_path,
        "NZ": nz_template_path,
        "TG": tg_template_path,
    }

    for row_index, row_data in iter_christmas_order_rows(worksheet_data, header_row, columns):
        sales_contract = clean_text(row_data.get("sales_contract"))
        product_code = clean_text(row_data.get("product_code"))
        if not sales_contract and not product_code:
            continue
        if not sales_contract or not product_code:
            issues.append(f"第 {row_index} 行缺少销售合同或产品编号，已跳过。")
            continue

        try:
            market = xmas_market(row_data)
            template_workbook = openpyxl.load_workbook(template_paths[market], data_only=False)
            template_worksheet = template_workbook.active
            fill_xmas_mark(template_worksheet, row_data, market)

            filename_keycode = target_keycode(product_code) if market == "TG" else first_keycode_digits(product_code)
            chinese_name = clean_text(row_data.get("chinese_name"))
            output_name = f"{sales_contract} {filename_keycode}#{chinese_name} 040部门圣诞唛头（{market}）.xlsx"
            output_name = custom_mark_output_name(
                output_name,
                {
                    "delivery_date": row_data.get("delivery_date"),
                    "sales_contract": sales_contract,
                    "customer_order": row_data.get("customer_order"),
                    "product_code": product_code,
                    "chinese_name": chinese_name,
                },
                filename_fields,
                mark_output_suffix("040圣诞唛头", market),
            )
            output_path = unique_path(output_dir, sanitize_filename(output_name))
            template_workbook.save(output_path)
            outputs.append(output_path)
        except Exception as exc:
            issues.append(f"第 {row_index} 行生成失败：{exc}")

    if not outputs:
        if issues:
            raise ValueError("；".join(issues[:3]))
        raise ValueError("输入文件里没有找到可生成的有效数据行。")

    return outputs, issues


def freeze_formulas(target_worksheet, cached_worksheet) -> None:
    for row_index in range(1, target_worksheet.max_row + 1):
        for column_index in range(1, target_worksheet.max_column + 1):
            cell = target_worksheet.cell(row_index, column_index)
            if isinstance(cell, MergedCell):
                continue
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.value = cached_worksheet.cell(row_index, column_index).value


def worksheet_is_blank_row(worksheet, row_index: int) -> bool:
    for column_index in range(1, worksheet.max_column + 1):
        if clean_text(worksheet.cell(row_index, column_index).value) != "":
            return False
    return True


def last_meaningful_row(worksheet, start_row: int = 2) -> int:
    row_index = worksheet.max_row
    while row_index >= start_row and worksheet_is_blank_row(worksheet, row_index):
        row_index -= 1
    return row_index


def row_contains_keywords(worksheet, row_index: int, keywords: tuple[str, ...] = ("汇总", "合计", "总计")) -> bool:
    joined = "".join(
        clean_text(worksheet.cell(row_index, column_index).value)
        for column_index in range(1, worksheet.max_column + 1)
    )
    return any(keyword in joined for keyword in keywords)


def select_cambodia_mark_sheet(workbook) -> tuple[Any, int, dict[str, int]]:
    candidates = []
    for worksheet in workbook.worksheets:
        try:
            header_row, columns = find_cambodia_header_mapping(worksheet)
        except ValueError:
            continue
        score = sum(2 for field in CAMBODIA_REQUIRED_FIELDS if field in columns)
        score += sum(1 for field in CAMBODIA_OPTIONAL_FIELDS if field in columns)
        preferred = 2 if worksheet.title == "汇总" else 1 if worksheet.title == "工作表1" else 0
        candidates.append((score, preferred, worksheet, header_row, columns))
    if not candidates:
        raise ValueError("没有在上传文件里找到柬埔寨唛头明细表。请确认表头包含销售合同、客户合同、中文品名、产品编号、英文品名、单箱或装量、箱数。")
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, worksheet, header_row, columns = candidates[0]
    return worksheet, header_row, columns


def build_cambodia_row_data(worksheet, row_index: int, columns: dict[str, int]) -> dict[str, Any]:
    return {
        key: value_by_alias(worksheet, row_index, columns, key)
        for key in CAMBODIA_COLUMN_ALIASES
    }


def cambodia_row_has_content(row_data: dict[str, Any]) -> bool:
    return any(clean_text(value) for value in row_data.values())


def cambodia_row_contains_keywords(row_data: dict[str, Any], keywords: tuple[str, ...] = ("汇总", "合计", "总计")) -> bool:
    joined = "".join(clean_text(value) for value in row_data.values())
    return any(keyword in joined for keyword in keywords)


def iter_cambodia_mark_rows(
    worksheet,
    header_row: int,
    columns: dict[str, int],
    *,
    blank_row_stop: int = 50,
):
    blank_streak = 0
    seen_content = False

    for row_index in range(header_row + 1, worksheet.max_row + 1):
        row_data = build_cambodia_row_data(worksheet, row_index, columns)
        sales_contract = clean_text(row_data.get("sales_contract"))
        has_content = cambodia_row_has_content(row_data)

        if seen_content and cambodia_row_contains_keywords(row_data) and not sales_contract:
            break

        if not has_content:
            blank_streak += 1
            if blank_streak >= blank_row_stop:
                break
            continue

        seen_content = True
        blank_streak = 0
        if sales_contract:
            yield row_index, row_data


def fill_cambodia_mark(worksheet, row_data: dict[str, Any]) -> None:
    set_cell(worksheet, "A9", normalize_colon_space(f"{clean_text(get_cell(worksheet, 'A9'))}076"))
    set_cell(worksheet, "A10", normalize_colon_space(f"{clean_text(get_cell(worksheet, 'A10'))}{clean_text(row_data.get('customer_order'))}"))
    set_cell(worksheet, "A11", normalize_colon_space(f"{clean_text(get_cell(worksheet, 'A11'))}{clean_text(row_data.get('product_code'))}"))
    set_single_line_cell(worksheet, "A12", f"{clean_text(get_cell(worksheet, 'A12'))}{single_line_text(row_data.get('english_name'))}")

    carton_qty = clean_text(row_data.get("pieces_each"))
    set_cell(worksheet, "A13", normalize_colon_space(f"{clean_text(get_cell(worksheet, 'A13'))}{carton_qty}pcs only"))
    set_cell(worksheet, "A14", normalize_colon_space(f"{clean_text(get_cell(worksheet, 'A14'))}{carton_qty}pcs only"))

    carton_no = clean_text(row_data.get("carton_count"))
    a15_original = clean_text(get_cell(worksheet, "A15"))
    set_cell(worksheet, "A15", f"{a15_original} {carton_no}".strip() if carton_no else a15_original)
    set_cell(worksheet, "C15", "")

    gross_weight = fmt_dim(row_data.get("gross_weight"))
    net_weight = fmt_dim(row_data.get("net_weight"))

    e10_base = get_cell(worksheet, "E10")
    e11_base = get_cell(worksheet, "E11")
    set_cell(worksheet, "E10", weight_line(e10_base, gross_weight) if gross_weight else clean_text(e10_base))
    set_cell(worksheet, "E11", weight_line(e11_base, net_weight) if net_weight else clean_text(e11_base))

    length_value = fmt_dim(row_data.get("length"))
    width_value = fmt_dim(row_data.get("width"))
    height_value = fmt_dim(row_data.get("height"))
    if length_value or width_value or height_value:
        set_cell(worksheet, "E12", f"D:{length_value}×{width_value}×{height_value}CMS")
    else:
        set_cell(worksheet, "E12", clean_text(get_cell(worksheet, "E12")) or "D:     ×    ×    CMS")


def generate_cambodia_mark_files(
    input_path: Path,
    au_template_path: Path,
    nz_template_path: Path,
    output_dir: Path,
    filename_fields: Iterable[str] | None = None,
) -> tuple[list[Path], list[str]]:
    if input_path.suffix.lower() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        raise ValueError("柬埔寨唛头请上传 .xlsx / .xlsm 这类 Excel 文件。")

    workbook_data = openpyxl.load_workbook(input_path, data_only=True)
    worksheet_data, header_row, columns = select_cambodia_mark_sheet(workbook_data)
    output_dir.mkdir(parents=True, exist_ok=True)

    outputs: list[Path] = []
    issues: list[str] = []

    for row_index, row_data in iter_cambodia_mark_rows(worksheet_data, header_row, columns):
        sales_contract = clean_text(row_data.get("sales_contract"))
        product_code = clean_text(row_data.get("product_code"))
        if not sales_contract and not product_code:
            continue
        if not sales_contract or not product_code:
            issues.append(f"第 {row_index} 行缺少销售合同或产品编号，已跳过。")
            continue

        try:
            is_nz = "NZ" in sales_contract.upper()
            template_path = nz_template_path if is_nz else au_template_path
            market = "NZ" if is_nz else "AU"

            template_workbook = openpyxl.load_workbook(template_path, data_only=False)
            template_worksheet = template_workbook.active
            cached_workbook = openpyxl.load_workbook(template_path, data_only=True)
            cached_worksheet = cached_workbook.active

            fill_cambodia_mark(template_worksheet, row_data)
            freeze_formulas(template_worksheet, cached_worksheet)

            key_digits = before_bracket_digits(product_code) or product_code
            chinese_name = clean_text(row_data.get("chinese_name"))
            output_name = f"{sales_contract} {key_digits}#{chinese_name} 唛头（{market}）.xlsx"
            output_name = custom_mark_output_name(
                output_name,
                {
                    "delivery_date": row_data.get("delivery_date"),
                    "sales_contract": sales_contract,
                    "customer_order": row_data.get("customer_order"),
                    "product_code": product_code,
                    "chinese_name": chinese_name,
                },
                filename_fields,
                mark_output_suffix("柬埔寨唛头", market),
            )
            output_path = unique_path(output_dir, sanitize_filename(output_name))
            template_workbook.save(output_path)
            outputs.append(output_path)
        except Exception as exc:
            issues.append(f"第 {row_index} 行生成失败：{exc}")

    if not outputs:
        if issues:
            raise ValueError("；".join(issues[:3]))
        raise ValueError("输入文件里没有找到可生成的有效数据行。")

    return outputs, issues
