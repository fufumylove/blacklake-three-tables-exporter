from __future__ import annotations

import re
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side


OUTPUT_HEADERS = [
    "Booking Number",
    "进仓编号",
    "TLP#",
    "Kmart Discharge Port",
    "Kmart CONs",
    "PO Number",
    "Style number / Keycode",
    "Booked Quantity",
    "Booked Outter Package",
    "Booked Gross Weight",
    "Booked Volume",
    "工厂名称",
    "中文品名",
    "DC DueDate",
]

SUPPLIER_MAP_HEADERS = [
    "供应商全称",
    "供应商简称",
]

DATE_PATTERN = re.compile(r"(\d{1,2})\.(\d{1,2})号")
CENTER_ALIGNMENT = Alignment(horizontal="center", vertical="center")
DEFAULT_FONT = Font(name="微软雅黑", size=10)
HEADER_FONT = Font(name="微软雅黑", size=10, bold=True)
HEADER_FILL = PatternFill(fill_type="solid", fgColor="FF92D050")
THIN_SIDE = Side(style="thin", color="FF000000")
HEADER_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE)
DATA_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)


@dataclass
class PurchaseInboundContext:
    combined_df: pd.DataFrame
    booking_date: date
    booking_code: str
    supplier_rows: list[dict[str, str]]
    missing_suppliers: list[str]


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    try:
        if bool(pd.isna(value)):
            return ""
    except Exception:
        pass
    if isinstance(value, str):
        text = value.strip()
    else:
        text = str(value).strip()
    if text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def is_blank(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value)) or clean_text(value) == ""
    except Exception:
        return clean_text(value) == ""


def excel_scalar(value: Any) -> Any:
    if is_blank(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, datetime):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def normalize_identifier(value: Any) -> Any:
    value = excel_scalar(value)
    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    text = clean_text(value)
    if not text:
        return None
    if re.fullmatch(r"\d+\.0", text):
        return int(float(text))
    if re.fullmatch(r"\d+", text):
        return int(text)
    return text


def parse_source_date(filename: str, year: int) -> date:
    match = DATE_PATTERN.search(filename)
    if not match:
        raise ValueError(f"文件名里没有识别到“4.14号”这种日期：{filename}")
    return date(year, int(match.group(1)), int(match.group(2)))


def _read_first_cons_year(paths: list[Path]) -> int:
    for path in paths:
        df = pd.read_excel(path)
        if "Cons Date" not in df.columns:
            continue
        values = pd.to_datetime(df["Cons Date"], errors="coerce").dropna()
        if not values.empty:
            return int(values.iloc[0].year)
    return datetime.now().year


def booking_date_from_paths(kmart_path: Path, target_path: Path) -> date:
    year = _read_first_cons_year([kmart_path, target_path])
    kmart_date = parse_source_date(kmart_path.name, year)
    target_date = parse_source_date(target_path.name, year)
    if kmart_date != target_date:
        raise ValueError(
            f"Kmart 和 Target 文件名日期不一致：{kmart_date:%m.%d} vs {target_date:%m.%d}"
        )
    return kmart_date + timedelta(days=7)


def booking_code_from_paths(kmart_path: Path, target_path: Path) -> str:
    return booking_date_from_paths(kmart_path, target_path).strftime("%m%d")


def default_output_name(booking_code: str) -> str:
    return f"进仓数据（{booking_code}）.xlsx"


def _booking_column(df: pd.DataFrame) -> str:
    if "Booking Number" in df.columns:
        return "Booking Number"
    if "PoNo." not in df.columns or "出运方式" not in df.columns:
        raise KeyError("源文件缺少 Booking Number 对应列。")
    start = list(df.columns).index("出运方式")
    end = list(df.columns).index("PoNo.")
    for column in list(df.columns)[start + 1 : end]:
        if df[column].notna().any():
            return str(column)
    raise KeyError("没有找到 Booking Number 对应列。")


def _style_or_keycode_column(df: pd.DataFrame, *, prefer_original_keycode: bool = False) -> str:
    if "Keycode" not in df.columns or "中文品名" not in df.columns:
        raise KeyError("源文件缺少 Keycode / 中文品名 列。")
    if prefer_original_keycode:
        return "Keycode"
    start = list(df.columns).index("Keycode")
    end = list(df.columns).index("中文品名")
    for column in list(df.columns)[start + 1 : end]:
        if df[column].notna().any():
            return str(column)
    return "Keycode"


def _read_total_file(path: Path, *, prefer_original_keycode: bool = False) -> pd.DataFrame:
    df = pd.read_excel(path)
    required = [
        "供应商",
        "PoNo.",
        "Keycode",
        "中文品名",
        "Cons Date",
        "DC DueDate",
        "Port of Destination",
        "Order QTY",
        "箱数",
        "毛重",
        "体积",
    ]
    missing = [column for column in required if column not in df.columns]
    if missing:
        raise KeyError(f"{path.name} 缺少必要列：{'、'.join(missing)}")

    booking_col = _booking_column(df)
    style_col = _style_or_keycode_column(df, prefer_original_keycode=prefer_original_keycode)
    df = df.copy()
    df["_booking_number"] = df[booking_col]
    df["_style_or_keycode"] = df[style_col]
    df = df[
        ~(
            df["供应商"].isna()
            & df["_booking_number"].isna()
            & df["PoNo."].isna()
            & df["Keycode"].isna()
            & df["中文品名"].isna()
        )
    ].copy()
    return df


def load_supplier_map_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []

    df = pd.read_excel(path)
    rename_map = {}
    for column in df.columns:
        label = clean_text(column)
        if label == "供应商":
            rename_map[column] = "供应商全称"
    if rename_map:
        df = df.rename(columns=rename_map)

    for column in SUPPLIER_MAP_HEADERS:
        if column not in df.columns:
            df[column] = ""

    rows: list[dict[str, str]] = []
    seen_names: set[str] = set()
    for record in df[SUPPLIER_MAP_HEADERS].to_dict("records"):
        supplier_name = clean_text(record.get("供应商全称", ""))
        supplier_short = clean_text(record.get("供应商简称", ""))
        if not supplier_name:
            continue
        if supplier_name in seen_names:
            continue
        seen_names.add(supplier_name)
        rows.append(
            {
                "供应商全称": supplier_name,
                "供应商简称": supplier_short,
            }
        )

    rows.sort(key=lambda item: item["供应商全称"])
    return rows


def save_supplier_map_rows(path: Path, rows: list[dict[str, str]]) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "供应商简称维护"

    for column_index, header in enumerate(SUPPLIER_MAP_HEADERS, start=1):
        cell = worksheet.cell(row=1, column=column_index, value=header)
        cell.font = Font(bold=True)
        cell.alignment = CENTER_ALIGNMENT

    unique_rows: dict[str, dict[str, str]] = {}
    for row in rows:
        supplier_name = clean_text(row.get("供应商全称", ""))
        if not supplier_name:
            continue
        unique_rows[supplier_name] = {
            "供应商全称": supplier_name,
            "供应商简称": clean_text(row.get("供应商简称", "")),
        }

    ordered_rows = [unique_rows[key] for key in sorted(unique_rows.keys())]
    for row_index, row in enumerate(ordered_rows, start=2):
        for column_index, header in enumerate(SUPPLIER_MAP_HEADERS, start=1):
            cell = worksheet.cell(row=row_index, column=column_index, value=row.get(header, ""))
            cell.alignment = CENTER_ALIGNMENT

    worksheet.column_dimensions["A"].width = 34
    worksheet.column_dimensions["B"].width = 18
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)


def supplier_map_stats(rows: list[dict[str, str]]) -> dict[str, int]:
    pending = sum(1 for row in rows if not clean_text(row.get("供应商简称", "")))
    return {
        "total": len(rows),
        "completed": len(rows) - pending,
        "pending": pending,
    }


def supplier_short_conflicts(rows: list[dict[str, str]]) -> list[tuple[str, list[str]]]:
    short_to_names: dict[str, set[str]] = {}
    for row in rows:
        supplier_name = clean_text(row.get("供应商全称", ""))
        supplier_short = clean_text(row.get("供应商简称", "")).upper()
        if not supplier_short or not supplier_name:
            continue

        name_set = short_to_names.setdefault(supplier_short, set())
        name_set.add(supplier_name)

    return [
        (short, sorted(names))
        for short, names in short_to_names.items()
        if len(names) > 1
    ]


def preview_inbound_no(booking_code: str, supplier_short: str) -> str:
    short = clean_text(supplier_short)
    if not short:
        return ""
    return f"ALX{booking_code}{short}01"


def prepare_purchase_inbound_context(
    kmart_path: Path,
    target_path: Path,
    supplier_rows: list[dict[str, str]],
) -> PurchaseInboundContext:
    kmart_df = _read_total_file(kmart_path)
    # Target 源表保留原始 Keycode 列，不能落到 Kmart 风格的短款号列。
    target_df = _read_total_file(target_path, prefer_original_keycode=True)
    combined_df = pd.concat([kmart_df, target_df], ignore_index=True)
    booking_date = booking_date_from_paths(kmart_path, target_path)
    booking_code = booking_date.strftime("%m%d")

    merged_map: dict[str, dict[str, str]] = {
        clean_text(row.get("供应商全称", "")): {
            "供应商全称": clean_text(row.get("供应商全称", "")),
            "供应商简称": clean_text(row.get("供应商简称", "")),
        }
        for row in supplier_rows
        if clean_text(row.get("供应商全称", ""))
    }

    uploaded_suppliers = sorted({clean_text(value) for value in combined_df["供应商"].tolist() if clean_text(value)})

    for supplier_name in uploaded_suppliers:
        merged_map.setdefault(
            supplier_name,
            {
                "供应商全称": supplier_name,
                "供应商简称": "",
            },
        )

    final_rows = [merged_map[key] for key in sorted(merged_map.keys())]
    missing_suppliers = [
        supplier_name
        for supplier_name in uploaded_suppliers
        if not clean_text(merged_map[supplier_name].get("供应商简称", ""))
    ]

    return PurchaseInboundContext(
        combined_df=combined_df,
        booking_date=booking_date,
        booking_code=booking_code,
        supplier_rows=final_rows,
        missing_suppliers=missing_suppliers,
    )


def _build_output_dataframe(context: PurchaseInboundContext) -> pd.DataFrame:
    supplier_lookup = {
        row["供应商全称"]: {
            "short": clean_text(row.get("供应商简称", "")),
        }
        for row in context.supplier_rows
    }

    output_rows: list[dict[str, Any]] = []
    for _, row in context.combined_df.iterrows():
        supplier_name = clean_text(row.get("供应商"))
        supplier_meta = supplier_lookup.get(supplier_name, {})
        supplier_short = clean_text(supplier_meta.get("short", ""))

        output_rows.append(
            {
                "Booking Number": normalize_identifier(row.get("_booking_number")),
                "进仓编号": preview_inbound_no(context.booking_code, supplier_short),
                "TLP#": "",
                "Kmart Discharge Port": excel_scalar(row.get("Port of Destination")),
                "Kmart CONs": excel_scalar(row.get("Cons Date")),
                "PO Number": normalize_identifier(row.get("PoNo.")),
                "Style number / Keycode": normalize_identifier(row.get("_style_or_keycode")),
                "Booked Quantity": excel_scalar(row.get("Order QTY")),
                "Booked Outter Package": excel_scalar(row.get("箱数")),
                "Booked Gross Weight": excel_scalar(row.get("毛重")),
                "Booked Volume": excel_scalar(row.get("体积")),
                "工厂名称": supplier_name,
                "中文品名": excel_scalar(row.get("中文品名")),
                "DC DueDate": excel_scalar(row.get("DC DueDate")),
            }
        )

    return pd.DataFrame(output_rows, columns=OUTPUT_HEADERS)


def build_purchase_inbound_workbook_bytes(
    context: PurchaseInboundContext,
    template_path: Path | None = None,
) -> bytes:
    output_df = _build_output_dataframe(context)
    data_row_styles: dict[int, dict[str, Any]] = {}
    if template_path and template_path.exists():
        workbook = load_workbook(template_path)
        worksheet = workbook.active
        if worksheet.max_row >= 2:
            for column_index in range(1, len(OUTPUT_HEADERS) + 1):
                sample_cell = worksheet.cell(row=2, column=column_index)
                data_row_styles[column_index] = {
                    "font": copy(sample_cell.font),
                    "fill": copy(sample_cell.fill),
                    "border": copy(sample_cell.border),
                    "alignment": copy(sample_cell.alignment),
                    "protection": copy(sample_cell.protection),
                    "number_format": sample_cell.number_format,
                }
        if worksheet.max_row >= 2:
            worksheet.delete_rows(2, worksheet.max_row - 1)
    else:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Sheet1"

        widths = [18, 18, 12, 20, 18, 16, 22, 16, 20, 20, 16, 24, 30, 16]
        for column_index, header in enumerate(OUTPUT_HEADERS, start=1):
            cell = worksheet.cell(row=1, column=column_index, value=header)
            cell.font = HEADER_FONT
            cell.fill = HEADER_FILL
            cell.border = HEADER_BORDER
            cell.alignment = CENTER_ALIGNMENT
            worksheet.column_dimensions[chr(64 + column_index)].width = widths[column_index - 1]
        worksheet.row_dimensions[1].height = 42

    for column_index, header in enumerate(OUTPUT_HEADERS, start=1):
        worksheet.cell(row=1, column=column_index, value=header)

    for row_index, row in enumerate(output_df.itertuples(index=False), start=2):
        for column_index, value in enumerate(row, start=1):
            cell = worksheet.cell(row=row_index, column=column_index, value=value)
            if data_row_styles:
                style = data_row_styles.get(column_index, {})
                cell.font = copy(style.get("font", DEFAULT_FONT))
                cell.fill = copy(style.get("fill"))
                cell.border = copy(style.get("border", DATA_BORDER))
                cell.alignment = copy(style.get("alignment", CENTER_ALIGNMENT))
                cell.protection = copy(style.get("protection"))
                cell.number_format = str(style.get("number_format", "General"))
            else:
                cell.font = DEFAULT_FONT
                cell.border = DATA_BORDER
                cell.alignment = CENTER_ALIGNMENT
            if column_index in {5, 14} and value is not None:
                cell.number_format = "yyyy/m/d"

    workbook.active = workbook.index(worksheet)
    worksheet.sheet_view.topLeftCell = "A1"
    if worksheet.sheet_view.selection:
        worksheet.sheet_view.selection[0].activeCell = "A1"
        worksheet.sheet_view.selection[0].sqref = "A1"

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
