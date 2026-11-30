#!/usr/bin/env python3
"""Convert a BOM workbook into the import template workbook."""

from __future__ import annotations

import argparse
import re
import shutil
from decimal import Decimal, InvalidOperation, ROUND_UP
from pathlib import Path
from typing import Any

from openpyxl import load_workbook


TEMPLATE_SHEET_NAME = "sheet1（名称勿改）"
OUTPUT_COLUMNS = 14
DEFAULT_TEMPLATE_PATTERNS = ("数据模板_引入copy_*.xlsx", "数据模板_引入*.xlsx")
PORTAL_BASE_DIR = Path(__file__).resolve().parents[2]
DEFAULT_TEMPLATE_FILENAME = "金蝶BOM导入模板.xlsx"
BUNDLED_TEMPLATE_PATH = PORTAL_BASE_DIR / "tool_library" / "scripts" / DEFAULT_TEMPLATE_FILENAME
MATERIAL_QUANTITY_QUANTUM = Decimal("0.001")

SOURCE_HEADER_ALIASES = {
    "物料编码": ("物料编码", "编码"),
    "物料名称": ("物料名称", "名称"),
    "规格型号": ("规格型号", "规格"),
    "物料描述": ("物料描述", "描述"),
    "单位": ("单位",),
    "材料用量": ("材料用量", "用量"),
    "损耗率": ("损耗率", "损耗率(%)"),
}

UNIT_ALIASES = {
    "m": "m",
    "米": "米",
    "pcs": "pcs",
    "个": "个",
    "件": "件",
    "kg": "kg",
    "公斤": "公斤",
    "g": "g",
    "卷": "卷",
    "套": "套",
    "箱": "箱",
}


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.replace("\u3000", " ").replace("\t", " ").strip()
    return str(value).strip()


def excel_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return clean_text(value)


def numeric_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if isinstance(value, float) and value.is_integer() else value

    text = clean_text(value).replace(",", "")
    if not text:
        return None

    try:
        number = float(text)
    except ValueError:
        return text

    return int(number) if number.is_integer() else number


def round_up_material_quantity(value: Any) -> Any:
    """Match Excel ROUNDUP(value, 3) for numeric BOM material quantities."""
    number = numeric_value(value)
    if number is None or isinstance(number, str):
        return number

    try:
        decimal_value = Decimal(str(number))
    except (InvalidOperation, ValueError):
        return number

    if not decimal_value.is_finite():
        return number

    rounded = decimal_value.quantize(MATERIAL_QUANTITY_QUANTUM, rounding=ROUND_UP)
    if rounded == rounded.to_integral_value():
        return int(rounded)
    return float(rounded)


def normalize_label(value: Any) -> str:
    return clean_text(value).replace("（", "(").replace("）", ")")


def normalize_unit(value: Any) -> str:
    unit = clean_text(value)
    if not unit:
        return ""

    lowered = unit.lower()
    if lowered in UNIT_ALIASES:
        return UNIT_ALIASES[lowered]
    if unit in UNIT_ALIASES:
        return UNIT_ALIASES[unit]
    return unit


def build_material_remark(specification: Any, description: Any) -> str:
    parts = []
    spec = clean_text(specification)
    desc = clean_text(description)
    if spec:
        parts.append(f"规格型号: {spec}")
    if desc:
        parts.append(f"物料描述: {desc}")
    return "；".join(parts)


def find_default_template_path() -> Path | None:
    if BUNDLED_TEMPLATE_PATH.exists():
        return BUNDLED_TEMPLATE_PATH

    downloads_dir = Path.home() / "Downloads"
    if not downloads_dir.exists():
        return None

    candidates: list[Path] = []
    seen: set[Path] = set()
    for pattern in DEFAULT_TEMPLATE_PATTERNS:
        for path in downloads_dir.glob(pattern):
            if path.is_file() and path not in seen:
                candidates.append(path)
                seen.add(path)

    if not candidates:
        return None

    return max(candidates, key=lambda path: (path.stat().st_mtime, path.name))


def choose_source_path() -> Path | None:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        raise RuntimeError("当前环境无法打开文件选择框，请直接传入 source 文件路径。") from exc

    root = tk.Tk()
    root.withdraw()
    root.update()

    try:
        selected = filedialog.askopenfilename(
            title="选择 BOM 文件",
            initialdir=str(Path.home() / "Desktop"),
            filetypes=[("Excel 文件", "*.xlsx *.xls"), ("所有文件", "*.*")],
        )
    finally:
        root.destroy()

    if not selected:
        return None

    return Path(selected)


def locate_source_headers(header_row: list[Any]) -> dict[str, int]:
    normalized_headers = {}
    for index, value in enumerate(header_row):
        label = normalize_label(value)
        if label:
            normalized_headers[label] = index

    header_indexes = {}
    missing_required = []

    for field, aliases in SOURCE_HEADER_ALIASES.items():
        found_index = None
        for alias in aliases:
            candidate = normalize_label(alias)
            if candidate in normalized_headers:
                found_index = normalized_headers[candidate]
                break

        if found_index is None:
            if field in {"物料编码", "单位", "材料用量"}:
                missing_required.append(field)
            continue

        header_indexes[field] = found_index

    if missing_required:
        joined = "、".join(missing_required)
        raise ValueError(f"源表缺少必要列: {joined}")

    return header_indexes


def read_source_bom(source_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    workbook = load_workbook(source_path, data_only=True)
    worksheet = workbook.active

    metadata: dict[str, Any] = {}
    header_row_index = None
    header_indexes: dict[str, int] = {}

    for row_index, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
        row_values = list(row)
        first_cell = clean_text(row_values[0] if row_values else None)
        if not first_cell:
            continue

        if first_cell == "物料编码":
            header_row_index = row_index
            header_indexes = locate_source_headers(row_values)
            break

        metadata[first_cell] = row_values[1] if len(row_values) > 1 else None

    if header_row_index is None:
        raise ValueError("没有找到物料明细表头，请确认源文件包含“物料编码”这一列。")

    materials = []
    for row in worksheet.iter_rows(min_row=header_row_index + 1, values_only=True):
        row_values = list(row)
        item = {
            field: row_values[index] if index < len(row_values) else None
            for field, index in header_indexes.items()
        }

        if not any(clean_text(value) for value in item.values()):
            continue

        materials.append(item)

    if not materials:
        raise ValueError("没有读到任何物料明细。")

    return metadata, materials


def looks_like_product_code(value: Any) -> bool:
    text = clean_text(value)
    if not text or " " in text:
        return False
    if re.search(r"[\u4e00-\u9fff]", text):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._/-]{6,}", text))


def resolve_product_identity(metadata: dict[str, Any]) -> tuple[str, str]:
    customer_value = metadata.get("客户信息")
    product_code_value = metadata.get("产品编号")
    product_desc_value = metadata.get("产品描述")

    product_code = excel_string(product_code_value)
    product_name = clean_text(product_desc_value)
    fallback_name = clean_text(product_code_value)

    if looks_like_product_code(customer_value) and re.search(r"[\u4e00-\u9fff]", fallback_name):
        product_code = excel_string(customer_value)
        if not product_name:
            product_name = fallback_name

    if not product_name:
        product_name = fallback_name or clean_text(customer_value)

    return product_code, product_name


def build_output_rows(
    metadata: dict[str, Any],
    materials: list[dict[str, Any]],
    product_unit: str,
    bom_group: str,
    warehouse: str,
    dosage_denominator: float,
    default_scrap: float,
) -> list[list[Any]]:
    product_code, product_name = resolve_product_identity(metadata)

    if not product_code:
        raise ValueError("源表缺少“产品编号”。")

    rows = []
    for material in materials:
        material_code = excel_string(material.get("物料编码"))
        material_unit = normalize_unit(material.get("单位"))
        material_qty = round_up_material_quantity(material.get("材料用量"))
        material_scrap = numeric_value(material.get("损耗率"))

        if not material_code:
            continue
        if material_qty is None:
            raise ValueError(f"物料 {material_code} 缺少“材料用量”。")

        rows.append(
            [
                product_code,
                bom_group,
                product_code,
                product_name,
                normalize_unit(product_unit),
                "",
                material_code,
                "",
                material_unit,
                dosage_denominator,
                material_qty,
                default_scrap if material_scrap is None else material_scrap,
                warehouse,
                "",
            ]
        )

    if not rows:
        raise ValueError("转换后没有可写入模板的物料行。")

    return rows


def clear_output_area(worksheet) -> None:
    if worksheet.max_row < 4:
        return

    for row in worksheet.iter_rows(min_row=4, max_row=worksheet.max_row, max_col=OUTPUT_COLUMNS):
        for cell in row:
            cell.value = None


def write_template(output_path: Path, template_path: Path, rows: list[list[Any]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # The verified web runner deliberately stages bundled resources as
    # read-only.  Copy only the template bytes so the generated workbook keeps
    # the output directory's writable mode instead of inheriting 0400.
    shutil.copyfile(template_path, output_path)

    workbook = load_workbook(output_path)
    if TEMPLATE_SHEET_NAME not in workbook.sheetnames:
        raise ValueError(f"模板里没有找到工作表: {TEMPLATE_SHEET_NAME}")

    worksheet = workbook[TEMPLATE_SHEET_NAME]
    clear_output_area(worksheet)

    for row_index, values in enumerate(rows, start=4):
        for col_index, value in enumerate(values, start=1):
            cell = worksheet.cell(row=row_index, column=col_index, value=value)
            if col_index == 11 and value is not None:
                cell.number_format = "0.000"

    workbook.save(output_path)


def sanitize_filename_part(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return ""
    text = text.replace("/", "_").replace("\\", "_").replace(":", "_")
    text = text.replace("*", "_").replace("?", "_").replace('"', "_")
    text = text.replace("<", "_").replace(">", "_").replace("|", "_")
    text = re.sub(r"\s+", " ", text).strip(" ._")
    return text


def build_output_filename(metadata: dict[str, Any]) -> str:
    resolved_code, resolved_name = resolve_product_identity(metadata)
    product_code = sanitize_filename_part(resolved_code)
    product_name = sanitize_filename_part(resolved_name) or product_code

    if not product_code:
        raise ValueError("源表缺少“产品编号”。")

    return f"{product_code}_{product_name}_导入模板.xlsx"


def default_output_path(source_path: Path, metadata: dict[str, Any]) -> Path:
    return source_path.with_name(build_output_filename(metadata))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把 BOM 物料清单转换为导入模板。")
    parser.add_argument(
        "source",
        nargs="?",
        type=Path,
        help="源 BOM 文件路径；不传时会弹出文件选择框",
    )
    parser.add_argument(
        "-t",
        "--template",
        type=Path,
        help="导入模板路径，默认优先使用项目内置模板，其次匹配 ~/Downloads 最新的“数据模板_引入*.xlsx”",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="输出文件路径，默认在源文件同目录生成“*_导入模板.xlsx”",
    )
    parser.add_argument("--product-unit", default="个", help="成品单位，默认“个”")
    parser.add_argument("--bom-group", default="", help="BOM 分类，默认留空")
    parser.add_argument("--warehouse", default="原辅料仓", help="发料仓库，默认“原辅料仓”")
    parser.add_argument(
        "--dosage-denominator",
        type=float,
        default=1,
        help="产品产量，默认 1",
    )
    parser.add_argument(
        "--default-scrap",
        type=float,
        default=0,
        help="源表损耗率为空时使用的默认值，默认 0",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    source_candidate = args.source.expanduser().resolve() if args.source else choose_source_path()
    if source_candidate is None:
        raise SystemExit("未选择源 BOM 文件，已取消。")
    source_path = source_candidate
    template_candidate = args.template.expanduser().resolve() if args.template else find_default_template_path()
    if template_candidate is None:
        raise FileNotFoundError("没有找到内置模板或 Downloads 模板，请通过 --template 指定“数据模板_引入*.xlsx”文件。")
    template_path = template_candidate
    if not source_path.exists():
        raise FileNotFoundError(f"源文件不存在: {source_path}")
    if not template_path.exists():
        raise FileNotFoundError(f"模板文件不存在: {template_path}")

    metadata, materials = read_source_bom(source_path)
    if args.output:
        requested_output = args.output.expanduser().resolve()
        output_path = requested_output.with_name(build_output_filename(metadata))
    else:
        output_path = default_output_path(source_path, metadata).expanduser().resolve()
    rows = build_output_rows(
        metadata=metadata,
        materials=materials,
        product_unit=args.product_unit,
        bom_group=args.bom_group,
        warehouse=args.warehouse,
        dosage_denominator=args.dosage_denominator,
        default_scrap=args.default_scrap,
    )
    write_template(output_path=output_path, template_path=template_path, rows=rows)
    resolved_code, resolved_name = resolve_product_identity(metadata)

    print(f"已生成: {output_path}")
    print(f"产品编号: {resolved_code}")
    print(f"产品名称: {resolved_name}")
    print(f"物料行数: {len(rows)}")


if __name__ == "__main__":
    main()
