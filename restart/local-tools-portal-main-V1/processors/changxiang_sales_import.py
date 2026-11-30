from __future__ import annotations

from collections import OrderedDict
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
import re
from typing import Any, Iterable

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.utils.datetime import from_excel


SOURCE_REQUIRED_HEADERS = (
    "Customer Name",
    "Product Category",
    "PO No.",
    "PO Date",
    "FF Due Date",
    "Final Destination",
    "Keycode/ Style No.",
    "Total Qty",
)

TARGET_SOURCE_REQUIRED_HEADERS = (
    "PO_NO",
    "PO_STATUS",
    "FF_DATE",
    "PORT_OF_LDNG",
    "VPC_CASE_PACK_ID",
    "KMART_KEYCODE",
    "ORDER_QTY",
    "DEPT_NO",
    "DEPT_NAME",
)

SOURCE_FORMAT_VENDOR_PURCHASE_ORDERS = "vendor_purchase_orders"
SOURCE_FORMAT_TARGET_LYNX = "target_lynx_po_extract"
SOURCE_TARGET_HEADER = "源文件Target编号"

SALES_HEADERS = (
    "销售合同",
    "我司编号",
    "合同状态",
    "客户编号",
    "客户简称",
    "联系人",
    "我方公司",
    "结算类别",
    "销售币种",
    "结汇方式",
    "价格条款",
    "客户合同",
    "合同日期",
    "交货日期",
    "销售员",
    "贸易国别",
)

STAGE_PRODUCT_HEADERS = (
    "外销合同",
    "产品编号",
    "合同数量",
    "客户合同",
)

FINAL_PRODUCT_HEADERS = STAGE_PRODUCT_HEADERS[:3]

CUSTOMER_MAPPING_HEADERS = (
    "客户名称",
    "客户编码",
)

TARGET_MAPPING_HEADERS = (
    "KMART_KEYCODE",
    "TARGET_KEYCODE",
)

CUSTOMER_HEADER_ALIASES = {
    "客户名称": (
        "客户名称",
        "客户匹配键",
        "客户简称",
        "CUSTOMER_NAME",
        "Customer Name",
        "CUSTOMER_KEY",
        "Customer Key",
    ),
    "客户编码": ("客户编码", "客户编号", "CUSTOMER_CODE", "Customer Code"),
}

TARGET_HEADER_ALIASES = {
    "KMART_KEYCODE": ("KMART_KEYCODE", "KMART编号", "KMART 编号", "产品编号"),
    "TARGET_KEYCODE": ("TARGET_KEYCODE", "TARGET编号", "Target编号", "Target 编号"),
}

EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

HEADER_FILL = PatternFill(fill_type="solid", fgColor="FF1F4E78")
HEADER_FONT = Font(name="微软雅黑", size=10, bold=True, color="FFFFFFFF")
BODY_FONT = Font(name="微软雅黑", size=10, color="FF1F2937")
INPUT_FILL = PatternFill(fill_type="solid", fgColor="FFFFF2CC")
HELPER_FILL = PatternFill(fill_type="solid", fgColor="FFE7E6E6")
THIN_SIDE = Side(style="thin", color="FFD1D5DB")
BODY_BORDER = Border(bottom=THIN_SIDE)
CENTER = Alignment(horizontal="center", vertical="center")
LEFT = Alignment(horizontal="left", vertical="center")
RIGHT = Alignment(horizontal="right", vertical="center")


@dataclass(frozen=True)
class CustomerMappingRow:
    customer_name: str
    customer_code: str


@dataclass(frozen=True)
class TargetMappingRow:
    kmart_keycode: str
    target_keycode: str


@dataclass(frozen=True)
class MappingUploadResult:
    rows: tuple[dict[str, str], ...]
    imported_count: int
    duplicate_count: int
    skipped_count: int
    conflicts: tuple[str, ...]
    invalid_rows: tuple[str, ...]


@dataclass(frozen=True)
class StageOneResult:
    workbook_bytes: bytes
    output_name: str
    sales_contract_count: int
    product_row_count: int
    total_quantity: float
    source_format: str
    source_target_rows: tuple[TargetMappingRow, ...]


@dataclass(frozen=True)
class MissingTargetRow:
    kmart_keycode: str
    row_count: int
    customer_contracts: tuple[str, ...]
    total_quantity: float


@dataclass(frozen=True)
class FinalWorkbookResult:
    workbook_bytes: bytes
    output_name: str
    sales_contract_count: int
    product_row_count: int
    total_quantity: float
    unmatched_target_keys: tuple[str, ...]
    unmatched_target_row_count: int


class MissingCustomerMappingsError(ValueError):
    def __init__(self, customer_keys: Iterable[str]):
        self.customer_keys = tuple(sorted({clean_text(value) for value in customer_keys if clean_text(value)}))
        joined = "、".join(self.customer_keys[:20])
        suffix = "" if len(self.customer_keys) <= 20 else f" 等 {len(self.customer_keys)} 项"
        super().__init__(f"客户信息维护表缺少：{joined}{suffix}")


class MissingTargetMappingsError(ValueError):
    def __init__(self, rows: Iterable[MissingTargetRow]):
        self.rows = tuple(rows)
        super().__init__(f"有 {len(self.rows)} 个产品编号没有对应 Target 编号，未生成最终文件。")


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
    else:
        text = str(value).strip()
    if text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def normalize_identifier(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, "g")
    text = clean_text(value)
    if text.endswith(".0"):
        prefix = text[:-2]
        if prefix and prefix.lstrip("-").isdigit():
            return prefix
    return text


def normalize_customer_key(value: Any) -> str:
    return " ".join(clean_text(value).upper().split())


def _number(value: Any, *, label: str) -> float:
    if isinstance(value, bool) or value is None or clean_text(value) == "":
        raise ValueError(f"{label}不能为空。")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}不是有效数字：{value}") from exc
    if number != number:
        raise ValueError(f"{label}不是有效数字：{value}")
    return number


def _excel_number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else float(value)


def _date_value(value: Any, *, label: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            converted = from_excel(value)
        except Exception as exc:
            raise ValueError(f"{label}不是有效日期：{value}") from exc
        return converted.date() if isinstance(converted, datetime) else converted

    text = clean_text(value)
    for format_code in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y.%m.%d",
        "%m/%d/%Y",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(text, format_code).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).date()
    except ValueError as exc:
        raise ValueError(f"{label}不是有效日期：{value}") from exc


def _find_header_row(worksheet, required_headers: Iterable[str], *, search_rows: int = 20) -> tuple[int, dict[str, int]]:
    required = tuple(required_headers)
    for row_number in range(1, min(worksheet.max_row, search_rows) + 1):
        values = {
            clean_text(worksheet.cell(row=row_number, column=column_number).value): column_number
            for column_number in range(1, worksheet.max_column + 1)
            if clean_text(worksheet.cell(row=row_number, column=column_number).value)
        }
        if all(header in values for header in required):
            return row_number, {header: values[header] for header in required}
    raise KeyError(f"没有找到完整表头：{'、'.join(required)}")


def _header_positions(values: Iterable[Any], required_headers: Iterable[str]) -> dict[str, int] | None:
    available = {
        clean_text(value): index
        for index, value in enumerate(values)
        if clean_text(value)
    }
    required = tuple(required_headers)
    if not all(header in available for header in required):
        return None
    return {header: available[header] for header in required}


def _target_ff_date(value: Any, *, label: str) -> date:
    if isinstance(value, (date, datetime, int, float)) and not isinstance(value, bool):
        return _date_value(value, label=label)
    text = clean_text(value)
    for format_code in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, format_code).date()
        except ValueError:
            continue
    raise ValueError(f"{label}不是有效日期：{value}")


def _target_order_date(workbook, path: Path, ff_dates: Iterable[date]) -> date:
    created = getattr(workbook.properties, "created", None)
    if isinstance(created, datetime):
        return created.date()
    if isinstance(created, date):
        return created

    due_dates = tuple(ff_dates)
    inferred_year = min(due_dates).year if due_dates else datetime.now().year
    matches = re.findall(r"(?<!\d)(\d{4})(?!\d)", path.stem)
    for value in reversed(matches):
        month = int(value[:2])
        day = int(value[2:])
        try:
            candidate = date(inferred_year, month, day)
        except ValueError:
            continue
        if due_dates and candidate > min(due_dates) + timedelta(days=60):
            candidate = date(inferred_year - 1, month, day)
        return candidate
    raise ValueError(
        "Target 新订单表没有可用的订单日期；请保留原始 Excel 文件属性，或让文件名包含 MMDD 日期。"
    )


def _target_customer_key(department_number: Any, port_of_loading: Any) -> str:
    department = normalize_identifier(department_number).zfill(3)
    port = normalize_customer_key(port_of_loading)
    suffix = "（KH）" if "SIHANOUKVILLE" in port or "CAMBODIA" in port else ""
    return normalize_customer_key(f"TARGET {department}{suffix}")


def _canonical_target_rows(workbook, path: Path, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    active_rows: list[dict[str, Any]] = []
    ff_dates: list[date] = []
    for row in rows:
        source_row = row.get("_source_row", "?")
        statuses = " ".join(
            clean_text(row.get(header))
            for header in ("PO_STATUS", "PO_LINE_STATUS")
            if clean_text(row.get(header))
        ).casefold()
        if "cancel" in statuses:
            continue
        ff_date = _target_ff_date(row.get("FF_DATE"), label=f"Target 源文件第 {source_row} 行 FF_DATE")
        ff_dates.append(ff_date)
        active_rows.append({**row, "_ff_date": ff_date})

    if not active_rows:
        raise ValueError("Target 源文件没有可处理的有效订单行。")

    order_date = _target_order_date(workbook, path, ff_dates)
    aggregated: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
    for row in active_rows:
        source_row = row.get("_source_row", "?")
        po_number = normalize_identifier(row.get("PO_NO"))
        product_number = normalize_identifier(row.get("KMART_KEYCODE"))
        department_number = normalize_identifier(row.get("DEPT_NO"))
        port_of_loading = clean_text(row.get("PORT_OF_LDNG"))
        if not po_number:
            raise ValueError(f"Target 源文件第 {source_row} 行缺少 PO_NO。")
        if not product_number:
            raise ValueError(f"Target 源文件第 {source_row} 行缺少 KMART_KEYCODE。")
        if not department_number:
            raise ValueError(f"Target 源文件第 {source_row} 行缺少 DEPT_NO。")
        if not port_of_loading:
            raise ValueError(f"Target 源文件第 {source_row} 行缺少 PORT_OF_LDNG。")

        quantity = _number(row.get("ORDER_QTY"), label=f"Target 源文件第 {source_row} 行 ORDER_QTY")
        source_target = normalize_identifier(row.get("VPC_CASE_PACK_ID"))
        customer_key = _target_customer_key(department_number, port_of_loading)
        department_name = clean_text(row.get("DEPT_NAME"))
        canonical = {
            "Customer Name": "TARGET",
            "Product Category": f"{department_number.zfill(3)} - {department_name}".rstrip(),
            "PO No.": po_number,
            "PO Date": order_date,
            "FF Due Date": row["_ff_date"],
            "Final Destination": "AU",
            "Keycode/ Style No.": product_number,
            "Total Qty": quantity,
            "_customer_key": customer_key,
            "_source_target": source_target,
            "_source_format": SOURCE_FORMAT_TARGET_LYNX,
            "_source_row": source_row,
        }
        aggregation_key = (po_number, product_number)
        previous = aggregated.get(aggregation_key)
        if previous is None:
            aggregated[aggregation_key] = canonical
            continue
        if previous["_customer_key"] != customer_key or previous["FF Due Date"] != row["_ff_date"]:
            raise ValueError(
                f"Target 客户合同 {po_number} 的产品 {product_number} 客户或 FF_DATE 前后不一致。"
            )
        previous_target = clean_text(previous.get("_source_target"))
        if previous_target and source_target and previous_target != source_target:
            raise ValueError(
                f"Target 客户合同 {po_number} 的产品 {product_number} 出现多个 VPC_CASE_PACK_ID。"
            )
        if not previous_target and source_target:
            previous["_source_target"] = source_target
        previous["Total Qty"] = float(previous["Total Qty"]) + quantity
    return list(aggregated.values())


def _source_rows(path: Path) -> list[dict[str, Any]]:
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        worksheet = workbook.active
        # A few exports declare a used range that ends at the header even though
        # worksheet XML contains many data rows. Recalculate the dimensions so
        # those rows are not silently skipped in read-only mode.
        worksheet.reset_dimensions()
        worksheet.calculate_dimension(force=True)
        columns: dict[str, int] | None = None
        source_format = ""
        rows: list[dict[str, Any]] = []
        for row_number, values in enumerate(worksheet.iter_rows(values_only=True), start=1):
            if columns is None:
                standard_columns = _header_positions(values, SOURCE_REQUIRED_HEADERS)
                target_columns = _header_positions(values, TARGET_SOURCE_REQUIRED_HEADERS)
                if standard_columns is not None:
                    columns = standard_columns
                    source_format = SOURCE_FORMAT_VENDOR_PURCHASE_ORDERS
                    continue
                if target_columns is not None:
                    columns = target_columns
                    source_format = SOURCE_FORMAT_TARGET_LYNX
                    continue
                if row_number >= 20:
                    break
                continue
            if _header_positions(values, columns) is not None:
                continue
            row = {
                header: values[column_number] if column_number < len(values) else None
                for header, column_number in columns.items()
            }
            if not any(clean_text(value) for value in row.values()):
                continue
            row["_source_row"] = row_number
            row["_source_format"] = source_format
            rows.append(row)
        if columns is None:
            raise KeyError(
                "没有识别到支持的订单格式；请上传 Vendor Purchase Orders 或 Target Lynx PO Extract 原始表。"
            )
        if not rows:
            raise ValueError("源文件没有可处理的数据行。")
        if source_format == SOURCE_FORMAT_TARGET_LYNX:
            return _canonical_target_rows(workbook, path, rows)
        for row in rows:
            row["_source_target"] = ""
        return rows
    finally:
        workbook.close()


def customer_key_from_source_row(row: dict[str, Any]) -> str:
    override = normalize_customer_key(row.get("_customer_key"))
    if override:
        return override
    customer_name = normalize_customer_key(row.get("Customer Name"))
    category = clean_text(row.get("Product Category"))
    category_code = category[:3].strip()
    if not customer_name or not category_code:
        source_row = row.get("_source_row", "?")
        raise ValueError(f"源文件第 {source_row} 行缺少 Customer Name 或 Product Category。")
    return normalize_customer_key(f"{customer_name} {category_code}")


def _customer_lookup(customer_rows: Iterable[dict[str, Any]]) -> dict[str, CustomerMappingRow]:
    lookup: dict[str, CustomerMappingRow] = {}
    for row in customer_rows:
        customer_name = clean_text(
            row.get("客户名称")
            or row.get("客户匹配键")
            or row.get("客户简称")
        )
        key = normalize_customer_key(customer_name)
        if not key:
            continue
        customer_code = normalize_identifier(row.get("客户编码") or row.get("客户编号"))
        if not customer_code:
            continue
        lookup[key] = CustomerMappingRow(customer_name, customer_code)
    return lookup


def _target_lookup(target_rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for row in target_rows:
        kmart = normalize_identifier(row.get("KMART_KEYCODE"))
        target = normalize_identifier(row.get("TARGET_KEYCODE"))
        if kmart and target:
            lookup[kmart] = target
    return lookup


def _validate_source_group(
    po_number: str,
    existing: dict[str, Any],
    incoming: dict[str, Any],
) -> None:
    comparisons = {
        "客户名称": (existing["customer_key"], incoming["customer_key"]),
        "合同日期": (existing["contract_date"], incoming["contract_date"]),
        "交货日期": (existing["delivery_date"], incoming["delivery_date"]),
        "贸易国别": (existing["destination"], incoming["destination"]),
    }
    changed = [label for label, (old, new) in comparisons.items() if old != new]
    if changed:
        raise ValueError(f"客户合同 {po_number} 的 {'、'.join(changed)} 前后不一致，请先检查源文件。")


def _style_table_sheet(worksheet, widths: Iterable[float], *, editable_column: int | None = None) -> None:
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = f"A1:{worksheet.cell(row=1, column=worksheet.max_column).coordinate}"
    worksheet.sheet_view.showGridLines = False
    worksheet.row_dimensions[1].height = 28
    for column_number, width in enumerate(widths, start=1):
        worksheet.column_dimensions[worksheet.cell(row=1, column=column_number).column_letter].width = width
    for cell in worksheet[1]:
        cell.fill = copy(HEADER_FILL)
        cell.font = copy(HEADER_FONT)
        cell.alignment = copy(CENTER)
    for row in worksheet.iter_rows(min_row=2):
        worksheet.row_dimensions[row[0].row].height = 22
        for cell in row:
            cell.font = copy(BODY_FONT)
            cell.border = copy(BODY_BORDER)
            cell.alignment = copy(LEFT)
        if editable_column is not None:
            row[editable_column - 1].fill = copy(INPUT_FILL)
            row[editable_column - 1].protection = Protection(locked=False)


def build_stage_one_workbook(
    source_path: Path,
    customer_rows: Iterable[dict[str, Any]],
) -> StageOneResult:
    rows = _source_rows(source_path)
    source_format = clean_text(rows[0].get("_source_format")) or SOURCE_FORMAT_VENDOR_PURCHASE_ORDERS
    customer_lookup = _customer_lookup(customer_rows)

    prepared_rows: list[dict[str, Any]] = []
    source_target_rows: OrderedDict[tuple[str, str], TargetMappingRow] = OrderedDict()
    missing_customer_keys: set[str] = set()
    for source in rows:
        source_row = source.get("_source_row", "?")
        po_number = normalize_identifier(source.get("PO No."))
        product_number = normalize_identifier(source.get("Keycode/ Style No."))
        if not po_number:
            raise ValueError(f"源文件第 {source_row} 行缺少 PO No.。")
        if not product_number:
            raise ValueError(f"源文件第 {source_row} 行缺少 Keycode/ Style No.。")
        customer_key = customer_key_from_source_row(source)
        customer = customer_lookup.get(customer_key)
        if customer is None:
            missing_customer_keys.add(customer_key)

        quantity = _number(source.get("Total Qty"), label=f"源文件第 {source_row} 行 Total Qty")
        source_target = normalize_identifier(source.get("_source_target"))
        if source_target:
            mapping_identity = (product_number, source_target)
            source_target_rows.setdefault(
                mapping_identity,
                TargetMappingRow(product_number, source_target),
            )
        prepared_rows.append(
            {
                "po_number": po_number,
                "customer_key": customer_key,
                "customer": customer,
                "contract_date": _date_value(source.get("PO Date"), label=f"源文件第 {source_row} 行 PO Date"),
                "delivery_date": _date_value(
                    source.get("FF Due Date"), label=f"源文件第 {source_row} 行 FF Due Date"
                )
                - timedelta(days=7),
                "destination": clean_text(source.get("Final Destination")),
                "product_number": product_number,
                "source_target": source_target,
                "quantity": quantity,
            }
        )

    if missing_customer_keys:
        raise MissingCustomerMappingsError(missing_customer_keys)

    sales_by_po: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for row in prepared_rows:
        existing = sales_by_po.get(row["po_number"])
        if existing is not None:
            _validate_source_group(row["po_number"], existing, row)
            continue
        sales_by_po[row["po_number"]] = row

    workbook = Workbook()
    sales_sheet = workbook.active
    sales_sheet.title = "销售合同"
    product_sheet = workbook.create_sheet("产品资料")

    sales_sheet.append(list(SALES_HEADERS))
    for excel_row, row in enumerate(sales_by_po.values(), start=2):
        customer: CustomerMappingRow = row["customer"]
        sales_sheet.append(
            [
                "",
                f"=A{excel_row}",
                "待确认",
                customer.customer_code,
                customer.customer_name,
                "",
                "宁波阿拉秀产品设计有限公司",
                "自营出口",
                "USD",
                "T/T",
                "FOB",
                row["po_number"],
                row["contract_date"],
                row["delivery_date"],
                "张颖春",
                row["destination"],
            ]
        )
        sales_sheet.cell(row=excel_row, column=1).comment = Comment(
            "请在这里手动填写畅想销售合同编号。填写完成后，将本文件上传到工具第二步。",
            "Codex",
        )
        sales_sheet.cell(row=excel_row, column=12).number_format = "@"
        sales_sheet.cell(row=excel_row, column=13).number_format = "yyyy-mm-dd"
        sales_sheet.cell(row=excel_row, column=14).number_format = "yyyy-mm-dd"

    product_sheet.append([*STAGE_PRODUCT_HEADERS, SOURCE_TARGET_HEADER])
    for excel_row, row in enumerate(prepared_rows, start=2):
        product_sheet.append(
            [
                f'=IFERROR(XLOOKUP(D{excel_row},\'销售合同\'!L:L,\'销售合同\'!A:A,""),"")',
                row["product_number"],
                _excel_number(row["quantity"]),
                row["po_number"],
                row["source_target"],
            ]
        )
        product_sheet.cell(row=excel_row, column=2).number_format = "@"
        product_sheet.cell(row=excel_row, column=4).number_format = "@"
        product_sheet.cell(row=excel_row, column=5).number_format = "@"

    _style_table_sheet(
        sales_sheet,
        (15, 15, 12, 14, 16, 16, 28, 14, 12, 12, 12, 16, 14, 14, 14, 12),
        editable_column=1,
    )
    _style_table_sheet(product_sheet, (15, 20, 14, 16, 20))
    for column in ("D", "E"):
        for cell in product_sheet[column]:
            cell.fill = copy(HELPER_FILL)
        product_sheet.column_dimensions[column].hidden = True

    try:
        workbook.calculation.fullCalcOnLoad = True
        workbook.calculation.forceFullCalc = True
        workbook.calculation.calcMode = "auto"
    except Exception:
        pass

    buffer = BytesIO()
    workbook.save(buffer)
    return StageOneResult(
        workbook_bytes=buffer.getvalue(),
        output_name="畅想销售合同导入_待填写销售合同编号.xlsx",
        sales_contract_count=len(sales_by_po),
        product_row_count=len(prepared_rows),
        total_quantity=sum(float(row["quantity"]) for row in prepared_rows),
        source_format=source_format,
        source_target_rows=tuple(source_target_rows.values()),
    )


def _sheet_with_headers(workbook, sheet_name: str, headers: Iterable[str]):
    if sheet_name not in workbook.sheetnames:
        raise KeyError(f"上传文件缺少工作表“{sheet_name}”。")
    worksheet = workbook[sheet_name]
    expected = tuple(headers)
    actual = tuple(clean_text(worksheet.cell(row=1, column=index).value) for index in range(1, len(expected) + 1))
    if actual != expected:
        raise KeyError(f"工作表“{sheet_name}”表头不正确，请上传第一步生成的原文件。")
    return worksheet


def build_final_workbook(
    stage_path: Path,
    target_rows: Iterable[dict[str, Any]],
) -> FinalWorkbookResult:
    workbook = load_workbook(stage_path, data_only=False)
    sales_sheet = _sheet_with_headers(workbook, "销售合同", SALES_HEADERS)
    product_sheet = _sheet_with_headers(workbook, "产品资料", STAGE_PRODUCT_HEADERS)

    contract_by_customer_po: dict[str, str] = {}
    customer_po_by_contract: dict[str, str] = {}
    missing_contract_rows: list[int] = []
    for row_number in range(2, sales_sheet.max_row + 1):
        customer_po = normalize_identifier(sales_sheet.cell(row=row_number, column=12).value)
        if not customer_po:
            if any(clean_text(sales_sheet.cell(row=row_number, column=column).value) for column in range(1, 17)):
                raise ValueError(f"销售合同工作表第 {row_number} 行缺少客户合同编号。")
            continue
        sales_contract = normalize_identifier(sales_sheet.cell(row=row_number, column=1).value)
        if not sales_contract or sales_contract.startswith("="):
            missing_contract_rows.append(row_number)
            continue
        previous_contract = contract_by_customer_po.get(customer_po)
        if previous_contract and previous_contract != sales_contract:
            raise ValueError(f"客户合同 {customer_po} 填写了多个不同销售合同编号。")
        previous_po = customer_po_by_contract.get(sales_contract)
        if previous_po and previous_po != customer_po:
            raise ValueError(
                f"销售合同编号 {sales_contract} 同时用于客户合同 {previous_po} 和 {customer_po}。"
            )
        contract_by_customer_po[customer_po] = sales_contract
        customer_po_by_contract[sales_contract] = customer_po

    if missing_contract_rows:
        preview = "、".join(str(value) for value in missing_contract_rows[:20])
        suffix = "" if len(missing_contract_rows) <= 20 else f" 等 {len(missing_contract_rows)} 行"
        raise ValueError(f"销售合同编号尚未填写完整，缺少行：{preview}{suffix}。")
    if not contract_by_customer_po:
        raise ValueError("没有读取到已填写的销售合同编号。")

    target_lookup = _target_lookup(target_rows)
    source_target_column = (
        5 if clean_text(product_sheet.cell(row=1, column=5).value) == SOURCE_TARGET_HEADER else None
    )
    product_rows: list[dict[str, Any]] = []
    missing: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for row_number in range(2, product_sheet.max_row + 1):
        product_number = normalize_identifier(product_sheet.cell(row=row_number, column=2).value)
        quantity_value = product_sheet.cell(row=row_number, column=3).value
        customer_po = normalize_identifier(product_sheet.cell(row=row_number, column=4).value)
        source_target = (
            normalize_identifier(product_sheet.cell(row=row_number, column=source_target_column).value)
            if source_target_column is not None
            else ""
        )
        if not product_number and not customer_po and not source_target and clean_text(quantity_value) == "":
            continue
        if not product_number:
            raise ValueError(f"产品资料工作表第 {row_number} 行缺少产品编号。")
        if not customer_po:
            raise ValueError(f"产品资料工作表第 {row_number} 行缺少客户合同辅助列。")
        sales_contract = contract_by_customer_po.get(customer_po)
        if not sales_contract:
            raise ValueError(f"产品资料第 {row_number} 行客户合同 {customer_po} 没有对应销售合同编号。")
        quantity = _number(quantity_value, label=f"产品资料第 {row_number} 行合同数量")
        target = source_target or target_lookup.get(product_number, "")
        if not target:
            record = missing.setdefault(
                product_number,
                {"row_count": 0, "customer_contracts": set(), "total_quantity": 0.0},
            )
            record["row_count"] += 1
            record["customer_contracts"].add(customer_po)
            record["total_quantity"] += quantity
        product_rows.append(
            {
                "row_number": row_number,
                "sales_contract": sales_contract,
                "product_number": product_number,
                "target": target,
                "quantity": quantity,
            }
        )

    for row_number in range(2, sales_sheet.max_row + 1):
        customer_po = normalize_identifier(sales_sheet.cell(row=row_number, column=12).value)
        if not customer_po:
            continue
        sales_contract = contract_by_customer_po[customer_po]
        sales_sheet.cell(row=row_number, column=1, value=sales_contract).number_format = "@"
        sales_sheet.cell(row=row_number, column=2, value=sales_contract).number_format = "@"
        for column in (13, 14):
            cell = sales_sheet.cell(row=row_number, column=column)
            if cell.value not in {None, ""}:
                cell.value = _date_value(cell.value, label=f"销售合同第 {row_number} 行日期").isoformat()
                cell.number_format = "@"

    for row in product_rows:
        row_number = int(row["row_number"])
        product_number = str(row["product_number"])
        target = str(row["target"])
        output_product_number = f"{product_number}（{target}）" if target else product_number
        product_sheet.cell(row=row_number, column=1, value=row["sales_contract"]).number_format = "@"
        product_sheet.cell(
            row=row_number,
            column=2,
            value=output_product_number,
        ).number_format = "@"
        product_sheet.cell(row=row_number, column=3, value=_excel_number(float(row["quantity"])))

    if product_sheet.max_column > len(FINAL_PRODUCT_HEADERS):
        product_sheet.delete_cols(
            len(FINAL_PRODUCT_HEADERS) + 1,
            product_sheet.max_column - len(FINAL_PRODUCT_HEADERS),
        )
    product_sheet.auto_filter.ref = f"A1:C{product_sheet.max_row}"
    for index, header in enumerate(FINAL_PRODUCT_HEADERS, start=1):
        product_sheet.cell(row=1, column=index, value=header)

    for sheet in (sales_sheet, product_sheet):
        for row in sheet.iter_rows():
            for cell in row:
                cell.protection = Protection(locked=True)

    buffer = BytesIO()
    workbook.save(buffer)
    return FinalWorkbookResult(
        workbook_bytes=buffer.getvalue(),
        output_name="畅想销售合同导入_最终结果.xlsx",
        sales_contract_count=len(contract_by_customer_po),
        product_row_count=len(product_rows),
        total_quantity=sum(float(row["quantity"]) for row in product_rows),
        unmatched_target_keys=tuple(missing),
        unmatched_target_row_count=sum(int(value["row_count"]) for value in missing.values()),
    )


def _header_alias_positions(worksheet, aliases: dict[str, tuple[str, ...]]) -> tuple[int, dict[str, int]]:
    for row_number in range(1, min(worksheet.max_row, 20) + 1):
        values = {
            clean_text(worksheet.cell(row=row_number, column=column).value).casefold(): column
            for column in range(1, worksheet.max_column + 1)
            if clean_text(worksheet.cell(row=row_number, column=column).value)
        }
        positions: dict[str, int] = {}
        for canonical, options in aliases.items():
            for option in options:
                position = values.get(option.casefold())
                if position is not None:
                    positions[canonical] = position
                    break
        if len(positions) == len(aliases):
            return row_number, positions
    raise KeyError(f"维护表缺少必要列：{'、'.join(aliases)}")


def _mapping_upload(
    path: Path,
    aliases: dict[str, tuple[str, ...]],
    key_header: str,
    value_headers: tuple[str, ...],
    *,
    key_normalizer,
    identity_normalizer=None,
) -> MappingUploadResult:
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        worksheet = workbook.active
        worksheet.reset_dimensions()
        worksheet.calculate_dimension(force=True)
        positions: dict[str, int] | None = None
        unique: OrderedDict[str, dict[str, str]] = OrderedDict()
        row_numbers: dict[str, int] = {}
        duplicate_count = 0
        skipped_count = 0
        conflicts: list[str] = []
        invalid_rows: list[str] = []
        for row_number, values in enumerate(worksheet.iter_rows(values_only=True), start=1):
            if positions is None:
                current = {
                    clean_text(value).casefold(): index
                    for index, value in enumerate(values)
                    if clean_text(value)
                }
                candidate: dict[str, int] = {}
                for canonical, options in aliases.items():
                    for option in options:
                        position = current.get(option.casefold())
                        if position is not None:
                            candidate[canonical] = position
                            break
                if len(candidate) == len(aliases):
                    positions = candidate
                    continue
                if row_number >= 20:
                    break
                continue
            raw = {
                header: values[column] if column < len(values) else None
                for header, column in positions.items()
            }
            if not any(clean_text(value) for value in raw.values()):
                skipped_count += 1
                continue
            key = key_normalizer(raw.get(key_header))
            identity = (identity_normalizer or key_normalizer)(key)
            values = {header: normalize_identifier(raw.get(header)) for header in value_headers}
            if not key:
                invalid_rows.append(f"第 {row_number} 行缺少 {key_header}")
                continue
            missing_values = [header for header, value in values.items() if not value]
            if missing_values:
                invalid_rows.append(f"第 {row_number} 行 {key} 缺少 {'、'.join(missing_values)}")
                continue
            canonical = {key_header: key, **values}
            previous = unique.get(identity)
            if previous is None:
                unique[identity] = canonical
                row_numbers[identity] = row_number
                continue
            duplicate_count += 1
            if previous != canonical:
                old_text = " / ".join(previous[header] for header in value_headers)
                new_text = " / ".join(canonical[header] for header in value_headers)
                conflicts.append(
                    f"{key_header} {key} 在第 {row_numbers[identity]}、{row_number} 行不一致：{old_text} → {new_text}"
                )

        if positions is None:
            raise KeyError(f"维护表缺少必要列：{'、'.join(aliases)}")
        return MappingUploadResult(
            rows=tuple(unique.values()),
            imported_count=len(unique),
            duplicate_count=duplicate_count,
            skipped_count=skipped_count,
            conflicts=tuple(conflicts),
            invalid_rows=tuple(invalid_rows),
        )
    finally:
        workbook.close()


def read_customer_mapping_upload(path: Path) -> MappingUploadResult:
    return _mapping_upload(
        path,
        CUSTOMER_HEADER_ALIASES,
        "客户名称",
        ("客户编码",),
        key_normalizer=clean_text,
        identity_normalizer=normalize_customer_key,
    )


def read_target_mapping_upload(path: Path) -> MappingUploadResult:
    return _mapping_upload(
        path,
        TARGET_HEADER_ALIASES,
        "KMART_KEYCODE",
        ("TARGET_KEYCODE",),
        key_normalizer=normalize_identifier,
    )


def build_mapping_workbook_bytes(
    headers: tuple[str, ...],
    rows: Iterable[dict[str, Any]],
    *,
    sheet_name: str,
) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = sheet_name
    worksheet.append(list(headers))
    for row in rows:
        worksheet.append([normalize_identifier(row.get(header)) for header in headers])
    widths = [22 if header in {"客户名称", "KMART_KEYCODE", "TARGET_KEYCODE"} else 18 for header in headers]
    _style_table_sheet(worksheet, widths)
    for row in worksheet.iter_rows(min_row=2):
        for cell in row:
            cell.number_format = "@"
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
