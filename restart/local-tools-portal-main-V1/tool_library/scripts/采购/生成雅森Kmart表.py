from __future__ import annotations

import argparse
import math
from copy import copy
from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SUPPLIER = "邯郸市雅森工艺品有限公司"
DEFAULT_TEMPLATE_PATH = SCRIPT_DIR.parent / "Kmart 4.14号雅森.xlsx"
TEMPLATE_COLUMN_TO_DELETE = 12
HEADER_ROW = 1
FIRST_OUTPUT_ROW = 2
FONT_NAME = "微软雅黑"
FONT_SIZE = 10
HIGHLIGHT_FILL = PatternFill(fill_type="solid", fgColor="FFFFE391")
HIGHLIGHT_COLUMNS = ("K", "S")

PORT_ORDER = {
    "BNE": 0,
    "FRE": 1,
    "MEL": 2,
    "SYD": 3,
    "AKL": 4,
}

REQUIRED_HEADERS = {
    "supplier": "供应商",
    "shipment_mode": "出运方式",
    "po_no": "PoNo.",
    "keycode": "Keycode",
    "cn_name": "中文品名",
    "en_name": "英文品名",
    "cons_date": "Cons Date",
    "due_date": "DC DueDate",
    "destination_port": "Port of Destination",
    "order_qty": "Order QTY",
    "gross_per_carton": "毛重/Unit",
    "net_per_carton": "净重/Unit",
    "carton_l": "纸箱规格（L×W×H/cm）_L",
    "carton_w": "纸箱规格（L×W×H/cm）_W",
    "carton_h": "纸箱规格（L×W×H/cm）_H",
}


@dataclass(frozen=True)
class PackRule:
    product_name: str
    units_per_pack: int
    packs_per_carton: int
    sort_rank: int
    chinese_keywords: tuple[str, ...]
    english_keywords: tuple[str, ...]
    keycode_keywords: tuple[str, ...] = ()

    @property
    def units_per_carton(self) -> int:
        return self.units_per_pack * self.packs_per_carton


PLACEMAT_RULE = PackRule(
    product_name="餐垫",
    units_per_pack=18,
    packs_per_carton=20,
    sort_rank=0,
    chinese_keywords=("餐垫",),
    english_keywords=("PLACEMAT",),
    keycode_keywords=("18A",),
)

TABLE_RUNNER_RULE = PackRule(
    product_name="桌旗",
    units_per_pack=8,
    packs_per_carton=6,
    sort_rank=1,
    chinese_keywords=("桌旗",),
    english_keywords=("TABLE RUNNER",),
    keycode_keywords=("8A",),
)

PACK_RULES = (PLACEMAT_RULE, TABLE_RUNNER_RULE)


@dataclass
class SourceRow:
    source_name: str
    source_row: int
    supplier: str
    shipment_mode: object
    npo: object
    po_no: object
    keycode: object
    cn_name: str
    en_name: str
    cons_date: object
    due_date: object
    destination_port: str
    order_qty: float
    gross_per_carton: float
    net_per_carton: float
    carton_l: float
    carton_w: float
    carton_h: float
    event_type: str
    pack_rule: PackRule


@dataclass
class RowGroup:
    po_no: object
    keycode: object
    rows: list[SourceRow]


def clean_text(value: object) -> str:
    if value is None:
        return ""
    try:
        if isinstance(value, float) and math.isnan(value):
            return ""
    except Exception:
        pass
    text = str(value).strip()
    if text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def numeric_value(value: object) -> float:
    if value is None:
        raise ValueError("缺少数字")
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    text = clean_text(value).replace(",", "")
    if not text:
        raise ValueError("缺少数字")
    return float(text)


def excel_value(value: float | object) -> float | int | object:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def header_map_for_sheet(worksheet) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for column_index in range(1, worksheet.max_column + 1):
        header = clean_text(worksheet.cell(HEADER_ROW, column_index).value)
        if header:
            mapping.setdefault(header, column_index)
    return mapping


def first_populated_column_between(worksheet, start_column: int, end_column: int) -> int | None:
    if end_column <= start_column + 1:
        return None
    for column_index in range(start_column + 1, end_column):
        for row_index in range(FIRST_OUTPUT_ROW, worksheet.max_row + 1):
            if clean_text(worksheet.cell(row_index, column_index).value):
                return column_index
    return None


def resolve_source_columns(worksheet) -> dict[str, int | None]:
    headers = header_map_for_sheet(worksheet)
    missing = [label for label in REQUIRED_HEADERS.values() if label not in headers]
    if missing:
        raise ValueError(f"总数据表缺少必要列：{'、'.join(missing)}")

    supplier_column = headers[REQUIRED_HEADERS["supplier"]]
    shipment_mode_column = headers[REQUIRED_HEADERS["shipment_mode"]]
    po_column = headers[REQUIRED_HEADERS["po_no"]]
    keycode_column = headers[REQUIRED_HEADERS["keycode"]]
    cn_name_column = headers[REQUIRED_HEADERS["cn_name"]]

    npo_column = first_populated_column_between(worksheet, shipment_mode_column, po_column)
    if npo_column is None:
        raise ValueError("总数据表里没有找到 NPO 对应列。")

    target_style_column = headers.get("Unnamed: 5")
    if target_style_column == cn_name_column:
        target_style_column = None

    return {
        "supplier": supplier_column,
        "shipment_mode": shipment_mode_column,
        "npo": npo_column,
        "po_no": po_column,
        "keycode": keycode_column,
        "target_style_keycode": target_style_column,
        "cn_name": cn_name_column,
        "en_name": headers[REQUIRED_HEADERS["en_name"]],
        "cons_date": headers[REQUIRED_HEADERS["cons_date"]],
        "due_date": headers[REQUIRED_HEADERS["due_date"]],
        "destination_port": headers[REQUIRED_HEADERS["destination_port"]],
        "order_qty": headers[REQUIRED_HEADERS["order_qty"]],
        "gross_per_carton": headers[REQUIRED_HEADERS["gross_per_carton"]],
        "net_per_carton": headers[REQUIRED_HEADERS["net_per_carton"]],
        "carton_l": headers[REQUIRED_HEADERS["carton_l"]],
        "carton_w": headers[REQUIRED_HEADERS["carton_w"]],
        "carton_h": headers[REQUIRED_HEADERS["carton_h"]],
        "event_type": headers.get("Event Type"),
    }


def sortable_token(value: object) -> tuple[int, float | str]:
    if value is None:
        return (2, "")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (0, float(value))
    text = clean_text(value)
    if not text:
        return (2, "")
    try:
        return (0, float(text))
    except ValueError:
        return (1, text.upper())


def detect_pack_rule(cn_name: str, en_name: str, keycode: object) -> PackRule:
    cn_text = clean_text(cn_name)
    en_text = clean_text(en_name).upper()
    key_text = clean_text(keycode).upper()

    for rule in PACK_RULES:
        if any(keyword in cn_text for keyword in rule.chinese_keywords):
            return rule
        if any(keyword in en_text for keyword in rule.english_keywords):
            return rule
        if any(keyword in key_text for keyword in rule.keycode_keywords):
            return rule

    raise ValueError(f"无法识别产品类型：{cn_text or en_text or key_text}")


def pack_text_for_quantity(quantity: float, row: SourceRow, issues: list[str]) -> str:
    exact_packs = quantity / row.pack_rule.units_per_pack
    rounded_packs = round(exact_packs)

    if not math.isclose(exact_packs, rounded_packs, rel_tol=0, abs_tol=1e-9):
        issues.append(
            f"第 {row.source_row} 行数量 {excel_value(quantity)} 不能被每包 {row.pack_rule.units_per_pack} 个整除，已按向上取整包数处理。"
        )
        total_packs = math.ceil(exact_packs)
    else:
        total_packs = int(rounded_packs)

    full_cartons, remaining_packs = divmod(total_packs, row.pack_rule.packs_per_carton)
    parts: list[str] = []
    if full_cartons:
        parts.append(f"{full_cartons}箱")
    if remaining_packs or not parts:
        parts.append(f"{remaining_packs}包")
    return "+".join(parts)


def rounded_carton_count(quantity: float, units_per_carton: int) -> int:
    return int(math.ceil(quantity / units_per_carton - 1e-12))


def capture_row_snapshot(worksheet, row_index: int, max_column: int) -> dict[str, object]:
    return {
        "height": worksheet.row_dimensions[row_index].height,
        "styles": [copy(worksheet.cell(row_index, column). _style) for column in range(1, max_column + 1)],
    }


def apply_row_snapshot(worksheet, snapshot: dict[str, object], row_index: int, max_column: int) -> None:
    worksheet.row_dimensions[row_index].height = snapshot["height"]
    for column_index in range(1, max_column + 1):
        worksheet.cell(row_index, column_index)._style = copy(snapshot["styles"][column_index - 1])
        worksheet.cell(row_index, column_index).value = None


def choose_paths_with_tkinter() -> tuple[Path, Path, Path, Path] | None:
    from tkinter import Tk, filedialog

    root = Tk()
    root.withdraw()
    root.update()

    kmart_selected = filedialog.askopenfilename(
        title="选择 Kmart 总数据表",
        initialdir=str(SCRIPT_DIR),
        filetypes=[("Excel 文件", "*.xlsx *.xlsm *.xls")],
    )
    if not kmart_selected:
        return None

    target_selected = filedialog.askopenfilename(
        title="选择 Target 总数据表",
        initialdir=str(Path(kmart_selected).parent),
        filetypes=[("Excel 文件", "*.xlsx *.xlsm *.xls")],
    )
    if not target_selected:
        return None

    kmart_source_path = Path(kmart_selected)
    target_source_path = Path(target_selected)
    template_path = DEFAULT_TEMPLATE_PATH

    default_name = default_output_name(kmart_source_path)
    output_path = filedialog.asksaveasfilename(
        title="保存生成的雅森表",
        initialdir=str(kmart_source_path.parent),
        initialfile=default_name,
        defaultextension=".xlsx",
        filetypes=[("Excel 文件", "*.xlsx")],
    )
    if not output_path:
        return None

    return kmart_source_path, target_source_path, template_path, Path(output_path)


def default_output_name(source_path: Path) -> str:
    stem = source_path.stem
    if "总数据表" in stem:
        stem = stem.replace("总数据表", "雅森生成表")
    else:
        stem = f"{stem}_雅森生成表"
    return f"{stem}.xlsx"


def ensure_output_path(source_path: Path, requested: Path | None) -> Path:
    if requested is not None:
        return requested

    base = source_path.parent / default_output_name(source_path)
    if not base.exists():
        return base

    index = 2
    while True:
        candidate = base.with_name(f"{base.stem}_{index}{base.suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def count_supplier_rows(worksheet, supplier_column: int) -> int:
    count = 0
    for row_index in range(FIRST_OUTPUT_ROW, worksheet.max_row + 1):
        supplier = clean_text(worksheet.cell(row_index, supplier_column).value)
        if supplier == DEFAULT_SUPPLIER:
            count += 1
    return count


def select_source_sheet(workbook, source_path: Path):
    candidates = []
    sheet_errors: list[str] = []

    for index, worksheet in enumerate(workbook.worksheets):
        try:
            column_index = resolve_source_columns(worksheet)
        except ValueError as exc:
            sheet_errors.append(f"「{worksheet.title}」{exc}")
            continue

        supplier_rows = count_supplier_rows(worksheet, int(column_index["supplier"]))
        candidates.append((supplier_rows, index, worksheet, column_index))

    for supplier_rows, _index, worksheet, column_index in candidates:
        if supplier_rows > 0:
            return worksheet, column_index, supplier_rows

    if candidates:
        supplier_rows, _index, worksheet, column_index = candidates[0]
        return worksheet, column_index, supplier_rows

    if sheet_errors:
        detail = "；".join(sheet_errors[:3])
        if len(sheet_errors) > 3:
            detail = f"{detail}；另有 {len(sheet_errors) - 3} 个工作表也不符合总数据表格式"
        raise ValueError(f"{source_path.name} 没有找到符合总数据表格式的工作表。{detail}")

    raise ValueError(f"{source_path.name} 没有找到可读取的工作表。")


def load_yasen_rows(source_paths: list[Path]) -> tuple[list[SourceRow], list[str]]:
    rows: list[SourceRow] = []
    issues: list[str] = []

    for source_path in source_paths:
        workbook = load_workbook(source_path, data_only=True)
        active_sheet_title = workbook.active.title
        worksheet, column_index, supplier_rows = select_source_sheet(workbook, source_path)
        if len(workbook.worksheets) > 1 and worksheet.title != active_sheet_title:
            match_summary = f"找到 {supplier_rows} 行雅森数据" if supplier_rows else "表头格式匹配但没有雅森行"
            issues.append(
                f"{source_path.name} 已自动读取工作表「{worksheet.title}」（{match_summary}），原当前工作表「{active_sheet_title}」不是本次最匹配的总数据表。"
            )

        for row_index in range(2, worksheet.max_row + 1):
            supplier = clean_text(worksheet.cell(row_index, int(column_index["supplier"])).value)
            if supplier != DEFAULT_SUPPLIER:
                continue

            primary_keycode = worksheet.cell(row_index, int(column_index["keycode"])).value
            alt_keycode = (
                worksheet.cell(row_index, int(column_index["target_style_keycode"])).value
                if column_index["target_style_keycode"]
                else None
            )
            style_keycode = alt_keycode if clean_text(alt_keycode) else primary_keycode
            detection_keycode = " ".join(
                part for part in [clean_text(primary_keycode), clean_text(alt_keycode)] if part
            )

            try:
                row = SourceRow(
                    source_name=source_path.name,
                    source_row=row_index,
                    supplier=supplier,
                    shipment_mode=worksheet.cell(row_index, int(column_index["shipment_mode"])).value,
                    npo=worksheet.cell(row_index, int(column_index["npo"])).value,
                    po_no=worksheet.cell(row_index, int(column_index["po_no"])).value,
                    keycode=style_keycode,
                    cn_name=clean_text(worksheet.cell(row_index, int(column_index["cn_name"])).value),
                    en_name=clean_text(worksheet.cell(row_index, int(column_index["en_name"])).value),
                    cons_date=worksheet.cell(row_index, int(column_index["cons_date"])).value,
                    due_date=worksheet.cell(row_index, int(column_index["due_date"])).value,
                    destination_port=clean_text(worksheet.cell(row_index, int(column_index["destination_port"])).value),
                    order_qty=numeric_value(worksheet.cell(row_index, int(column_index["order_qty"])).value),
                    gross_per_carton=numeric_value(worksheet.cell(row_index, int(column_index["gross_per_carton"])).value),
                    net_per_carton=numeric_value(worksheet.cell(row_index, int(column_index["net_per_carton"])).value),
                    carton_l=numeric_value(worksheet.cell(row_index, int(column_index["carton_l"])).value),
                    carton_w=numeric_value(worksheet.cell(row_index, int(column_index["carton_w"])).value),
                    carton_h=numeric_value(worksheet.cell(row_index, int(column_index["carton_h"])).value),
                    event_type=clean_text(
                        worksheet.cell(row_index, int(column_index["event_type"])).value
                    ) if column_index["event_type"] else "",
                    pack_rule=detect_pack_rule(
                        clean_text(worksheet.cell(row_index, int(column_index["cn_name"])).value),
                        clean_text(worksheet.cell(row_index, int(column_index["en_name"])).value),
                        detection_keycode or style_keycode,
                    ),
                )
            except Exception as exc:
                issues.append(f"{source_path.name}「{worksheet.title}」第 {row_index} 行无法读取，原因：{exc}")
                continue

            rows.append(row)

    if not rows:
        raise ValueError("总数据表里没有找到雅森供应商的数据。")

    rows.sort(
        key=lambda row: (
            row.pack_rule.sort_rank,
            sortable_token(row.po_no),
            sortable_token(row.keycode),
            PORT_ORDER.get(row.destination_port, 999),
            row.source_row,
        )
    )
    return rows, issues


def build_row_groups(rows: list[SourceRow]) -> list[RowGroup]:
    groups: list[RowGroup] = []
    current_group_key: tuple[object, object] | None = None
    current_group_rows: list[SourceRow] = []

    for row in rows:
        group_key = (row.po_no, row.keycode)
        if current_group_key is None:
            current_group_key = group_key
            current_group_rows = [row]
            continue

        if group_key != current_group_key:
            groups.append(
                RowGroup(po_no=current_group_key[0], keycode=current_group_key[1], rows=current_group_rows)
            )
            current_group_key = group_key
            current_group_rows = [row]
            continue

        current_group_rows.append(row)

    if current_group_key is not None:
        groups.append(RowGroup(po_no=current_group_key[0], keycode=current_group_key[1], rows=current_group_rows))

    return groups


def required_output_rows(groups: list[RowGroup]) -> int:
    if not groups:
        return 0
    return sum(len(group.rows) for group in groups) + len(groups) + 1


def write_data_row(worksheet, row_index: int, row: SourceRow, issues: list[str]) -> None:
    quantity = row.order_qty
    units_per_carton = row.pack_rule.units_per_carton
    exact_cartons = quantity / units_per_carton
    cartons = rounded_carton_count(quantity, units_per_carton)
    unit_text = pack_text_for_quantity(quantity, row, issues)
    volume_per_carton = row.carton_l * row.carton_w * row.carton_h / 1_000_000

    worksheet[f"A{row_index}"] = row.supplier
    worksheet[f"B{row_index}"] = row.shipment_mode
    worksheet[f"C{row_index}"] = row.npo
    worksheet[f"D{row_index}"] = row.po_no
    worksheet[f"E{row_index}"] = row.keycode
    worksheet[f"F{row_index}"] = row.cn_name
    worksheet[f"G{row_index}"] = row.en_name
    worksheet[f"H{row_index}"] = row.cons_date
    worksheet[f"I{row_index}"] = row.due_date
    worksheet[f"J{row_index}"] = row.destination_port
    worksheet[f"K{row_index}"] = excel_value(quantity)
    worksheet[f"L{row_index}"] = unit_text
    worksheet[f"M{row_index}"] = units_per_carton
    worksheet[f"N{row_index}"] = row.gross_per_carton
    worksheet[f"O{row_index}"] = row.net_per_carton
    worksheet[f"P{row_index}"] = row.carton_l
    worksheet[f"Q{row_index}"] = row.carton_w
    worksheet[f"R{row_index}"] = row.carton_h
    worksheet[f"S{row_index}"] = cartons
    worksheet[f"T{row_index}"] = row.net_per_carton * cartons
    worksheet[f"U{row_index}"] = row.gross_per_carton * cartons
    worksheet[f"V{row_index}"] = volume_per_carton * cartons
    worksheet[f"W{row_index}"] = None

    if not math.isclose(exact_cartons, round(exact_cartons), rel_tol=0, abs_tol=1e-9):
        worksheet[f"S{row_index}"] = cartons


def write_subtotal_row(worksheet, row_index: int, start_row: int, end_row: int) -> None:
    worksheet[f"F{row_index}"] = "小计"
    worksheet[f"K{row_index}"] = f"=SUM(K{start_row}:K{end_row})"


def write_total_row(
    worksheet,
    row_index: int,
    subtotal_rows: list[int],
    start_row: int,
    last_row_before_total: int,
) -> None:
    worksheet[f"F{row_index}"] = "合计"
    worksheet[f"K{row_index}"] = "=" + "+".join(f"K{subtotal_row}" for subtotal_row in subtotal_rows)
    worksheet[f"S{row_index}"] = f"=SUM(S{start_row}:S{last_row_before_total})"
    worksheet[f"T{row_index}"] = f"=SUM(T{start_row}:T{last_row_before_total})"
    worksheet[f"U{row_index}"] = f"=SUM(U{start_row}:U{last_row_before_total})"
    worksheet[f"V{row_index}"] = f"=SUM(V{start_row}:V{last_row_before_total})"


def apply_final_formatting(worksheet, last_row: int) -> None:
    for column_index in range(1, worksheet.max_column + 1):
        worksheet.column_dimensions[get_column_letter(column_index)].hidden = False

    for row_index in range(1, last_row + 1):
        marker = clean_text(worksheet[f"F{row_index}"].value)
        row_bold = row_index == HEADER_ROW or marker in {"小计", "合计"}

        for column_index in range(1, worksheet.max_column + 1):
            cell = worksheet.cell(row_index, column_index)
            original_font = cell.font or Font()
            updated_font = copy(original_font)
            updated_font.name = FONT_NAME
            updated_font.sz = FONT_SIZE
            updated_font.bold = row_bold
            cell.font = updated_font

    for column in HIGHLIGHT_COLUMNS:
        for row_index in range(1, last_row + 1):
            worksheet[f"{column}{row_index}"].fill = copy(HIGHLIGHT_FILL)


def generate_workbook(source_paths: list[Path], template_path: Path, output_path: Path) -> tuple[Path, list[str]]:
    if template_path.resolve() == output_path.resolve():
        raise ValueError("输出文件不能直接覆盖雅森样表模板，请换一个输出文件名。")
    if not template_path.exists():
        raise FileNotFoundError(f"固定模板不存在：{template_path}")

    rows, issues = load_yasen_rows(source_paths)
    groups = build_row_groups(rows)
    workbook = load_workbook(template_path)
    worksheet = workbook[workbook.sheetnames[0]]
    worksheet.delete_cols(TEMPLATE_COLUMN_TO_DELETE, 1)
    max_column = worksheet.max_column

    data_snapshot = capture_row_snapshot(worksheet, 2, max_column)
    subtotal_snapshot = capture_row_snapshot(worksheet, 6, max_column)
    total_snapshot = capture_row_snapshot(worksheet, 23, max_column)

    existing_output_rows = max(worksheet.max_row - HEADER_ROW, 0)
    if existing_output_rows:
        worksheet.delete_rows(FIRST_OUTPUT_ROW, existing_output_rows)

    needed_rows = required_output_rows(groups)
    if needed_rows:
        worksheet.insert_rows(FIRST_OUTPUT_ROW, needed_rows)

    current_row = FIRST_OUTPUT_ROW
    overall_start_row = current_row
    subtotal_rows: list[int] = []

    for group in groups:
        group_start_row = current_row
        for row in group.rows:
            apply_row_snapshot(worksheet, data_snapshot, current_row, max_column)
            write_data_row(worksheet, current_row, row, issues)
            current_row += 1

        apply_row_snapshot(worksheet, subtotal_snapshot, current_row, max_column)
        write_subtotal_row(worksheet, current_row, group_start_row, current_row - 1)
        subtotal_rows.append(current_row)
        current_row += 1

    apply_row_snapshot(worksheet, total_snapshot, current_row, max_column)
    write_total_row(worksheet, current_row, subtotal_rows, overall_start_row, current_row - 1)
    apply_final_formatting(worksheet, current_row)

    try:
        workbook.calculation.calcMode = "auto"
        workbook.calculation.fullCalcOnLoad = True
        workbook.calculation.forceFullCalc = True
    except Exception:
        pass

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    return output_path, issues


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="从总数据表提取雅森数据，生成 Kmart 雅森表。")
    parser.add_argument("--source", type=Path, help="单个总数据表路径（兼容旧用法）")
    parser.add_argument("--kmart-source", type=Path, help="Kmart 总数据表路径")
    parser.add_argument("--target-source", type=Path, help="Target 总数据表路径")
    parser.add_argument("--output", type=Path, help="生成后的 Excel 路径")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    interactive_mode = False
    if args.kmart_source and args.target_source:
        source_paths = [args.kmart_source, args.target_source]
        template_path = DEFAULT_TEMPLATE_PATH
        output_path = ensure_output_path(args.kmart_source, args.output)
    elif args.source:
        source_paths = [args.source]
        template_path = DEFAULT_TEMPLATE_PATH
        output_path = ensure_output_path(args.source, args.output)
    else:
        selected = choose_paths_with_tkinter()
        if selected is None:
            return
        kmart_source_path, target_source_path, template_path, output_path = selected
        source_paths = [kmart_source_path, target_source_path]
        interactive_mode = True

    output_file, issues = generate_workbook(source_paths, template_path, output_path)

    lines = [f"已生成雅森表：{output_file}"]
    if issues:
        lines.append("")
        lines.append("注意：")
        lines.extend(f"- {issue}" for issue in issues[:12])
        if len(issues) > 12:
            lines.append(f"- 其余 {len(issues) - 12} 条请打开文件后再检查。")
    else:
        lines.append("")
        lines.append("雅森数据已按样表格式生成完成。")

    message = "\n".join(lines)
    if not interactive_mode:
        print(message)
        return

    try:
        from tkinter import Tk, messagebox

        root = Tk()
        root.withdraw()
        messagebox.showinfo("生成完成", message)
        root.destroy()
    except Exception:
        print(message)


if __name__ == "__main__":
    main()
